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
paused reply, or leaves a failure note and no question. When the thread was
more than the model takes, the reply goes on with only the posts it took.
A press that fails before its answer is recorded leaves a failure note and
the question as it was, so it can be pressed again; once the answer is
recorded, the reply goes on, and ends whole or with a failure note. When
Slack does not say whether it was recorded, it is recorded again. A press of
a question that was answered already does nothing. An answer that does not fit the
question, here a number that is not one, goes on with nothing: the question
shows what is wrong, or a failure note is left.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import NamedTuple, TypedDict

import httpx2
import litellm
import litellm.main
import pytest
from cobito import (
    REPLY_FAILURE_TEXT,
    TIMEOUT_TEXT,
    ReplyEvent,
    S3PausedRuns,
    TextDelta,
)
from footfault import Failure, Patch, Result, check, run
from litellm import CustomStreamWrapper, ModelResponse
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.request_state import RequestStateSecurity
from mcp_types import ElicitRequest, ElicitRequestFormParams, InputRequiredResult
from slack_bolt.context.async_context import AsyncBoltContext
from slack_sdk.web.async_slack_response import AsyncSlackResponse
from starlette.applications import Starlette

from app import bolt_listeners, elicitation_logic, paused_run_service
from app.bolt_listeners import answer_elicitation, answer_in_thread
from app.elicitation_logic import FIELD_ACTION_ID, Paused, read_paused_metadata
from app.mcp import client_service, config_service, shared_tools_service
from app.mcp.config_logic import normalize_mcp_config
from tests.mcp.client_failures_test import Servers
from tests.reply_failures_test import (
    ANY_SLACK_CALL,
    BOT,
    BOT_AUTH,
    BROKEN,
    CHANNEL,
    CUT_OFF,
    GATEWAY_PAGE,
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
    Model,
    is_unanswered,
    just_started,
    no_wait,
    response,
    shutdown_finds_nothing_to_close,
)

# A server's own address, which its guard against DNS rebinding accepts.
URL = "http://127.0.0.1:8000/mcp"
BUCKET = "paused"
REPLY = "Deleted it."
NOT_DONE = "Could not delete it."
# What the thread's first post says, and the post after it.
FIRST = "what time is it?"
LAST = "And delete the file."
LAST_POST = "1700000000.000200"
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
        thread = await super().conversations_replies(**kwargs)
        messages = thread["messages"]
        assert isinstance(messages, list)
        after = {"type": "message", "user": PERSON, "ts": LAST_POST, "text": LAST}
        return response({"ok": True, "messages": [*messages, after]})

    async def chat_postMessage(self, **kwargs: object) -> AsyncSlackResponse:
        posted = await super().chat_postMessage(**kwargs)
        self.posted[str(posted["ts"])] = kwargs
        return posted

    async def chat_update(self, **kwargs: object) -> AsyncSlackResponse:
        self.updated[str(kwargs["ts"])] = kwargs
        return response({"ok": True, "ts": kwargs["ts"]})

    def update_unanswered(self, **kwargs: object) -> None:
        """The message is updated, and a gateway answers before Slack says so."""
        self.updated[str(kwargs["ts"])] = kwargs
        raise GATEWAY_PAGE

    def asked(self) -> list[str]:
        """The messages that ask, by their ts."""
        return [ts for ts, sent in self.posted.items() if sent.get("metadata")]


class CallingModel(Model):
    """The model: it calls the tool, and once the tool answered, it replies."""

    def __init__(self) -> None:
        super().__init__(REPLY)
        self.tool = ""
        self.file = ""
        # Whether it takes only one of the thread's two posts.
        self.takes_one = False

    def answer(self, messages: object) -> str | ModelResponse:
        if self.takes_one and FIRST in str(messages):
            raise litellm.ContextWindowExceededError(
                "too long", model=MODEL, llm_provider="openai"
            )
        told = [
            str(message.get("content"))
            for message in (messages if isinstance(messages, list) else [])
            if message.get("role") == "tool"
        ]
        if not told:
            return self._call()
        return self.reply if told[-1].startswith("Deleted") else NOT_DONE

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


# How a request to the server fails: it cannot connect, the answer does not
# come in time, or the connection is cut while it comes.
ANY_REQUEST = [
    Failure(httpx2.ConnectError("connection refused")),
    Failure(httpx2.ReadTimeout("")),
    Failure(httpx2.RemoteProtocolError("peer closed connection")),
]
DELETE_FAILURE = Failure(PermissionError("read-only"))


def update_patch(slack: AskingSlack) -> Patch:
    updated = Failure(
        slack.update_unanswered, label="the message updated with no answer"
    )
    return Patch(slack.chat_update, failures=[*ANY_SLACK_CALL, updated])


def only_lost_answers_to_updates(slack: AskingSlack, result: Result) -> bool:
    """Whether all that failed is Slack's answer to an update, and not in
    all three tries."""
    failures = result.failures()
    return (
        len(failures) < 3
        and failures == result.failures(to=slack.chat_update)
        and all(
            is_unanswered(failure.effect) or failure.effect == slack.update_unanswered
            for failure in failures
        )
    )


def raised_by_the_last_failure(slack: AskingSlack, result: Result) -> object:
    effect = result.failures()[-1].effect
    return GATEWAY_PAGE if effect == slack.update_unanswered else effect


def patches(slack: AskingSlack, model: CallingModel, s3: FakeS3) -> list[Patch]:
    slack_calls = (
        slack.conversations_replies,
        slack.users_info,
        slack.chat_startStream,
        slack.chat_appendStream,
        slack.chat_stopStream,
        slack.chat_postMessage,
        slack.reactions_add,
        slack.reactions_remove,
    )
    return [
        *(Patch(call, failures=ANY_SLACK_CALL) for call in slack_calls),
        update_patch(slack),
        Patch(
            model.acompletion,
            failures=[QUIET, LIMITED, UNREACHABLE, BROKEN],
        ),
        Patch(
            litellm.main.async_mock_completion_streaming_obj,
            failures=[READ_QUIET, CUT_OFF],
        ),
        Patch(CustomStreamWrapper.aclose, fake=model.close),
        Patch(httpx2.AsyncClient.send, failures=ANY_REQUEST),
        Patch(desk.delete, failures=[DELETE_FAILURE]),
        Patch(s3.get_object, failures=S3_FAILURES),
        Patch(s3.put_object, failures=S3_FAILURES),
    ]


KEPT = ["in metadata", "in the bucket"]


class Setting(NamedTuple):
    servers: Servers
    slack: AskingSlack
    model: CallingModel
    s3: FakeS3


@pytest.fixture
def setting(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Setting:
    """Collmbo set up with the server, the bucket, and the fakes."""
    # Every append reaches Slack on its own, so the reply can fail between
    # its parts.
    monkeypatch.setattr(bolt_listeners, "SLACK_STREAM_BUFFER_SIZE", 1)
    # LiteLLM sleeps in tasks of its own, so `asyncio.sleep` cannot be patched
    # for the calls to come in the same order.
    monkeypatch.setattr(elicitation_logic, "_SHOW_AGAIN_PAUSES", (0.0, 0.0))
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
    servers = Servers()
    monkeypatch.setattr(client_service, "create_mcp_http_client", servers.client)
    model = CallingModel()
    # The model is the fake everywhere, inside the runs and out, so no
    # request ever leaves the test.
    monkeypatch.setattr(litellm, "acompletion", model.acompletion)
    model.tool = asyncio.run(load_tool(servers))
    # A long name makes the paused reply too big for the message's metadata.
    model.file = "report.txt" if request.param == "in metadata" else "r" * 4000
    return Setting(servers, AskingSlack(), model, s3)


async def load_tool(servers: Servers) -> str:
    await servers.start(serve())
    await shared_tools_service.load_shared_mcp_tools()
    [tool] = shared_tools_service.get_shared_mcp_tools()
    return tool["function"]["name"]


def served(setting: Setting) -> Callable[[], Awaitable[list[object]]]:
    """What starts the server ahead of each run, for a function that takes only
    keyword arguments."""

    async def start() -> list[object]:
        await setting.servers.start(serve())
        return []

    return start


class Asking(TypedDict):
    """What `answer_in_thread` is called with for the post."""

    client: AskingSlack
    channel_id: str
    team_id: str
    bot_user_id: str
    bot_token: str
    bot_scopes: list[str]
    user_id: str
    recipient_user_id: str
    reply_thread_ts: str
    waiting_ts: str
    read_replies: Callable[[], Awaitable[list[dict]]]
    asked: bool


def asking(slack: AskingSlack) -> Asking:
    async def read_replies() -> list[dict]:
        replies = await slack.conversations_replies(channel=CHANNEL, ts=POST)
        messages = replies["messages"]
        assert isinstance(messages, list)
        return messages

    return {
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
    }


Promise = Callable[[Result], None]


def nothing_is_left_open(
    slack: AskingSlack, model: CallingModel
) -> tuple[Promise, ...]:
    """The promises every handler keeps, whatever it was doing."""

    def every_stream_from_the_model_is_closed(result: Result):
        assert model.left_open() == 0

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

    def only_a_note_that_could_not_be_posted_fails_the_handler(result: Result):
        if result.raised is not None:
            refused = result.failures(to=slack.chat_postMessage)
            assert result.raised is refused[-1].effect

    return (
        every_stream_from_the_model_is_closed,
        no_streamed_message_is_left_open,
        no_reply_is_left_for_a_shutdown_to_close,
        the_reaction_comes_off_unless_taking_it_off_failed,
        only_a_note_that_could_not_be_posted_fails_the_handler,
    )


def no_press_is_left_being_handled(result: Result):
    assert not bolt_listeners._answering


def asked_as(result: Result) -> set[object]:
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
        answer_in_thread,
        args=served(setting),
        kwargs={**asking(slack)},
        patches=patches(slack, model, s3),
        reset=[slack, model, desk, s3, just_started(monkeypatch)],
    )
    next(runs)
    assert model.left_open() == 0
    assert len(slack.asked()) == 1
    assert not notes_in(slack)
    assert desk.deleted == []
    assert len(s3.objects) == (model.file != "report.txt")

    def nothing_is_deleted_before_the_person_answers(result: Result):
        assert desk.deleted == []

    def the_question_is_posted_once_at_most(result: Result):
        assert len(slack.asked()) <= 1

    def an_asking_that_fails_leaves_no_note(result: Result):
        if result.raised is not None:
            assert not notes_in(slack)

    # The press finds the paused reply the question keeps.
    def the_press_of_a_question_can_read_back_the_paused_reply(result: Result):
        if result.raised is None:
            asked = slack.asked()
            if asked:
                assert len(asked) == 1
                [ts] = asked
                payload = read_paused_metadata(
                    {"metadata": slack.posted[ts]["metadata"]}
                )
                assert payload is not None
                run = payload.get("run")
                if run is None:
                    kept = s3.objects[payload["run_key"]]
                    run = json.loads(kept)
                assert run["thread_ts"] == POST
                # The last try the model took is what the reply goes on with.
                whole = FIRST in model.requests[-1]
                assert run["from_ts"] == (POST if whole else LAST_POST)
                assert run["until_ts"] == LAST_POST

    def a_question_comes_with_no_failure_note(result: Result):
        if result.raised is None and slack.asked():
            assert not notes_in(slack), slack.text()

    # The server could not be asked, and the model was told so.
    def the_model_says_it_is_not_done_only_when_the_server_could_not_be_asked(
        result: Result,
    ):
        if result.raised is None and not slack.asked() and NOT_DONE in slack.text():
            assert result.failed_calls(to=httpx2.AsyncClient.send)

    def with_no_question_and_no_reply_one_failure_note_is_left(result: Result):
        if result.raised is None and not slack.asked() and NOT_DONE not in slack.text():
            assert len(notes_in(slack)) == 1, slack.text()

    check(
        runs,
        *nothing_is_left_open(slack, model),
        nothing_is_deleted_before_the_person_answers,
        the_question_is_posted_once_at_most,
        an_asking_that_fails_leaves_no_note,
        the_press_of_a_question_can_read_back_the_paused_reply,
        a_question_comes_with_no_failure_note,
        the_model_says_it_is_not_done_only_when_the_server_could_not_be_asked,
        with_no_question_and_no_reply_one_failure_note_is_left,
    )


# What the person typed under the question's second field, a number.
FITS = "2"
DOES_NOT_FIT = "x"


CONTEXT = AsyncBoltContext({"bot_user_id": BOT, "team_id": TEAM, "bot_token": BOT_AUTH})


class Pressed(NamedTuple):
    ts: str
    sent: dict[str, object]
    body: dict[str, object]


def pressed(setting: Setting, typed: str) -> Pressed:
    """A press of Send on the question asking posts, once the model took the
    thread's last post."""
    slack = setting.slack
    setting.model.takes_one = True

    async def ask() -> None:
        await setting.servers.start(serve())
        await answer_in_thread(**asking(slack))

    asyncio.run(ask())
    setting.model.streams.clear()
    [ts] = slack.asked()
    sent = slack.posted[ts]
    slack.question = {
        "ts": ts,
        "thread_ts": POST,
        "text": sent["text"],
        "blocks": sent["blocks"],
        "metadata": sent["metadata"],
    }
    times = {FIELD_ACTION_ID: {"type": "plain_text_input", "value": typed}}
    body = {
        "container": {"channel_id": CHANNEL, "message_ts": ts},
        "message": {"thread_ts": POST},
        "user": {"id": COLLEAGUE},
        "actions": [{"action_id": "collmbo_elicitation_accept"}],
        "state": {"values": {"q0.1": times}},
    }
    return Pressed(ts, sent, body)


@pytest.mark.parametrize("typed", [FITS, DOES_NOT_FIT])
@pytest.mark.parametrize("setting", KEPT, indirect=True)
def test_pressing_send_goes_on_once_or_leaves_the_question_to_press_again(
    setting: Setting, typed: str, monkeypatch: pytest.MonkeyPatch
):
    slack, model, s3 = setting.slack, setting.model, setting.s3
    ts, sent, body = pressed(setting, typed)
    runs = run(
        answer_elicitation,
        args=served(setting),
        kwargs={"context": CONTEXT, "body": body, "client": slack},
        patches=patches(slack, model, s3),
        reset=[slack, model, desk, s3, just_started(monkeypatch)],
    )
    happy = next(runs)
    assert model.left_open() == 0
    promises = (
        answers_that_fit(slack, model, ts, happy)
        if typed == FITS
        else answers_that_do_not_fit(slack, model, ts, sent)
    )
    check(
        runs,
        *nothing_is_left_open(slack, model),
        no_press_is_left_being_handled,
        *promises,
    )


@pytest.mark.parametrize("setting", KEPT, indirect=True)
def test_an_answer_is_recorded_and_gone_on_with_or_its_failure_comes_out(
    setting: Setting, monkeypatch: pytest.MonkeyPatch
):
    slack, s3 = setting.slack, setting.s3
    ts, _, body = pressed(setting, FITS)
    went_on: list[dict[str, object]] = []

    async def go_on(**kwargs: object) -> None:
        went_on.append(kwargs)

    runs = run(
        bolt_listeners._answer_elicitation,
        kwargs={
            "context": CONTEXT,
            "body": body,
            "client": slack,
            "channel_id": CHANNEL,
            "message_ts": ts,
        },
        patches=[
            Patch(slack.conversations_replies, failures=ANY_SLACK_CALL),
            update_patch(slack),
            Patch(s3.get_object, failures=S3_FAILURES),
            Patch(bolt_listeners.answer_in_thread, fake=go_on),
        ],
        reset=[slack, went_on],
    )
    next(runs)
    assert COLLEAGUE in str(slack.updated[ts]["blocks"])
    [reply] = went_on
    # It goes on as the one who asked, and shows live to the one who answered.
    assert (reply["user_id"], reply["recipient_user_id"]) == (PERSON, COLLEAGUE)
    assert (reply["reply_thread_ts"], reply["waiting_ts"]) == (POST, ts)
    # Whoever pressed the button is told when nothing comes of it.
    assert reply["asked"] is True

    def a_lost_answer_to_the_update_is_gone_on_from(result: Result):
        if only_lost_answers_to_updates(slack, result):
            assert result.raised is None
            assert ts in slack.updated
            assert len(went_on) == 1

    def any_other_failure_comes_out(result: Result):
        if not only_lost_answers_to_updates(slack, result):
            assert result.raised is raised_by_the_last_failure(slack, result)

    def nothing_is_gone_on_with_after_it(result: Result):
        if result.raised is not None:
            assert not went_on

    check(
        runs,
        a_lost_answer_to_the_update_is_gone_on_from,
        any_other_failure_comes_out,
        nothing_is_gone_on_with_after_it,
    )


def test_an_answer_is_shown_in_three_tries_or_its_failure_comes_out():
    slack = AskingSlack()
    shown = {"text": "desk asks:", "blocks": [{"type": "divider"}]}
    runs = run(
        bolt_listeners._show_answer,
        args=[slack],
        kwargs={"channel_id": CHANNEL, "message_ts": POST, **shown},
        patches=[update_patch(slack), Patch(asyncio.sleep, fake=no_wait)],
        reset=[slack],
    )
    update = {"channel": CHANNEL, "ts": POST, **shown}
    next(runs)
    assert slack.updated == {POST: update}

    def every_try_sends_the_same(result: Result):
        tries = result.calls(to=slack.chat_update)
        assert [call.kwargs for call in tries] == [update] * len(tries)

    def a_lost_answer_leaves_it_shown(result: Result):
        if only_lost_answers_to_updates(slack, result):
            assert result.raised is None
            assert slack.updated == {POST: update}

    def it_gives_up_on_a_refusal_or_the_third_lost_answer(result: Result):
        if not only_lost_answers_to_updates(slack, result):
            assert result.raised is raised_by_the_last_failure(slack, result)
            assert len(result.calls(to=slack.chat_update)) <= 3

    check(
        runs,
        every_try_sends_the_same,
        a_lost_answer_leaves_it_shown,
        it_gives_up_on_a_refusal_or_the_third_lost_answer,
    )


def test_a_pause_is_set_aside_and_the_rest_of_the_reply_is_given_as_it_comes():
    pause = Paused(blocks=[], text="Delete it?", metadata={})
    said = [TextDelta(text="Shall I"), TextDelta(text=" delete it?")]

    class Reply:
        async def events(self) -> AsyncIterator[ReplyEvent | Paused]:
            yield said[0]
            yield pause
            yield said[1]

    reply = Reply()
    paused: list[Paused] = []
    runs = run(
        bolt_listeners._set_aside_pause,
        args=lambda: [reply.events(), paused],
        patches=[Patch(reply.events, failures=[Failure(TimeoutError("quiet"))])],
        reset=[paused],
    )
    assert next(runs).return_value == said
    assert paused == [pause]

    def the_failure_comes_out_after_what_had_come(result: Result):
        assert result.raised is result.failures()[0].effect
        came = result.return_value
        assert came == said[: len(came)]
        # The pause came between the two.
        assert paused == [pause] or len(came) < 2

    check(runs, the_failure_comes_out_after_what_had_come)


def answers_that_fit(
    slack: AskingSlack, model: CallingModel, ts: str, happy: Result
) -> tuple[Promise, ...]:
    """The answer is recorded, and then the reply goes on with it."""
    assert desk.deleted == [model.file]
    # The question says who answered it, and the reply goes on as the one who
    # asked.
    assert COLLEAGUE in str(slack.updated[ts]["blocks"])
    assert asked_as(happy) == {PERSON}
    assert REPLY in slack.text()
    assert not notes_in(slack)

    def recorded() -> bool:
        return ts in slack.updated

    def ended_without_a_note(result: Result) -> bool:
        return result.raised is None and not notes_in(slack)

    def the_reply_goes_on_as_the_one_who_asked(result: Result):
        assert asked_as(result) <= {PERSON}

    def the_file_is_deleted_once_at_most(result: Result):
        assert len(desk.deleted) <= 1

    # Slack never said the answer was recorded: the question may be left as
    # it was, to be pressed again, and nothing was done.
    def an_answer_not_known_to_be_recorded_deletes_nothing(result: Result):
        tries = result.calls(to=slack.chat_update)
        if tries == result.failed_calls(to=slack.chat_update):
            assert desk.deleted == []

    def an_answer_that_was_not_recorded_leaves_a_failure_note_unless_posting_it_failed(
        result: Result,
    ):
        if not recorded():
            notes = notes_in(slack)
            assert len(notes) == 1 or result.raised is not None, slack.text()

    # Slack may have taken the buttons away without saying so.
    def a_lost_answer_to_the_record_leaves_the_tool_run_and_the_reply_given(
        result: Result,
    ):
        if only_lost_answers_to_updates(slack, result):
            assert desk.deleted == [model.file]
            assert REPLY in slack.text()
            assert not notes_in(slack)

    def a_reply_that_goes_on_and_leaves_no_note_ends_whole(result: Result):
        if recorded() and ended_without_a_note(result):
            assert REPLY in slack.text() or NOT_DONE in slack.text(), slack.text()

    def a_reply_that_goes_on_and_fails_leaves_one_note_at_most(result: Result):
        if recorded() and not ended_without_a_note(result):
            assert len(notes_in(slack)) <= 1, slack.text()

    return (
        the_reply_goes_on_as_the_one_who_asked,
        the_file_is_deleted_once_at_most,
        an_answer_not_known_to_be_recorded_deletes_nothing,
        an_answer_that_was_not_recorded_leaves_a_failure_note_unless_posting_it_failed,
        a_lost_answer_to_the_record_leaves_the_tool_run_and_the_reply_given,
        a_reply_that_goes_on_and_leaves_no_note_ends_whole,
        a_reply_that_goes_on_and_fails_leaves_one_note_at_most,
    )


def answers_that_do_not_fit(
    slack: AskingSlack, model: CallingModel, ts: str, sent: dict[str, object]
) -> tuple[Promise, ...]:
    """The press goes on with nothing: the question shows what is wrong, for
    the person to send again. When it cannot be shown, a failure note says so
    in the thread instead, and the question is left as it was."""
    assert desk.deleted == []
    # The question shows the problem, under the field it is in.
    assert "Times: " not in str(sent["blocks"])
    assert "Times: " in str(slack.updated[ts]["blocks"])
    shown = slack.text()
    assert not notes_in(slack)
    assert not model.streams

    def nothing_is_deleted(result: Result):
        assert desk.deleted == []

    def the_model_is_not_asked(result: Result):
        assert not model.streams

    def with_no_note_the_question_shows_what_is_wrong(result: Result):
        if result.raised is None and not notes_in(slack):
            assert slack.text() == shown
            assert ts in slack.updated

    def with_a_failure_note_the_question_is_left_as_it_was(result: Result):
        if result.raised is None:
            notes = notes_in(slack)
            if notes:
                assert notes == [REPLY_FAILURE_TEXT], slack.text()
                # Its buttons are there either way, to be pressed again.
                if slack.update_unanswered not in [
                    failure.effect for failure in result.failures()
                ]:
                    assert ts not in slack.updated

    return (
        nothing_is_deleted,
        the_model_is_not_asked,
        with_no_note_the_question_shows_what_is_wrong,
        with_a_failure_note_the_question_is_left_as_it_was,
    )
