"""What a reply leaves in its thread when one call to Slack or the model fails.

`answer_in_thread` runs here as it runs for a post: it reads the thread and
the names in it from Slack, streams the model's reply through LiteLLM, and
renders it back. Slack is a fake that keeps the thread's state. The model is
LiteLLM's own mock response, so the reply streams through LiteLLM's stream
wrapper as a provider's would, and each chunk the provider sends is a call
of its own. Each run fails exactly one of the calls, at every position and
in every way that call can fail.

Whatever fails, the reply must not raise, no streamed message may be left
open, the reaction that went on must come off unless taking it off is what
failed, and every stream from the model must be closed by the time the
handler returns, not left for the event loop to close once nothing refers to
it. The thread must end with either the whole reply or the part that arrived
followed by one note: the timeout note when the model did not answer in
time, and the failure note otherwise. A failure before anything arrived is
sent again unless the model did not answer in time, so it leaves the whole
reply.
"""

from __future__ import annotations

import aiohttp
import httpx
import litellm
import litellm.main
import pytest
from cobito import REPLY_FAILURE_TEXT, TIMEOUT_TEXT, DisplayNames
from cobito._stream import _open_streams
from footfault import Boundary, Failure, cases, raises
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
        self._acompletion = litellm.acompletion

    async def acompletion(self, **kwargs: object) -> object:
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


def boundaries(slack: FakeSlack, model: Model) -> list[Boundary]:
    def boundary(name: str, failures: list[Failure]) -> Boundary:
        return Boundary(slack, name, answer=getattr(slack, name), failures=failures)

    return [
        boundary("conversations_replies", ANY_SLACK_CALL),
        boundary("users_info", ANY_SLACK_CALL),
        boundary("chat_startStream", ANY_SLACK_CALL),
        boundary("chat_appendStream", [*ANY_SLACK_CALL, FULL]),
        boundary("chat_stopStream", [*ANY_SLACK_CALL, FULL]),
        boundary("chat_postMessage", ANY_SLACK_CALL),
        *(boundary(name, ANY_SLACK_CALL) for name in MARKERS),
        Boundary(
            litellm,
            "acompletion",
            answer=model.acompletion,
            failures=[QUIET, LIMITED, UNREACHABLE, BROKEN, TOO_LONG],
        ),
        Boundary(
            litellm.main,
            "async_mock_completion_streaming_obj",
            answer=litellm.main.async_mock_completion_streaming_obj,
            failures=[READ_QUIET, CUT_OFF],
        ),
    ]


@pytest.mark.parametrize("reply", ["It is half past nine.", "Hi."])
def test_one_failed_call_leaves_the_reply_or_a_note_and_nothing_open(
    reply: str, monkeypatch: pytest.MonkeyPatch
):
    # Every append reaches Slack on its own, so the reply can fail between
    # its parts.
    monkeypatch.setattr(bolt_listeners, "SLACK_STREAM_BUFFER_SIZE", 1)
    slack = FakeSlack()
    model = Model(reply)

    async def read_replies() -> list[dict]:
        response = await slack.conversations_replies(channel=CHANNEL, ts=POST)
        messages = response["messages"]
        assert isinstance(messages, list)
        return messages

    async def answer() -> int:
        await answer_in_thread(
            client=slack,
            channel_id=CHANNEL,
            team_id=TEAM,
            bot_user_id=BOT,
            # Only files are downloaded with it, and the thread has none.
            bot_token=None,
            bot_scopes=None,
            user_id=PERSON,
            recipient_user_id=PERSON,
            reply_thread_ts=POST,
            waiting_ts=POST,
            read_replies=read_replies,
        )
        # Counted while the loop still runs: once it ends, it closes what
        # was left open.
        return model.open_streams()

    def before() -> None:
        slack.reset()
        model.streams.clear()
        _open_streams.clear()
        # The names are kept for the life of the process; every run reads
        # them again, so its calls line up with the first run's.
        monkeypatch.setattr(bolt_listeners, "_names", DisplayNames())

    runs = cases(answer, boundaries(slack, model), before=before)
    happy = next(runs)
    whole = slack.text()
    assert whole == reply
    assert len(model.streams) == 1
    assert happy.result == 0, "the finished reply's stream is closed"

    checked = 0
    for case in runs:
        checked += 1
        text = slack.text()
        assert case.failed_call is not None
        failed = case.failed_call.boundary.name
        assert not slack.open, str(case)
        assert not _open_streams, str(case)
        if failed != "reactions_remove":
            assert not slack.reacted, str(case)
        assert case.result == 0, str(case)
        notes = [note for note in NOTES if note in text]
        quiet = case.failure in QUIET_FAILURES
        if quiet or notes:
            expected = TIMEOUT_TEXT if quiet else REPLY_FAILURE_TEXT
            assert notes == [expected], (str(case), text)
            assert text.count(expected) == 1, (str(case), text)
            arrived = text.replace(f"\n\n{expected}", "").replace(expected, "")
            assert whole.startswith(arrived), (str(case), text)
            # The model's other failures are sent again until something
            # arrives.
            assert arrived or not is_models(failed) or quiet, (str(case), text)
        else:
            assert text == whole, str(case)
        if case.failure is FULL or failed in MARKERS:
            assert text == whole, str(case)
    assert checked >= len(happy.calls)


def is_models(name: str) -> bool:
    return name in ("acompletion", "async_mock_completion_streaming_obj")
