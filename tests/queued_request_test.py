"""What a request from outside Slack is answered with.

A request reaches Collmbo from a queue, and nobody Slack verified sent it,
so its answer runs as nobody: the model is offered no one's own tools and
is told no one's ID, even in a DM where the person who wrote before has
signed in to a server. The same thread answered for that person offers
their tools, so the request is what keeps them out.
"""

from __future__ import annotations

import asyncio
import time

import litellm
import pytest
from cobito import DisplayNames, QueuedRequest
from cobito._stream import _open_streams

from app import bolt_listeners
from app.bolt_listeners import answer_in_thread, answer_queued_request
from app.mcp import oauth_tools_service
from tests.reply_failures_test import (
    BOT,
    BOT_AUTH,
    PERSON,
    POST,
    TEAM,
    FakeSlack,
    Model,
)

DM = "D0AAA0001"
PROMPT = "Summarize today's alerts."
# A tool of a server the person signed in to.
OWN_TOOL = {
    "type": "function",
    "function": {
        "name": "mail__send",
        "description": "Send mail as the person.",
        "parameters": {"type": "object", "properties": {}},
    },
}


@pytest.mark.parametrize("asker", ["the person", "a request"])
def test_a_request_is_answered_with_no_ones_tools(
    asker: str, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(bolt_listeners, "_names", DisplayNames())
    monkeypatch.setattr(oauth_tools_service, "user_oauth_sessions", {})
    oauth_tools_service.set_user_oauth_session(
        PERSON, "mail", "token", int(time.time()) + 3600, [OWN_TOOL]
    )
    slack = FakeSlack()
    model = Model("Two alerts fired.")
    asked: list[dict[str, object]] = []

    async def completion(**kwargs: object) -> object:
        asked.append(kwargs)
        return await model.acompletion(**kwargs)

    monkeypatch.setattr(litellm, "acompletion", completion)

    async def read_replies() -> list[dict]:
        response = await slack.conversations_replies(channel=DM, ts=POST)
        messages = response["messages"]
        assert isinstance(messages, list)
        return messages

    async def answer() -> None:
        if asker == "the person":
            await answer_in_thread(
                client=slack,
                channel_id=DM,
                team_id=TEAM,
                bot_user_id=BOT,
                bot_token=BOT_AUTH,
                bot_scopes=[],
                user_id=PERSON,
                recipient_user_id=PERSON,
                reply_thread_ts=POST,
                waiting_ts=POST,
                read_replies=read_replies,
            )
        else:
            await answer_queued_request(
                client=slack,
                request=QueuedRequest(channel=DM, prompt=PROMPT, thread_ts=POST),
                thread_ts=POST,
                team_id=TEAM,
                bot_user_id=BOT,
                bot_token=BOT_AUTH,
                bot_scopes=[],
            )

    asyncio.run(answer())
    assert not _open_streams
    assert slack.text() == "Two alerts fired."
    [kwargs] = asked
    tools = kwargs.get("tools")
    assert isinstance(tools, list)
    messages = kwargs.get("messages")
    assert isinstance(messages, list)
    if asker == "the person":
        assert OWN_TOOL in tools
        assert kwargs.get("user") == PERSON
        return
    assert OWN_TOOL not in tools
    assert kwargs.get("user") is None
    # The request is the turn's last words, and nobody's.
    asking = [message for message in messages if message["role"] == "user"]
    assert asking[-1]["content"] == [{"type": "text", "text": PROMPT}]
