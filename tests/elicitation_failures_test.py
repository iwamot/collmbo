"""What asking someone for a tool, and their answer, leave when one call fails.

A reply here asks before a tool acts, as it does for a post. The model calls
a tool of a real MCP server, running in the test's own process and reached
over HTTP through ASGI, and the tool asks to confirm before it deletes a
file. The reply pauses: it is kept in the asking message's metadata, or in
a bucket when it does not fit, and the question is posted. Pressing the
question's Send button then goes on with the reply: the tool is called
again with the answer and deletes the file, and the model replies. Slack,
the bucket, and the model are the fakes of `reply_failures_test`, and each
run fails one of the calls, at every position and in every way that call
can fail.

Whatever fails, the file is never deleted without the answer, and never
twice; no streamed message is left open; the reaction that went on comes
off unless taking it off is what failed; and every stream from the model
is closed. Asking either posts the question, whose press can read back the
paused reply, or leaves a failure note and no question. A press that fails
before its answer is recorded leaves a failure note and the question as it
was, so it can be pressed again; once the answer is recorded, the reply goes
on, and ends whole or with a failure note.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from typing import NamedTuple

import aiohttp
import httpx2
import litellm
import litellm.main
import pytest
from cobito import REPLY_FAILURE_TEXT, TIMEOUT_TEXT, S3PausedRuns
from cobito._stream import _open_streams
from footfault import Failure, Patch, Result, check, run
from litellm import CustomStreamWrapper, ModelResponse
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.request_state import RequestStateSecurity
from mcp_types import ElicitRequest, ElicitRequestFormParams, InputRequiredResult
from slack_bolt.context.async_context import AsyncBoltContext
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_slack_response import AsyncSlackResponse
from starlette.applications import Starlette

from app import bolt_listeners, paused_run_service
from app.bolt_listeners import answer_elicitation, answer_in_thread
from app.elicitation_logic import FIELD_ACTION_ID, read_paused_metadata
from app.mcp import client_service, config_service, shared_tools_service
from app.mcp.config_logic import normalize_mcp_config
from app.paused_run_service import load_paused_run
from tests.reply_failures_test import (
    ANY_SLACK_CALL,
    BOT,
    BOT_AUTH,
    BROKEN,
    CHANNEL,
    CUT_OFF,
    LIMITED,
    MODEL,
    PERSON,
    POST,
    QUIET,
    READ_QUIET,
    S3_FAILURES,
    TEAM,
    UNREACHABLE,
    FakeS3,
    FakeSlack,
    just_started,
    response,
)

# A server's own address, which its guard against DNS rebinding accepts.
URL = "http://127.0.0.1:8000/mcp"
BUCKET = "paused"
REPLY = "Deleted it."
NOT_DONE = "Could not delete it."
# Someone else in the channel, who may answer for the person too.
COLLEAGUE = "U0AAA0002"
NOTES = (REPLY_FAILURE_TEXT, TIMEOUT_TEXT)
# Every server built here seals the state it asks with under the same key,
# as one server would across its restarts.
SEALED = RequestStateSecurity(keys=[b"k" * 32])


class Desk:
    """Where the server's tool deletes files, counting what it deleted."""

    def __init__(self) -> None:
        self.deleted: list[str] = []

    def delete(self, name: str) -> None:
        self.deleted.append(name)


desk = Desk()


def serve() -> Starlette:
    """A server whose tool asks before it deletes; each runs only once."""
    server = MCPServer("desk", request_state_security=SEALED)

    @server.tool()
    def delete_file(name: str, ctx: Context) -> str | InputRequiredResult:
        """Delete a file, once the person agrees."""
        answers = ctx.input_responses or {}
        if "confirm" not in answers:
            return InputRequiredResult(
                input_requests={
                    "confirm": ElicitRequest(
                        params=ElicitRequestFormParams(
                            message=f"Delete {name}?",
                            requested_schema={
                                "type": "object",
                                "properties": {
                                    "note": {"type": "string"},
                                    "times": {"type": "number", "title": "Times"},
                                },
                            },
                        )
                    )
                },
                request_state="asked",
            )
        desk.delete(name)
        return f"Deleted {name}."

    return server.streamable_http_app(json_response=True, stateless_http=True)


class AskingSlack(FakeSlack):
    """The thread, which also keeps what its messages carry and their updates."""

    def __init__(self) -> None:
        super().__init__()
        self.posted: dict[str, dict[str, object]] = {}
        self.updated: dict[str, dict[str, object]] = {}
        self.question: dict[str, object] | None = None

    async def conversations_replies(self, **kwargs: object) -> AsyncSlackResponse:
        if self.question is not None and kwargs.get("ts") == self.question["ts"]:
            return response({"ok": True, "messages": [self.question]})
        return await super().conversations_replies(**kwargs)

    async def chat_postMessage(self, **kwargs: object) -> AsyncSlackResponse:
        posted = await super().chat_postMessage(**kwargs)
        self.posted[str(posted["ts"])] = kwargs
        return posted

    async def chat_update(self, **kwargs: object) -> AsyncSlackResponse:
        self.updated[str(kwargs["ts"])] = kwargs
        return response({"ok": True, "ts": kwargs["ts"]})

    def asked(self) -> list[str]:
        """The messages that ask, by their ts."""
        return [ts for ts, sent in self.posted.items() if sent.get("metadata")]


class Model:
    """The model: it calls the tool, and once the tool answered, it replies."""

    def __init__(self) -> None:
        self.tool = ""
        self.file = ""
        self.streams: list[CustomStreamWrapper] = []
        self._acompletion = litellm.acompletion

    async def acompletion(self, **kwargs: object) -> object:
        messages = kwargs.get("messages")
        tool = [
            str(message.get("content"))
            for message in (messages if isinstance(messages, list) else [])
            if message.get("role") == "tool"
        ]
        if not tool:
            mock: str | ModelResponse = self._call()
        else:
            mock = REPLY if tool[-1].startswith("Deleted") else NOT_DONE
        result = await self._acompletion(
            **{**kwargs, "model": MODEL}, mock_response=mock
        )
        if isinstance(result, CustomStreamWrapper):
            self.streams.append(result)
        return result

    def _call(self) -> ModelResponse:
        arguments = f'{{"name": "{self.file}"}}'
        call = {
            "id": "call-1",
            "type": "function",
            "function": {"name": self.tool, "arguments": arguments},
        }
        message = {"role": "assistant", "content": None, "tool_calls": [call]}
        return ModelResponse(
            choices=[{"index": 0, "finish_reason": "tool_calls", "message": message}]
        )

    def open_streams(self) -> int:
        return sum(not stream._closed for stream in self.streams)


# How a request to the server fails: it cannot connect, the answer does not
# come in time, or the connection is cut while it comes.
ANY_REQUEST = [
    Failure(httpx2.ConnectError("connection refused")),
    Failure(httpx2.ReadTimeout("timed out")),
    Failure(httpx2.RemoteProtocolError("peer closed connection")),
]
DELETE_FAILURE = Failure(PermissionError("read-only"))


def patches(slack: AskingSlack, model: Model, s3: FakeS3) -> list[Patch]:
    slack_calls = (
        slack.conversations_replies,
        slack.users_info,
        slack.chat_startStream,
        slack.chat_appendStream,
        slack.chat_stopStream,
        slack.chat_postMessage,
        slack.chat_update,
        slack.reactions_add,
        slack.reactions_remove,
    )
    return [
        *(Patch(call, failures=ANY_SLACK_CALL) for call in slack_calls),
        Patch(
            model.acompletion,
            failures=[QUIET, LIMITED, UNREACHABLE, BROKEN],
        ),
        Patch(
            litellm.main.async_mock_completion_streaming_obj,
            failures=[READ_QUIET, CUT_OFF],
        ),
        Patch(httpx2.AsyncClient.send, failures=ANY_REQUEST),
        Patch(desk.delete, failures=[DELETE_FAILURE]),
        Patch(s3.get_object, failures=S3_FAILURES),
        Patch(s3.put_object, failures=S3_FAILURES),
    ]


class Outcome(NamedTuple):
    """What a run left: the model's open streams, and what it raised."""

    open_streams: int
    raised: Exception | None


# Only a note that could not be posted fails the handler itself.
SLACK_FAILURES = (SlackApiError, aiohttp.ClientError, TimeoutError)
KEPT = ["in metadata", "in the bucket"]


class Setting(NamedTuple):
    servers: list[Starlette]
    slack: AskingSlack
    model: Model
    s3: FakeS3


@pytest.fixture
def setting(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Setting:
    """Collmbo set up with the server, the bucket, and the fakes."""
    # Every append reaches Slack on its own, so the reply can fail between
    # its parts.
    monkeypatch.setattr(bolt_listeners, "SLACK_STREAM_BUFFER_SIZE", 1)
    config = {"servers": [{"name": "desk", "url": URL, "auth_type": "none"}]}
    monkeypatch.setattr(config_service, "mcp_config", normalize_mcp_config(config))
    monkeypatch.setattr(shared_tools_service, "_loaded", {})
    monkeypatch.setattr(client_service, "_LISTINGS", type(client_service._LISTINGS)())
    # The desk is one for every test.
    desk.deleted.clear()
    s3 = FakeS3()
    monkeypatch.setattr(paused_run_service, "PAUSED_RUN_BUCKET", BUCKET)
    monkeypatch.setattr(
        paused_run_service, "_paused_runs", lambda: S3PausedRuns(s3, bucket=BUCKET)
    )
    servers: list[Starlette] = []

    def local_client(
        headers: dict[str, str] | None = None, **_: object
    ) -> httpx2.AsyncClient:
        # Its requests reach the latest server, in this process.
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=servers[-1]), headers=headers
        )

    monkeypatch.setattr(client_service, "create_mcp_http_client", local_client)
    model = Model()
    # The model is the fake everywhere, inside the runs and out, so no
    # request ever leaves the test.
    monkeypatch.setattr(litellm, "acompletion", model.acompletion)
    model.tool = asyncio.run(on_a_server(servers, load_tool))
    # A long name makes the paused reply too big for the message's metadata.
    model.file = "report.txt" if request.param == "in metadata" else "r" * 4000
    return Setting(servers, AskingSlack(), model, s3)


async def load_tool() -> str:
    await shared_tools_service.load_shared_mcp_tools()
    [tool] = shared_tools_service.get_shared_mcp_tools()
    return tool["function"]["name"]


async def on_a_server[T](
    servers: list[Starlette], run: Callable[[], Awaitable[T]]
) -> T:
    """Run with a server of its own: a server's sessions run only once."""
    servers.append(serve())
    async with servers[-1].router.lifespan_context(servers[-1]):
        return await run()


def asking(setting: Setting) -> Callable[[], Coroutine[object, object, Outcome]]:
    slack, model = setting.slack, setting.model

    async def read_replies() -> list[dict]:
        replies = await slack.conversations_replies(channel=CHANNEL, ts=POST)
        messages = replies["messages"]
        assert isinstance(messages, list)
        return messages

    async def ask() -> Outcome:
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
        except SLACK_FAILURES as error:
            raised = error
        # Counted while the loop still runs: once it ends, it closes what
        # was left open.
        return Outcome(model.open_streams(), raised)

    return lambda: on_a_server(setting.servers, ask)


Promise = Callable[[Result[Outcome]], None]


def nothing_is_left_open(slack: AskingSlack) -> tuple[Promise, ...]:
    """The promises every handler keeps, whatever it was doing."""

    def every_stream_from_the_model_is_closed(result: Result[Outcome]):
        assert result.return_value.open_streams == 0

    # A message whose closing Slack refused twice has nothing left to close
    # it.
    def no_streamed_message_is_left_open(result: Result[Outcome]):
        if len(result.failed_calls(to=slack.chat_stopStream)) < 2:
            assert not slack.open

    def no_reply_is_left_for_a_shutdown_to_close(result: Result[Outcome]):
        assert not _open_streams

    def the_reaction_comes_off_unless_taking_it_off_failed(result: Result[Outcome]):
        if not result.failed_calls(to=slack.reactions_remove):
            assert not slack.reacted

    def only_a_note_that_could_not_be_posted_fails_the_handler(result: Result[Outcome]):
        if result.return_value.raised is not None:
            assert result.failed_calls()[-1] is not None
            assert result.failed_calls(to=slack.chat_postMessage)

    return (
        every_stream_from_the_model_is_closed,
        no_streamed_message_is_left_open,
        no_reply_is_left_for_a_shutdown_to_close,
        the_reaction_comes_off_unless_taking_it_off_failed,
        only_a_note_that_could_not_be_posted_fails_the_handler,
    )


def no_press_is_left_being_handled(result: Result[Outcome]):
    assert not bolt_listeners._answering


def asked_as(result: Result[Outcome]) -> set[object]:
    """Who the model was told it is answering."""
    return {call.kwargs.get("user") for call in result.calls(to=litellm.acompletion)}


def notes_in(slack: AskingSlack) -> list[str]:
    text = slack.text()
    return [note for note in NOTES if note in text]


@pytest.mark.parametrize("setting", KEPT, indirect=True)
def test_asking_posts_a_question_its_press_can_read_or_leaves_a_note(
    setting: Setting, monkeypatch: pytest.MonkeyPatch
):
    slack, model, s3 = setting.slack, setting.model, setting.s3

    runs = run(
        asking(setting),
        patches(slack, model, s3),
        reset=[slack, model, desk, s3, just_started(monkeypatch)],
    )
    happy = next(runs)
    assert happy.return_value == Outcome(0, None)
    assert len(slack.asked()) == 1
    assert not notes_in(slack)
    assert desk.deleted == []
    assert len(s3.objects) == (model.file != "report.txt")

    def nothing_is_deleted_before_the_person_answers(result: Result[Outcome]):
        assert desk.deleted == []

    def the_question_is_posted_once_at_most(result: Result[Outcome]):
        assert len(slack.asked()) <= 1

    def an_asking_that_fails_leaves_no_note(result: Result[Outcome]):
        if result.return_value.raised is not None:
            assert not notes_in(slack)

    # The press finds the paused reply the question keeps.
    def the_press_of_a_question_can_read_back_the_paused_reply(result: Result[Outcome]):
        if result.return_value.raised is None:
            asked = slack.asked()
            if asked:
                assert len(asked) == 1
                [ts] = asked
                payload = read_paused_metadata(
                    {"metadata": slack.posted[ts]["metadata"]}
                )
                assert payload is not None
                run = asyncio.run(load_paused_run(payload))
                assert run["thread_ts"] == POST

    def a_question_comes_with_no_failure_note(result: Result[Outcome]):
        if result.return_value.raised is None and slack.asked():
            assert not notes_in(slack), slack.text()

    # The server could not be asked, and the model was told so.
    def the_model_says_it_is_not_done_only_when_the_server_could_not_be_asked(
        result: Result[Outcome],
    ):
        if (
            result.return_value.raised is None
            and not slack.asked()
            and NOT_DONE in slack.text()
        ):
            assert result.failed_calls(to=httpx2.AsyncClient.send)

    def with_no_question_and_no_reply_one_failure_note_is_left(result: Result[Outcome]):
        if (
            result.return_value.raised is None
            and not slack.asked()
            and NOT_DONE not in slack.text()
        ):
            assert len(notes_in(slack)) == 1, slack.text()

    check(
        runs,
        *nothing_is_left_open(slack),
        nothing_is_deleted_before_the_person_answers,
        the_question_is_posted_once_at_most,
        an_asking_that_fails_leaves_no_note,
        the_press_of_a_question_can_read_back_the_paused_reply,
        a_question_comes_with_no_failure_note,
        the_model_says_it_is_not_done_only_when_the_server_could_not_be_asked,
        with_no_question_and_no_reply_one_failure_note_is_left,
    )


@pytest.mark.parametrize("setting", KEPT, indirect=True)
def test_pressing_send_goes_on_once_or_leaves_the_question_to_press_again(
    setting: Setting, monkeypatch: pytest.MonkeyPatch
):
    slack, model, s3 = setting.slack, setting.model, setting.s3
    # The question pressed here is the one asking posts with nothing failing.
    assert asyncio.run(asking(setting)()) == Outcome(0, None)
    model.streams.clear()
    [ts] = slack.asked()
    sent = slack.posted[ts]
    slack.question = {
        "ts": ts,
        "thread_ts": POST,
        "text": sent["text"],
        "blocks": sent["blocks"],
        "metadata": sent["metadata"],
    }
    body = {
        "container": {"channel_id": CHANNEL, "message_ts": ts},
        "message": {"thread_ts": POST},
        "user": {"id": COLLEAGUE},
        "actions": [{"action_id": "collmbo_elicitation_accept"}],
        "state": {"values": {}},
    }
    context = AsyncBoltContext(
        {"bot_user_id": BOT, "team_id": TEAM, "bot_token": BOT_AUTH}
    )

    async def press() -> Outcome:
        raised = None
        try:
            await answer_elicitation(context=context, body=body, client=slack)
        except SLACK_FAILURES as error:
            raised = error
        return Outcome(model.open_streams(), raised)

    runs = run(
        lambda: on_a_server(setting.servers, press),
        patches(slack, model, s3),
        reset=[slack, model, desk, s3, just_started(monkeypatch)],
    )
    happy = next(runs)
    assert happy.return_value == Outcome(0, None)
    assert desk.deleted == [model.file]
    # The question says who answered it, and the reply goes on as the one who
    # asked.
    assert COLLEAGUE in str(slack.updated[ts]["blocks"])
    assert asked_as(happy) == {PERSON}
    assert REPLY in slack.text()
    assert not notes_in(slack)

    def recorded() -> bool:
        return ts in slack.updated

    def ended_without_a_note(result: Result[Outcome]) -> bool:
        return result.return_value.raised is None and not notes_in(slack)

    def the_reply_goes_on_as_the_one_who_asked(result: Result[Outcome]):
        assert asked_as(result) <= {PERSON}

    def the_file_is_deleted_once_at_most(result: Result[Outcome]):
        assert len(desk.deleted) <= 1

    # The answer was not recorded: the question is left as it was, to be
    # pressed again, and nothing was done.
    def an_answer_that_was_not_recorded_deletes_nothing(result: Result[Outcome]):
        if not recorded():
            assert desk.deleted == []

    def an_answer_that_was_not_recorded_leaves_a_failure_note_unless_posting_it_failed(
        result: Result[Outcome],
    ):
        if not recorded():
            notes = notes_in(slack)
            assert len(notes) == 1 or result.return_value.raised is not None, (
                slack.text()
            )

    def a_reply_that_goes_on_and_leaves_no_note_ends_whole(result: Result[Outcome]):
        if recorded() and ended_without_a_note(result):
            assert REPLY in slack.text() or NOT_DONE in slack.text(), slack.text()

    def a_reply_that_goes_on_and_fails_leaves_one_note_at_most(result: Result[Outcome]):
        if recorded() and not ended_without_a_note(result):
            assert len(notes_in(slack)) <= 1, slack.text()

    check(
        runs,
        *nothing_is_left_open(slack),
        the_reply_goes_on_as_the_one_who_asked,
        the_file_is_deleted_once_at_most,
        no_press_is_left_being_handled,
        an_answer_that_was_not_recorded_deletes_nothing,
        an_answer_that_was_not_recorded_leaves_a_failure_note_unless_posting_it_failed,
        a_reply_that_goes_on_and_leaves_no_note_ends_whole,
        a_reply_that_goes_on_and_fails_leaves_one_note_at_most,
    )


@pytest.mark.parametrize("setting", KEPT, indirect=True)
def test_sending_an_answer_with_problems_shows_them_or_a_note_and_does_nothing(
    setting: Setting, monkeypatch: pytest.MonkeyPatch
):
    """Send under a question whose answer does not fit it, here a number
    that is not one, goes on with nothing: the question shows what is wrong,
    for the person to send again. When it cannot be shown, a failure note
    says so in the thread instead, and the question is left as it was."""
    slack, model, s3 = setting.slack, setting.model, setting.s3
    assert asyncio.run(asking(setting)()) == Outcome(0, None)
    model.streams.clear()
    [ts] = slack.asked()
    sent = slack.posted[ts]
    slack.question = {
        "ts": ts,
        "thread_ts": POST,
        "text": sent["text"],
        "blocks": sent["blocks"],
        "metadata": sent["metadata"],
    }
    times = {FIELD_ACTION_ID: {"type": "plain_text_input", "value": "x"}}
    body = {
        "container": {"channel_id": CHANNEL, "message_ts": ts},
        "message": {"thread_ts": POST},
        "user": {"id": PERSON},
        "actions": [{"action_id": "collmbo_elicitation_accept"}],
        "state": {"values": {"q0.1": times}},
    }
    context = AsyncBoltContext(
        {"bot_user_id": BOT, "team_id": TEAM, "bot_token": BOT_AUTH}
    )

    async def press() -> Outcome:
        raised = None
        try:
            await answer_elicitation(context=context, body=body, client=slack)
        except SLACK_FAILURES as error:
            raised = error
        return Outcome(model.open_streams(), raised)

    runs = run(
        lambda: on_a_server(setting.servers, press),
        patches(slack, model, s3),
        reset=[slack, model, desk, s3, just_started(monkeypatch)],
    )
    happy = next(runs)
    assert happy.return_value == Outcome(0, None)
    assert desk.deleted == []
    # The question shows the problem, under the field it is in.
    assert "Times: " not in str(sent["blocks"])
    assert "Times: " in str(slack.updated[ts]["blocks"])
    shown = slack.text()
    assert not notes_in(slack)
    assert not model.streams

    def nothing_is_deleted(result: Result[Outcome]):
        assert desk.deleted == []

    def the_model_is_not_asked(result: Result[Outcome]):
        assert not model.streams

    def with_no_note_the_question_shows_what_is_wrong(result: Result[Outcome]):
        if result.return_value.raised is None and not notes_in(slack):
            assert slack.text() == shown
            assert ts in slack.updated

    def with_a_failure_note_the_question_is_left_as_it_was(result: Result[Outcome]):
        if result.return_value.raised is None:
            notes = notes_in(slack)
            if notes:
                assert notes == [REPLY_FAILURE_TEXT], slack.text()
                assert ts not in slack.updated

    check(
        runs,
        *nothing_is_left_open(slack),
        nothing_is_deleted,
        the_model_is_not_asked,
        no_press_is_left_being_handled,
        with_no_note_the_question_shows_what_is_wrong,
        with_a_failure_note_the_question_is_left_as_it_was,
    )
