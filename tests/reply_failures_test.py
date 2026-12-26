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
thread must end with either the whole reply or the part that arrived
followed by one note: the timeout note when the model did not answer in time
on either try, and the failure note otherwise. One failure before anything
arrived is sent again unless the model did not answer in time, so it leaves
the whole reply; a thread of one post has nothing to cut for a third try.
The model is never asked without the image: a download that fails for good
fails the reply before it starts, and the bucket keeps only the image as
downloaded.
"""

from __future__ import annotations

import base64
from collections.abc import Callable
from typing import Self

import aiohttp
import httpx
import litellm
import litellm.main
import pytest
from cobito import REPLY_FAILURE_TEXT, TIMEOUT_TEXT, DisplayNames, S3FileCache, _files
from cobito._file_cache import GetObjectResponse
from cobito._stream import _open_streams
from footfault import (
    Boundary,
    Case,
    Failure,
    cases,
    check,
    only_when,
    raises,
    restores,
    returns,
)
from litellm.litellm_core_utils.streaming_handler import CustomStreamWrapper
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from app import bolt_listeners
from app.bolt_listeners import answer_in_thread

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


def response(data: dict[str, object]) -> AsyncSlackResponse:
    return AsyncSlackResponse(
        client=None,
        http_verb="POST",
        api_url="https://slack.com/api/",
        req_args={},
        data=data,
        headers={},
        status_code=200,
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
        ts = self._open(kwargs.get("ts"))
        self.messages[ts] += markdown(kwargs.get("chunks"))
        self.open.discard(ts)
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
        self.requests: list[str] = []
        self._acompletion = litellm.acompletion

    async def acompletion(self, **kwargs: object) -> object:
        self.requests.append(str(kwargs.get("messages")))
        result = await self._acompletion(
            **{**kwargs, "model": MODEL}, mock_response=self.reply
        )
        if isinstance(result, CustomStreamWrapper):
            self.streams.append(result)
        return result

    def open_streams(self) -> int:
        return sum(not stream._closed for stream in self.streams)


# How any Slack call fails: Slack answers with an error, the connection
# drops again after the SDK's one retry, or the call times out.
ANY_SLACK_CALL = [
    raises(lambda: slack_error("internal_error")),
    raises(lambda: aiohttp.ServerDisconnectedError()),
    raises(lambda: TimeoutError()),
]
# A message that is full refuses what would make it longer.
FULL = raises(lambda: slack_error("msg_too_long"))
MARKERS = ("reactions_add", "reactions_remove")
# Slack does the call, and its answer is lost on the way back.
LOST = raises(TimeoutError, answered=True)


def notes_left(case: Case) -> tuple[int, ...]:
    """How many notes a failed reply may leave: one, or two once two of its
    closes got no answer, since either may be the one that went through,
    and the note is posted rather than left out."""
    answered = (ANY_SLACK_CALL[0], FULL)
    unanswered = [
        call for call in case.failed("chat_stopStream") if call.failure not in answered
    ]
    return (1, 2) if len(unanswered) >= 2 else (1,)


# How the model fails to start a reply: it does not answer in time, it is
# rate-limited, it cannot be reached, it fails, or the conversation is longer
# than it takes.
QUIET = raises(lambda: litellm.Timeout("timed out", model=MODEL, llm_provider="openai"))
LIMITED = raises(
    lambda: litellm.RateLimitError("rate limited", llm_provider="openai", model=MODEL)
)
UNREACHABLE = raises(
    lambda: litellm.APIConnectionError("refused", llm_provider="openai", model=MODEL)
)
BROKEN = raises(
    lambda: litellm.InternalServerError("broken", llm_provider="openai", model=MODEL)
)
TOO_LONG = raises(
    lambda: litellm.ContextWindowExceededError(
        "too long", model=MODEL, llm_provider="openai"
    )
)
# How the provider's stream fails between chunks: it goes quiet past the read
# timeout, or the connection is cut.
READ_QUIET = raises(lambda: httpx.ReadTimeout("timed out"))
CUT_OFF = raises(lambda: httpx.RemoteProtocolError("peer closed connection"))
# The model not answering in time ends the reply on the timeout note, and no
# other try is made.
QUIET_FAILURES = (QUIET, READ_QUIET)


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


class S3Error(Exception):
    """An S3 call's failure, carrying its code as botocore's ClientError does."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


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
            raise S3Error("NoSuchKey")
        return {"Body": Body(content)}

    def put_object(self, **kwargs: str | bytes) -> object:
        content = kwargs["Body"]
        assert isinstance(content, bytes)
        self.objects[str(kwargs["Key"])] = content
        return {}


def answer_with(status: int, content_type: str = "text/plain") -> Failure:
    return returns(
        f"{status} {content_type}", lambda: Download(status, content_type, b"")
    )


# How a download fails in a way another attempt clears: the connection fails
# or goes silent, Slack asks to slow down, or it has a bad moment.
DOWNLOAD_PASSING = [
    raises(lambda: aiohttp.ClientConnectionError("connection reset")),
    raises(lambda: TimeoutError()),
    answer_with(429),
    answer_with(503),
]
# How a download fails for good: the bot may not read the file, or Slack
# answers with its sign-in page. The reply fails rather than answer without
# the file.
DOWNLOAD_LASTING = [answer_with(403), answer_with(200, "text/html")]
# How an S3 call fails: the bucket refuses it, or it cannot be reached.
S3_FAILURES = [
    raises(lambda: S3Error("AccessDenied")),
    raises(lambda: ConnectionError("endpoint unreachable")),
]


def boundaries(slack: FakeSlack, model: Model, s3: FakeS3) -> list[Boundary]:
    return [
        Boundary(slack, "conversations_replies", failures=ANY_SLACK_CALL),
        Boundary(slack, "users_info", failures=ANY_SLACK_CALL),
        Boundary(slack, "chat_startStream", failures=ANY_SLACK_CALL),
        Boundary(slack, "chat_appendStream", failures=[*ANY_SLACK_CALL, FULL]),
        Boundary(slack, "chat_stopStream", failures=[*ANY_SLACK_CALL, FULL, LOST]),
        Boundary(slack, "chat_postMessage", failures=[*ANY_SLACK_CALL, LOST]),
        *(Boundary(slack, name, failures=[*ANY_SLACK_CALL, LOST]) for name in MARKERS),
        Boundary(
            litellm,
            "acompletion",
            answer=model.acompletion,
            failures=[QUIET, LIMITED, UNREACHABLE, BROKEN, TOO_LONG],
        ),
        Boundary(
            litellm.main,
            "async_mock_completion_streaming_obj",
            failures=[READ_QUIET, CUT_OFF],
        ),
        Boundary(
            aiohttp.ClientSession,
            "get",
            answer=download,
            failures=[*DOWNLOAD_PASSING, *DOWNLOAD_LASTING],
        ),
        Boundary(s3, "get_object", failures=S3_FAILURES),
        Boundary(s3, "put_object", failures=S3_FAILURES),
    ]


def starts_over(
    monkeypatch: pytest.MonkeyPatch, fake: object, *more: object
) -> Callable[[], None]:
    """Make a `before` that leaves the fakes as they are now, and Collmbo as if
    it had just started."""
    put_back = restores(fake, *more)

    def before() -> None:
        put_back()
        _open_streams.clear()
        # The names are kept for the life of the process; every run reads
        # them again, so its calls line up with the first run's.
        monkeypatch.setattr(bolt_listeners, "_names", DisplayNames())

    return before


@pytest.mark.parametrize("files", [[], [IMAGE_FILE]], ids=["no file", "an image"])
@pytest.mark.parametrize("reply", ["It is half past nine.", "Hi."])
def test_one_failed_call_leaves_the_reply_or_a_note_and_nothing_open(
    reply: str, files: list[dict[str, object]], monkeypatch: pytest.MonkeyPatch
):
    # Every append reaches Slack on its own, so the reply can fail between
    # its parts.
    monkeypatch.setattr(bolt_listeners, "SLACK_STREAM_BUFFER_SIZE", 1)
    monkeypatch.setattr(bolt_listeners, "FILE_INPUT_MODALITIES", ("image",))
    monkeypatch.setattr(_files, "retry_delay_seconds", lambda _: 0)
    slack = FakeSlack()
    slack.files = files
    model = Model(reply)
    s3 = FakeS3()
    monkeypatch.setattr(
        bolt_listeners,
        "open_file_cache",
        lambda team_id: S3FileCache(s3, bucket=BUCKET, team_id=team_id),
    )
    image = base64.b64encode(IMAGE).decode()

    async def read_replies() -> list[dict]:
        response = await slack.conversations_replies(channel=CHANNEL, ts=POST)
        messages = response["messages"]
        assert isinstance(messages, list)
        return messages

    async def answer() -> tuple[int, Exception | None]:
        raised = None
        try:
            await answer_in_thread(
                client=slack,
                channel_id=CHANNEL,
                team_id=TEAM,
                bot_user_id=BOT,
                bot_token=BOT_AUTH,
                bot_scopes=["files:read"],
                user_id=PERSON,
                recipient_user_id=PERSON,
                reply_thread_ts=POST,
                waiting_ts=POST,
                read_replies=read_replies,
            )
        except (SlackApiError, aiohttp.ClientError, TimeoutError) as error:
            raised = error
        # Counted while the loop still runs: once it ends, it closes what
        # was left open.
        return model.open_streams(), raised

    runs = cases(
        answer,
        boundaries(slack, model, s3),
        before=starts_over(monkeypatch, slack, model, s3),
        second_failures=True,
    )
    happy = next(runs)
    whole = slack.text()
    copies = dict(s3.objects)
    assert whole == reply
    assert len(model.streams) == 1
    assert happy.result == (0, None), "the finished reply's stream is closed"
    assert (image in model.requests[0]) == bool(files)
    assert len(copies) == len(files)

    def notes() -> list[str]:
        """The notes the thread holds."""
        text = slack.text()
        return [note for note in NOTES if note in text]

    def quiet(case: Case) -> bool:
        return any(call.failure in QUIET_FAILURES for call in case.failed_calls)

    def raised(case: Case) -> bool:
        return case.result[1] is not None

    def noted(case: Case) -> bool:
        """Whether the reply ended on a note, or was to."""
        return not raised(case) and (quiet(case) or bool(notes()))

    def expected(case: Case) -> str:
        return TIMEOUT_TEXT if quiet(case) else REPLY_FAILURE_TEXT

    def arrived(case: Case) -> str:
        """What the thread holds of the reply, in a run that ended on a note."""
        note = expected(case)
        return slack.text().replace(f"\n\n{note}", "").replace(note, "")

    # A message whose closing Slack refused twice has nothing left to close
    # it.
    def no_streamed_message_is_left_open(case: Case):
        only_when(len(case.failed("chat_stopStream")) < 2)
        assert not slack.open

    def no_reply_is_left_for_a_shutdown_to_close(case: Case):
        assert not _open_streams

    def the_reaction_comes_off_unless_taking_it_off_failed(case: Case):
        only_when(not case.failed("reactions_remove"))
        assert not slack.reacted

    def every_stream_from_the_model_is_closed(case: Case):
        open_streams, _ = case.result
        assert open_streams == 0

    def only_a_note_that_could_not_be_posted_fails_the_reply(case: Case):
        only_when(raised(case))
        assert case.then_call is not None
        assert case.then_call.boundary.name == "chat_postMessage"

    # A note whose answer was lost is in the thread all the same.
    def a_reply_that_fails_leaves_a_note_only_when_its_answer_was_lost(case: Case):
        only_when(raised(case))
        assert len(notes()) == (case.then_failure is LOST), slack.text()

    def a_reply_that_fails_leaves_the_part_that_arrived(case: Case):
        only_when(raised(case))
        text = slack.text()
        arrived = text
        for note in notes():
            arrived = arrived.replace(f"\n\n{note}", "").replace(note, "")
        assert whole.startswith(arrived), text

    def the_note_is_the_timeout_note_when_the_model_was_quiet_or_the_failure_note(
        case: Case,
    ):
        only_when(noted(case))
        assert notes() == [expected(case)], slack.text()

    def the_note_is_left_once_or_twice_when_two_closes_got_no_answer(case: Case):
        only_when(noted(case))
        text = slack.text()
        assert text.count(expected(case)) in notes_left(case), text

    def the_note_follows_the_part_that_arrived(case: Case):
        only_when(noted(case))
        assert whole.startswith(arrived(case)), slack.text()

    # One other failure of the model is sent again, and something arrives;
    # a thread of one post has nothing to cut for a third try.
    def one_failure_of_the_model_is_sent_again_unless_it_was_quiet(case: Case):
        only_when(noted(case))
        failed = case.failed_calls
        only_when(len(failed) == 1 and is_models(failed[0].boundary.name))
        only_when(not quiet(case))
        assert arrived(case), slack.text()

    def a_reply_with_no_note_is_whole(case: Case):
        only_when(not raised(case))
        only_when(not noted(case))
        assert slack.text() == whole

    def failed_markers_leave_the_whole_reply(case: Case):
        only_when(all(call.boundary.name in MARKERS for call in case.failed_calls))
        assert slack.text() == whole

    def one_full_message_leaves_the_whole_reply(case: Case):
        failed = case.failed_calls
        only_when(len(failed) == 1 and failed[0].failure is FULL)
        assert slack.text() == whole

    def a_download_that_fails_for_good_fails_the_reply_before_it_starts(case: Case):
        lasting = any(call.failure in DOWNLOAD_LASTING for call in case.failed("get"))
        only_when(lasting and not raised(case))
        text = slack.text()
        assert text == REPLY_FAILURE_TEXT, text

    # The model is never asked without the files it was meant to see.
    def the_model_is_never_asked_without_the_image(case: Case):
        for request in model.requests:
            assert (image in request) == bool(files)

    def the_bucket_keeps_only_the_image_as_downloaded(case: Case):
        for key, content in s3.objects.items():
            assert copies.get(key) == content, key

    check(
        runs,
        no_streamed_message_is_left_open,
        no_reply_is_left_for_a_shutdown_to_close,
        the_reaction_comes_off_unless_taking_it_off_failed,
        every_stream_from_the_model_is_closed,
        only_a_note_that_could_not_be_posted_fails_the_reply,
        a_reply_that_fails_leaves_a_note_only_when_its_answer_was_lost,
        a_reply_that_fails_leaves_the_part_that_arrived,
        the_note_is_the_timeout_note_when_the_model_was_quiet_or_the_failure_note,
        the_note_is_left_once_or_twice_when_two_closes_got_no_answer,
        the_note_follows_the_part_that_arrived,
        one_failure_of_the_model_is_sent_again_unless_it_was_quiet,
        a_reply_with_no_note_is_whole,
        failed_markers_leave_the_whole_reply,
        one_full_message_leaves_the_whole_reply,
        # With no file, nothing is downloaded.
        *(
            [a_download_that_fails_for_good_fails_the_reply_before_it_starts]
            if files
            else []
        ),
        the_model_is_never_asked_without_the_image,
        the_bucket_keeps_only_the_image_as_downloaded,
    )


def is_models(name: str) -> bool:
    return name in ("acompletion", "async_mock_completion_streaming_obj")
