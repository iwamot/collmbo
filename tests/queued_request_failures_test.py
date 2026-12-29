"""What a request from outside Slack is answered with when a call fails.

A request reaches Collmbo from a queue, and nobody Slack verified sent it,
so its answer runs as nobody: the model is offered no one's own tools and is
told no one's ID, even in a DM where the person who wrote before has signed
in to a server. Each run fails one of the calls to Slack or the model, at every
position and in every way it can fail, and once more each call that failure
brought about, a resend to the model among them.

Whatever fails, every time the model is asked, it is asked as nobody and the
request is the last thing said. `reply_failures_test` checks the rest of what
a failure leaves; here the thread ends with the whole reply or a note.
"""

from __future__ import annotations

import time

import litellm
import litellm.main
import pytest
from cobito import QueuedRequest
from footfault import Result, check, run

from app import bolt_listeners
from app.bolt_listeners import answer_queued_request
from app.litellm_logic import EMPTY_REPLY_TEXT
from app.mcp import config_service, oauth_tools_service
from app.mcp.config_logic import normalize_mcp_config
from app.tools_service import get_all_tools
from tests.reply_failures_test import (
    BOT,
    BOT_AUTH,
    NOTES,
    PERSON,
    POST,
    TEAM,
    FakeS3,
    FakeSlack,
    Model,
    just_started,
    patches,
)

DM = "D0AAA0001"
PROMPT = "Summarize today's alerts."
REPLY = "Two alerts fired."
# A tool of a server the person signed in to.
OWN_TOOL = {
    "type": "function",
    "function": {
        "name": "mail__send",
        "description": "Send mail as the person.",
        "parameters": {"type": "object", "properties": {}},
    },
}


@pytest.mark.parametrize("reply", [REPLY, ""])
def test_a_request_is_answered_with_no_ones_tools(
    reply: str, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(config_service, "mcp_config", normalize_mcp_config(None))
    monkeypatch.setattr(bolt_listeners, "open_file_cache", lambda _: None)
    session = {"expires_at": int(time.time()) + 3600, "tools": [OWN_TOOL]}
    monkeypatch.setattr(
        oauth_tools_service, "user_oauth_sessions", {PERSON: {"mail": session}}
    )
    # Answered for the person, the same thread would offer their tools.
    assert OWN_TOOL in get_all_tools(channel=DM, user_id=PERSON)
    slack = FakeSlack()
    model = Model(reply)

    runs = run(
        answer_queued_request,
        kwargs={
            "client": slack,
            "request": QueuedRequest(channel=DM, prompt=PROMPT, thread_ts=POST),
            "thread_ts": POST,
            "team_id": TEAM,
            "bot_user_id": BOT,
            "bot_token": BOT_AUTH,
            "bot_scopes": [],
        },
        patches=patches(slack, model, FakeS3()),
        reset=[slack, model, just_started(monkeypatch)],
    )
    happy = next(runs)
    # A request asks the bot itself, so a model that wrote nothing is told of.
    whole = reply or EMPTY_REPLY_TEXT
    assert slack.text() == whole
    assert len(happy.calls(to=litellm.acompletion)) == 1

    def asked(result: Result) -> list[dict[str, object]]:
        return [call.kwargs for call in result.calls(to=litellm.acompletion)]

    def last_said(kwargs: dict[str, object]) -> object:
        messages = kwargs["messages"]
        assert isinstance(messages, list)
        return [m for m in messages if m["role"] == "user"][-1]["content"]

    def the_model_is_asked_as_nobody(result: Result):
        for kwargs in asked(result):
            assert kwargs["user"] is None

    def no_ones_own_tools_are_offered(result: Result):
        for kwargs in asked(result):
            tools = kwargs["tools"]
            assert isinstance(tools, list)
            assert OWN_TOOL not in tools

    # The request is the turn's last words, and nobody's.
    def the_request_is_the_last_thing_said(result: Result):
        for kwargs in asked(result):
            assert last_said(kwargs) == [{"type": "text", "text": PROMPT}]

    def the_thread_ends_with_the_whole_reply_or_a_note(result: Result):
        if result.raised is None:
            text = slack.text()
            assert text == whole or any(note in text for note in NOTES), text

    check(
        runs,
        the_model_is_asked_as_nobody,
        no_ones_own_tools_are_offered,
        the_request_is_the_last_thing_said,
        the_thread_ends_with_the_whole_reply_or_a_note,
    )
