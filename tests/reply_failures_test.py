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
from typing import Self

import aiohttp
import httpx
import litellm
import litellm.main
import pytest
from cobito import REPLY_FAILURE_TEXT, TIMEOUT_TEXT, DisplayNames, S3FileCache, _files
from cobito._file_cache import GetObjectResponse
from cobito._stream import _open_streams
from footfault import Boundary, Case, Failure, cases, raises, returns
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

    def reset(self) -> None:
        self.messages.clear()
        self.open.clear()
        self.reacted = False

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
    answered = (None, ANY_SLACK_CALL[0], FULL)
    unanswered = [
        call
        for call in case.calls
        if call.boundary.name == "chat_stopStream" and call.failure not in answered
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

    def before() -> None:
        slack.reset()
        model.streams.clear()
        model.requests.clear()
        s3.objects = {}
        _open_streams.clear()
        # The names are kept for the life of the process; every run reads
        # them again, so its calls line up with the first run's.
        monkeypatch.setattr(bolt_listeners, "_names", DisplayNames())

    runs = cases(
        answer, boundaries(slack, model, s3), before=before, second_failures=True
    )
    happy = next(runs)
    whole = slack.text()
    copies = dict(s3.objects)
    assert whole == reply
    assert len(model.streams) == 1
    assert happy.result == (0, None), "the finished reply's stream is closed"
    assert (image in model.requests[0]) == bool(files)
    assert len(copies) == len(files)

    checked = 0
    for case in runs:
        checked += 1
        text = slack.text()
        failed = [
            (call.boundary.name, call.failure)
            for call in case.calls
            if call.failure is not None
        ]
        assert failed, case
        names = [name for name, _ in failed]
        # A message whose closing Slack refused twice has nothing left to
        # close it.
        if names.count("chat_stopStream") < 2:
            assert not slack.open, case
        assert not _open_streams, case
        if "reactions_remove" not in names:
            assert not slack.reacted, case
        assert isinstance(case.result, tuple), case
        open_streams, raised = case.result
        assert open_streams == 0, case
        notes = [note for note in NOTES if note in text]
        quiet = any(failure in QUIET_FAILURES for _, failure in failed)
        if raised is not None:
            # Only a note that could not be posted fails the reply itself.
            assert case.then_call is not None, case
            assert case.then_call.boundary.name == "chat_postMessage", case
            # A note whose answer was lost is in the thread all the same.
            assert len(notes) == (case.then_failure is LOST), (case, text)
            arrived = text
            for note in notes:
                arrived = arrived.replace(f"\n\n{note}", "").replace(note, "")
            assert whole.startswith(arrived), (case, text)
        elif quiet or notes:
            expected = TIMEOUT_TEXT if quiet else REPLY_FAILURE_TEXT
            assert notes == [expected], (case, text)
            assert text.count(expected) in notes_left(case), (case, text)
            arrived = text.replace(f"\n\n{expected}", "").replace(expected, "")
            assert whole.startswith(arrived), (case, text)
            # One other failure of the model is sent again, and something
            # arrives; a thread of one post has nothing to cut for a third
            # try.
            once = len(failed) == 1 and is_models(names[0])
            assert arrived or not once or quiet, (case, text)
        else:
            assert text == whole, case
        if all(name in MARKERS for name in names) or (
            len(failed) == 1 and failed[0][1] is FULL
        ):
            assert text == whole, case
        lasting = any(
            name == "get" and failure in DOWNLOAD_LASTING for name, failure in failed
        )
        if lasting and raised is None:
            assert text == REPLY_FAILURE_TEXT, (case, text)
        # The model is never asked without the files it was meant to see.
        for request in model.requests:
            assert (image in request) == bool(files), case
        for key, content in s3.objects.items():
            assert copies.get(key) == content, (case, key)
    assert checked >= len(happy.calls)


def is_models(name: str) -> bool:
    return name in ("acompletion", "async_mock_completion_streaming_obj")
