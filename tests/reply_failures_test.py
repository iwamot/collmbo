"""What a reply leaves in its thread when a call it makes fails.

`answer_in_thread` runs here as it runs for a post: it reads the thread and
the names in it from Slack, streams the model's reply through LiteLLM, and
renders it back. Slack is a fake that keeps the thread's state. The model is
LiteLLM's own mock response, so the reply streams through LiteLLM's stream
wrapper as a provider's would, and each chunk the provider sends is a call
of its own. When the thread has an image, it is downloaded from a fake of
Slack's file host and kept in a fake bucket. Each run fails one of the
calls, at every position and in every way that call can fail, and, once
more, each call that failure brought about, such as a resend to the model or
the post of the failure note.

Whatever fails, no streamed message may be left open unless Slack refused to
close it twice, the reaction that went on must come off unless taking it off
is what failed, and every stream from the model must be closed by the time
the handler returns, not left for the event loop to close once nothing
refers to it. The reply raises only when its failure note could not be
posted, and then the thread holds the part that arrived. Otherwise the
thread must end with either the whole reply (or, when the model wrote
nothing, the note that says so) or the part that arrived followed by one
note: the timeout note when the model did not answer in time on either try,
and the failure note otherwise. One failure before anything arrived is sent
again unless the model did not answer in time, so it leaves the whole reply;
a thread of one post has nothing to cut for a third try.
The model is never asked without the image: a download that fails for good
fails the reply before it starts, and the bucket keeps only the image as
downloaded.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Callable
from typing import Self

import aiohttp
import boto3
import httpx
import litellm
import litellm.main
import pytest
from botocore.exceptions import (
    ClientError,
    EndpointConnectionError,
    ProfileNotFound,
)
from cobito import (
    REPLY_FAILURE_TEXT,
    TIMEOUT_TEXT,
    DisplayNames,
    GetObjectResponse,
    close_open_streams,
)
from footfault import Failure, Patch, Result, check, run
from litellm import CustomStreamWrapper, ModelResponse
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from app import bolt_listeners, file_cache_service
from app.bolt_listeners import answer_in_thread
from app.litellm_logic import EMPTY_REPLY_TEXT

TEAM = "T0AAA0001"
CHANNEL = "C0AAA0001"
PERSON = "U0AAA0001"
BOT = "U0BOT0001"
POST = "1700000000.000100"
NOTES = (REPLY_FAILURE_TEXT, TIMEOUT_TEXT)
MODEL = "openai/gpt-x"
BUCKET = "files"
# The file host is a fake, so any bot token does.
BOT_AUTH = "xoxb-test"
IMAGE_URL = "https://files.slack.com/files-pri/T0AAA0001-F0IMAGE01/clock.png"
IMAGE = b"\x89PNG\r\n\x1a\n a clock"
# The image as the thread shows it, fixed so that it may be kept.
IMAGE_FILE = {
    "id": "F0IMAGE01",
    "name": "clock.png",
    "mimetype": "image/png",
    "size": len(IMAGE),
    "url_private": IMAGE_URL,
    "editable": False,
}


def response(data: dict[str, object], status_code: int = 200) -> AsyncSlackResponse:
    return AsyncSlackResponse(
        client=None,
        http_verb="POST",
        api_url="https://slack.com/api/",
        req_args={},
        data=data,
        headers={},
        status_code=status_code,
    )


def slack_error(reason: str) -> SlackApiError:
    return SlackApiError(reason, response({"ok": False, "error": reason}))


class FakeSlack(AsyncWebClient):
    """The thread as Slack keeps it, changed only by calls that succeed.

    The SDK's own `chat_stream` helper runs on it unchanged.
    """

    def __init__(self) -> None:
        super().__init__()
        self.messages: dict[str, str] = {}
        self.open: set[str] = set()
        self.reacted = False
        self.files: list[dict[str, object]] = []

    def text(self) -> str:
        """What the bot's messages in the thread say, oldest first."""
        return "".join(self.messages.values())

    async def conversations_replies(self, **_: object) -> AsyncSlackResponse:
        post = {
            "type": "message",
            "user": PERSON,
            "ts": POST,
            "text": f"<@{BOT}> what time is it?",
            "files": self.files,
        }
        return response({"ok": True, "messages": [post], "has_more": False})

    async def users_info(self, **kwargs: object) -> AsyncSlackResponse:
        user = {"id": kwargs.get("user"), "name": "alice", "profile": {}}
        return response({"ok": True, "user": user})

    async def chat_startStream(self, **kwargs: object) -> AsyncSlackResponse:
        ts = self._next_ts()
        self.messages[ts] = markdown(kwargs.get("chunks"))
        self.open.add(ts)
        return response({"ok": True, "ts": ts})

    async def chat_appendStream(self, **kwargs: object) -> AsyncSlackResponse:
        ts = self._open(kwargs.get("ts"))
        self.messages[ts] += markdown(kwargs.get("chunks"))
        return response({"ok": True, "ts": ts})

    async def chat_stopStream(self, **kwargs: object) -> AsyncSlackResponse:
        ts = self._stop(kwargs.get("ts"), kwargs.get("chunks"))
        return response({"ok": True, "ts": ts})

    async def chat_postMessage(self, **kwargs: object) -> AsyncSlackResponse:
        ts = self._next_ts()
        self.messages[ts] = str(kwargs.get("text"))
        return response({"ok": True, "ts": ts})

    async def reactions_add(self, **_: object) -> AsyncSlackResponse:
        self.reacted = True
        return response({"ok": True})

    async def reactions_remove(self, **_: object) -> AsyncSlackResponse:
        self.reacted = False
        return response({"ok": True})

    def _next_ts(self) -> str:
        return f"1700000001.{len(self.messages):06d}"

    def close_itself(self, **kwargs: object) -> None:
        """Slack has closed the message itself, and says so to the call."""
        self.open.discard(str(kwargs["ts"]))
        raise slack_error("message_not_in_streaming_state")

    def stop_unanswered(self, **kwargs: object) -> None:
        """The message closes, and a gateway answers before Slack says so."""
        self._stop(kwargs.get("ts"), kwargs.get("chunks"))
        raise GATEWAY_PAGE

    def _stop(self, ts: object, chunks: object) -> str:
        ts = self._open(ts)
        self.messages[ts] += markdown(chunks)
        self.open.discard(ts)
        return ts

    def _open(self, ts: object) -> str:
        if not isinstance(ts, str) or ts not in self.open:
            raise slack_error("message_not_in_streaming_state")
        return ts


def markdown(chunks: object) -> str:
    """The Markdown text the chunks of a stream call carry."""
    if not isinstance(chunks, list):
        return ""
    return "".join(
        str(getattr(chunk, "text", ""))
        for chunk in chunks
        if getattr(chunk, "type", None) == "markdown_text"
    )


class Model:
    """The model, answering every request with the same reply.

    LiteLLM's mock response stands in for the provider, so nothing is sent
    anywhere, and the streams it gives are LiteLLM's own.
    """

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.streams: list[CustomStreamWrapper] = []
        self.closed: list[CustomStreamWrapper] = []
        self.requests: list[str] = []
        self.asker: asyncio.Task[object] | None = None
        self._acompletion = litellm.acompletion
        self._aclose = CustomStreamWrapper.aclose

    def answer(self, messages: object) -> str | ModelResponse:
        """What it answers the messages with."""
        if self.reply:
            return self.reply
        # LiteLLM takes an empty mock response for none at all.
        message = {"role": "assistant", "content": ""}
        return ModelResponse(
            choices=[{"index": 0, "finish_reason": "stop", "message": message}]
        )

    async def acompletion(self, **kwargs: object) -> object:
        messages = kwargs.get("messages")
        self.requests.append(str(messages))
        self.asker = asyncio.current_task()
        result = await self._acompletion(
            **{**kwargs, "model": MODEL}, mock_response=self.answer(messages)
        )
        if isinstance(result, CustomStreamWrapper):
            self.streams.append(result)
        return result

    async def answer_nothing(self, **kwargs: object) -> CustomStreamWrapper:
        """A stream with no event in it, as of a page sent in the model's place."""

        async def no_events() -> AsyncIterator[object]:
            for event in ():
                yield event

        stream = await self.acompletion(**kwargs)
        assert isinstance(stream, CustomStreamWrapper)
        stream.completion_stream = no_events()
        return stream

    async def close(self, stream: CustomStreamWrapper) -> None:
        # What is left open the event loop closes as it ends, from a task of
        # its own.
        if asyncio.current_task() is self.asker and stream not in self.closed:
            self.closed.append(stream)
        await self._aclose(stream)

    def left_open(self) -> int:
        """How many of its streams whoever asked did not close."""
        return len(self.streams) - len(self.closed)


# What the SDK raises when a gateway's page comes in place of Slack's answer:
# it keeps nothing of an HTML one. A plain-text one that comes with status 200
# it takes for a JSON object.
GATEWAY_PAGE = SlackApiError("The request to the Slack API failed.", response({}, 504))
TEXT_PAGE = AttributeError("'str' object has no attribute 'get'")
# How any Slack call fails: Slack refuses it, or no answer of Slack comes, as
# the connection drops again after the SDK's one retry, the call times out, or
# something in between answers.
NO_SLACK_ANSWER = [
    Failure(aiohttp.ServerDisconnectedError()),
    Failure(TimeoutError()),
    Failure(GATEWAY_PAGE),
    Failure(TEXT_PAGE),
]
ANY_SLACK_CALL = [Failure(slack_error("ratelimited")), *NO_SLACK_ANSWER]
# A message that is full refuses what would make it longer.
FULL = Failure(slack_error("msg_too_long"))


def is_unanswered(effect: object) -> bool:
    return any(effect is failure.effect for failure in NO_SLACK_ANSWER)


def notes_left(slack: FakeSlack, result: Result) -> tuple[int, ...]:
    """How many notes a failed reply may leave: one, whatever fails but these."""
    match [failure.effect for failure in result.failures(to=slack.chat_stopStream)]:
        # Slack closing the message itself right after a close got no answer looks
        # the same as that close having gone through with the note.
        case [*_, lost, last] if is_unanswered(lost) and last == slack.close_itself:
            return (0, 1)
        # One close went through with the note and no answer, and the other
        # failed too, so nothing tells that the note is there, and it is posted
        # as well.
        case [*_, slack.stop_unanswered, _]:
            return (1, 2)
        case [*_, lost, slack.stop_unanswered] if is_unanswered(lost):
            return (1, 2)
        # A note that moved on from a full message is in the new one from the start,
        # and is posted as well when Slack will not close that.
        case [*_, full, _] if full is FULL.effect:
            return (1, 2)
    return (1,)


# How the model fails to start a reply: it does not answer in time, it is
# rate-limited, it cannot be reached, it fails, or the conversation is longer
# than it takes.
QUIET = Failure(litellm.Timeout("timed out", model=MODEL, llm_provider="openai"))
LIMITED = Failure(
    litellm.RateLimitError("rate limited", llm_provider="openai", model=MODEL)
)
UNREACHABLE = Failure(
    litellm.APIConnectionError("refused", llm_provider="openai", model=MODEL)
)
BROKEN = Failure(
    litellm.InternalServerError("broken", llm_provider="openai", model=MODEL)
)
TOO_LONG = Failure(
    litellm.ContextWindowExceededError("too long", model=MODEL, llm_provider="openai")
)
# How the provider's stream fails between chunks: it goes quiet past the read
# timeout, or the connection is cut.
READ_QUIET = Failure(httpx.ReadTimeout("timed out"))
CUT_OFF = Failure(httpx.RemoteProtocolError("peer closed connection"))
# The model not answering in time ends the reply on the timeout note, and no
# other try is made.
QUIET_FAILURES = (QUIET, READ_QUIET)


MODEL_CALLS = (litellm.acompletion, litellm.main.async_mock_completion_streaming_obj)


class Download:
    """What Slack's file host answers one download with."""

    def __init__(self, status: int, content_type: str, content: bytes) -> None:
        self.status = status
        self.headers = {"Content-Type": content_type}
        self._content = content

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def read(self) -> bytes:
        return self._content


def download(_session: aiohttp.ClientSession, url: str, **_: object) -> Download:
    assert url == IMAGE_URL
    return Download(200, "image/png", IMAGE)


def s3_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, "S3")


class Body:
    def __init__(self, content: bytes) -> None:
        self._content = content

    def read(self) -> bytes:
        return self._content


class FakeS3:
    """A bucket that keeps what it is given."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def get_object(self, **kwargs: str) -> GetObjectResponse:
        content = self.objects.get(kwargs["Key"])
        if content is None:
            raise s3_error("NoSuchKey")
        return {"Body": Body(content)}

    def put_object(self, **kwargs: str | bytes) -> object:
        content = kwargs["Body"]
        assert isinstance(content, bytes)
        self.objects[str(kwargs["Key"])] = content
        return {}


def answer_with(status: int, content_type: str = "text/plain") -> Failure:
    return Failure(
        Download(status, content_type, b""), label=f"{status} {content_type}"
    )


# How a download fails in a way another attempt clears: the connection fails
# or goes silent, Slack asks to slow down, or it has a bad moment.
DOWNLOAD_PASSING = [
    Failure(aiohttp.ClientConnectionError("connection reset")),
    Failure(TimeoutError()),
    answer_with(429),
    answer_with(503),
]
# How a download fails for good: the bot may not read the file, or Slack
# answers with its sign-in page. The reply fails rather than answer without
# the file.
DOWNLOAD_LASTING = [answer_with(403), answer_with(200, "text/html")]
# How an S3 call fails: the bucket refuses it, or it cannot be reached.
S3_FAILURES = [
    Failure(s3_error("AccessDenied")),
    Failure(EndpointConnectionError(endpoint_url="https://s3.amazonaws.com")),
]


# How the S3 client fails to be made: the profile it is to use is not there.
CLIENT_FAILURES = [Failure(ProfileNotFound(profile="missing"))]


def shutdown_finds_nothing_to_close(slack: FakeSlack) -> bool:
    """Whether closing the streams still open, as a shutdown does, writes nothing."""
    before = slack.text()
    asyncio.run(close_open_streams())
    return slack.text() == before


async def no_wait(delay: float) -> None:
    """What stands for `asyncio.sleep`, so that another attempt comes at once."""


def patches(slack: FakeSlack, model: Model, s3: FakeS3) -> list[Patch]:
    closed = Failure(slack.close_itself, label="the message closed by Slack")
    stopped = Failure(slack.stop_unanswered, label="the message closed with no answer")
    unanswered = Failure(model.answer_nothing, label="a stream with no event")
    return [
        Patch(slack.conversations_replies, failures=ANY_SLACK_CALL),
        Patch(slack.users_info, failures=ANY_SLACK_CALL),
        Patch(slack.chat_startStream, failures=ANY_SLACK_CALL),
        Patch(slack.chat_appendStream, failures=[*ANY_SLACK_CALL, FULL, closed]),
        Patch(
            slack.chat_stopStream,
            failures=[*ANY_SLACK_CALL, FULL, closed, stopped],
        ),
        Patch(slack.chat_postMessage, failures=ANY_SLACK_CALL),
        Patch(slack.reactions_add, failures=ANY_SLACK_CALL),
        Patch(slack.reactions_remove, failures=ANY_SLACK_CALL),
        Patch(
            litellm.acompletion,
            fake=model.acompletion,
            failures=[QUIET, LIMITED, UNREACHABLE, BROKEN, TOO_LONG, unanswered],
        ),
        Patch(
            litellm.main.async_mock_completion_streaming_obj,
            failures=[READ_QUIET, CUT_OFF],
        ),
        Patch(CustomStreamWrapper.aclose, fake=model.close),
        Patch(
            aiohttp.ClientSession.get,
            fake=download,
            failures=[*DOWNLOAD_PASSING, *DOWNLOAD_LASTING],
        ),
        Patch(asyncio.sleep, fake=no_wait),
        Patch(boto3.client, fake=lambda _: s3, failures=CLIENT_FAILURES),
        Patch(s3.get_object, failures=S3_FAILURES),
        Patch(s3.put_object, failures=S3_FAILURES),
    ]


def just_started(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """What leaves Collmbo as if it had just started."""

    def start() -> None:
        file_cache_service._client.cache_clear()
        # The names are kept for the life of the process; every run reads
        # them again, so its calls line up with the first run's.
        monkeypatch.setattr(bolt_listeners, "_names", DisplayNames())

    return start


@pytest.mark.parametrize("files", [[], [IMAGE_FILE]], ids=["no file", "an image"])
@pytest.mark.parametrize("reply", ["It is half past nine.", "Hi.", ""])
def test_one_failed_call_leaves_the_reply_or_a_note_and_nothing_open(
    reply: str, files: list[dict[str, object]], monkeypatch: pytest.MonkeyPatch
):
    # Every append reaches Slack on its own, so the reply can fail between
    # its parts.
    monkeypatch.setattr(bolt_listeners, "SLACK_STREAM_BUFFER_SIZE", 1)
    monkeypatch.setattr(bolt_listeners, "FILE_INPUT_MODALITIES", ("image",))
    slack = FakeSlack()
    slack.files = files
    model = Model(reply)
    s3 = FakeS3()
    markers = (slack.reactions_add, slack.reactions_remove)
    monkeypatch.setattr(file_cache_service, "FILE_BUCKET", BUCKET)
    image = base64.b64encode(IMAGE).decode()

    async def read_replies() -> list[dict]:
        response = await slack.conversations_replies(channel=CHANNEL, ts=POST)
        messages = response["messages"]
        assert isinstance(messages, list)
        return messages

    runs = run(
        answer_in_thread,
        kwargs={
            "client": slack,
            "channel_id": CHANNEL,
            "team_id": TEAM,
            "bot_user_id": BOT,
            "bot_token": BOT_AUTH,
            "bot_scopes": ["files:read"],
            "user_id": PERSON,
            "recipient_user_id": PERSON,
            "reply_thread_ts": POST,
            "waiting_ts": POST,
            "read_replies": read_replies,
            "asked": True,
        },
        patches=patches(slack, model, s3),
        reset=[slack, model, s3, just_started(monkeypatch)],
    )
    next(runs)
    whole = slack.text()
    copies = dict(s3.objects)
    # Whoever asked is told when the model wrote nothing.
    assert whole == (reply or EMPTY_REPLY_TEXT)
    assert len(model.streams) == 1
    assert model.left_open() == 0, "the finished reply's stream is closed"
    assert (image in model.requests[0]) == bool(files)
    assert len(copies) == len(files)

    def notes() -> list[str]:
        """The notes the thread holds."""
        text = slack.text()
        return [note for note in NOTES if note in text]

    def quiet(result: Result) -> bool:
        return any(call.failure in QUIET_FAILURES for call in result.failed_calls())

    def raised(result: Result) -> bool:
        return result.raised is not None

    def noted(result: Result) -> bool:
        """Whether the reply ended on a note, or was to."""
        return not raised(result) and (quiet(result) or bool(notes()))

    def expected(result: Result) -> str:
        return TIMEOUT_TEXT if quiet(result) else REPLY_FAILURE_TEXT

    def arrived(result: Result) -> str:
        """What the thread holds of the reply, in a run that ended on a note."""
        note = expected(result)
        return slack.text().replace(f"\n\n{note}", "").replace(note, "")

    # A message whose closing Slack refused twice has nothing left to close
    # it.
    def no_streamed_message_is_left_open(result: Result):
        if len(result.failed_calls(to=slack.chat_stopStream)) < 2:
            assert not slack.open

    def no_reply_is_left_for_a_shutdown_to_close(result: Result):
        assert shutdown_finds_nothing_to_close(slack)

    def the_reaction_comes_off_unless_taking_it_off_failed(result: Result):
        if not result.failed_calls(to=slack.reactions_remove):
            assert not slack.reacted

    def every_stream_from_the_model_is_closed(result: Result):
        assert model.left_open() == 0

    def only_a_note_that_could_not_be_posted_fails_the_reply(result: Result):
        if raised(result):
            refused = result.failures(to=slack.chat_postMessage)
            assert result.raised is refused[-1].effect

    def a_reply_that_fails_leaves_no_note(result: Result):
        if raised(result):
            assert not notes(), slack.text()

    def a_reply_that_fails_leaves_the_part_that_arrived(result: Result):
        if raised(result):
            text = slack.text()
            arrived = text
            for note in notes():
                arrived = arrived.replace(f"\n\n{note}", "").replace(note, "")
            assert whole.startswith(arrived), text

    def the_note_is_the_timeout_note_when_the_model_was_quiet_or_the_failure_note(
        result: Result,
    ):
        if noted(result):
            assert notes() == [expected(result)], slack.text()

    def the_note_is_left_once(result: Result):
        if noted(result):
            text = slack.text()
            assert text.count(expected(result)) in notes_left(slack, result), text

    def the_note_follows_the_part_that_arrived(result: Result):
        if noted(result):
            assert whole.startswith(arrived(result)), slack.text()

    # One other failure of the model is sent again, and something arrives;
    # a thread of one post has nothing to cut for a third try.
    def one_failure_of_the_model_is_sent_again_unless_it_was_quiet(result: Result):
        if noted(result):
            failed = result.failed_calls()
            if (
                len(failed) == 1
                and failed[0].function in MODEL_CALLS
                and not quiet(result)
            ):
                assert arrived(result), slack.text()

    def a_reply_with_no_note_is_whole(result: Result):
        if not raised(result) and not noted(result):
            assert slack.text() == whole

    def failed_markers_leave_the_whole_reply(result: Result):
        if all(call.function in markers for call in result.failed_calls()):
            assert slack.text() == whole

    def one_full_message_leaves_the_whole_reply(result: Result):
        failed = result.failed_calls()
        if len(failed) == 1 and failed[0].failure is FULL:
            assert slack.text() == whole

    def a_download_that_fails_for_good_fails_the_reply_before_it_starts(result: Result):
        lasting = any(
            call.failure in DOWNLOAD_LASTING
            for call in result.failed_calls(to=aiohttp.ClientSession.get)
        )
        if lasting and not raised(result):
            text = slack.text()
            assert text == REPLY_FAILURE_TEXT, text

    # The model is never asked without the files it was meant to see.
    def the_model_is_never_asked_without_the_image(result: Result):
        for request in model.requests:
            assert (image in request) == bool(files)

    def the_bucket_keeps_only_the_image_as_downloaded(result: Result):
        for key, content in s3.objects.items():
            assert copies.get(key) == content, key

    check(
        runs,
        no_streamed_message_is_left_open,
        no_reply_is_left_for_a_shutdown_to_close,
        the_reaction_comes_off_unless_taking_it_off_failed,
        every_stream_from_the_model_is_closed,
        only_a_note_that_could_not_be_posted_fails_the_reply,
        a_reply_that_fails_leaves_no_note,
        a_reply_that_fails_leaves_the_part_that_arrived,
        the_note_is_the_timeout_note_when_the_model_was_quiet_or_the_failure_note,
        the_note_is_left_once,
        the_note_follows_the_part_that_arrived,
        # With nothing written, no failure comes after a part of the reply,
        # so any but a quiet model leaves the whole of it.
        *(
            [one_failure_of_the_model_is_sent_again_unless_it_was_quiet]
            if reply
            else []
        ),
        a_reply_with_no_note_is_whole,
        failed_markers_leave_the_whole_reply,
        one_full_message_leaves_the_whole_reply,
        # With no file, nothing is downloaded or kept.
        *(
            [
                a_download_that_fails_for_good_fails_the_reply_before_it_starts,
                the_bucket_keeps_only_the_image_as_downloaded,
            ]
            if files
            else []
        ),
        the_model_is_never_asked_without_the_image,
    )
