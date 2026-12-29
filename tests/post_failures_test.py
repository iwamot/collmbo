"""What posts in a thread leave when reading the thread's parent fails.

`respond_to_new_post` runs here for a post that does not mention the bot, as
people continue a thread: either one the bot started, or one among people.
Whether such a post is meant for the bot turns on the thread's parent post,
which Slack's conversations.history gives. Slack is the fake of
`reply_failures_test`, and each run fails that read, in every way it can
fail. The reply itself is
`reply_failures_test`'s to check, so here it only records which posts it was
asked to answer.

A post the bot cannot tell is meant for it gets no answer and leaves nothing
in Slack: in a thread among people a note would be noise, and in the bot's
own thread a person can mention the bot to be answered. A failed read is not
taken for an answer either way: the next post in the thread reads the parent
again, and is answered when the thread is the bot's.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping

import pytest
from cobito import ParentMentions
from footfault import Patch, Result, check, run
from slack_bolt.context.async_context import AsyncBoltContext
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from app import bolt_listeners
from app.bolt_listeners import respond_to_new_post
from tests.reply_failures_test import (
    ANY_SLACK_CALL,
    BOT,
    CHANNEL,
    PERSON,
    TEAM,
    FakeSlack,
    response,
)

PARENT = "1700000000.000100"
POSTS = ["1700000000.000200", "1700000000.000300"]
# Who started the thread, and whether the bot answers what follows in it.
THREADS = {
    "the bot's": ({"user": BOT, "text": "It is half past nine."}, True),
    "among people": ({"user": PERSON, "text": "Lunch at noon?"}, False),
}


class ThreadSlack(FakeSlack):
    """Slack with the thread's parent post."""

    def __init__(self, parent: Mapping[str, str]) -> None:
        super().__init__()
        self.parent = parent

    async def conversations_history(self, **_: object) -> AsyncSlackResponse:
        post = {"type": "message", "ts": PARENT, **self.parent}
        return response({"ok": True, "messages": [post], "has_more": False})


def posted(ts: str) -> dict[str, str]:
    return {
        "type": "message",
        "channel": CHANNEL,
        "user": PERSON,
        "text": "sounds good",
        "ts": ts,
        "thread_ts": PARENT,
    }


@pytest.mark.parametrize("thread", THREADS)
def test_a_post_the_bot_cannot_tell_is_for_it_leaves_nothing(
    thread: str, monkeypatch: pytest.MonkeyPatch
):
    parent, bots = THREADS[thread]
    slack = ThreadSlack(parent)
    context = AsyncBoltContext(
        {"channel_id": CHANNEL, "user_id": PERSON, "bot_user_id": BOT, "team_id": TEAM}
    )
    answered: list[str] = []

    async def answer(**kwargs: object) -> None:
        waiting = kwargs["waiting_ts"]
        assert isinstance(waiting, str)
        # The post mentions nobody, so the model may leave it at that.
        assert kwargs["asked"] is False
        answered.append(waiting)

    # The next post is answered here too, once the run is over.
    monkeypatch.setattr(bolt_listeners, "answer_in_thread", answer)

    def forget_the_thread() -> None:
        monkeypatch.setattr(bolt_listeners, "_parent_mentions", ParentMentions())

    runs = run(
        respond_to_new_post,
        kwargs={"context": context, "payload": posted(POSTS[0]), "client": slack},
        patches=[Patch(slack.conversations_history, failures=ANY_SLACK_CALL)],
        reset=[slack, answered, forget_the_thread],
    )
    next(runs)
    assert answered == (POSTS[:1] if bots else [])
    assert slack.text() == ""

    def nothing_is_raised_or_left_in_slack(result: Result[None]):
        assert result.raised is None
        assert slack.text() == ""
        assert not slack.reacted

    def the_post_is_not_answered(result: Result[None]):
        assert answered == []

    def the_next_post_is_answered_in_the_bots_thread(result: Result[None]):
        asyncio.run(
            respond_to_new_post(context=context, payload=posted(POSTS[1]), client=slack)
        )
        assert answered == (POSTS[1:] if bots else [])

    checked = check(
        runs,
        nothing_is_raised_or_left_in_slack,
        the_post_is_not_answered,
        the_next_post_is_answered_in_the_bots_thread,
    )
    assert checked == len(ANY_SLACK_CALL)
