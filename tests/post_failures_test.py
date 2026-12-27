"""What posts in a thread leave when reading the thread's parent fails.

`respond_to_new_post` runs here for two posts in a row in one thread, neither
mentioning the bot, as people continue a thread: either one the bot started,
or one among people. Whether such a post is meant for the bot turns on the
thread's parent post, which Slack's conversations.history gives. Slack is the
fake of `reply_failures_test`, and each run fails that read, at every
position and in every way it can fail. The reply itself is
`reply_failures_test`'s to check, so here it only records which posts it was
asked to answer.

A post the bot cannot tell is meant for it gets no answer and leaves nothing
in Slack: in a thread among people a note would be noise, and in the bot's
own thread a person can mention the bot to be answered. A failed read is not
taken for an answer either way: the next post in the thread reads the parent
again, and is answered when the thread is the bot's.
"""

from __future__ import annotations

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
        answered.append(waiting)

    async def post_twice() -> None:
        for ts in POSTS:
            payload = {
                "type": "message",
                "channel": CHANNEL,
                "user": PERSON,
                "text": "sounds good",
                "ts": ts,
                "thread_ts": PARENT,
            }
            await respond_to_new_post(context=context, payload=payload, client=slack)

    def forget_the_thread() -> None:
        monkeypatch.setattr(bolt_listeners, "_parent_mentions", ParentMentions())

    patches = [
        Patch(slack.conversations_history, failures=ANY_SLACK_CALL),
        Patch(bolt_listeners.answer_in_thread, fake=answer),
    ]
    runs = run(post_twice, patches, reset=[slack, answered, forget_the_thread])
    happy = next(runs)
    assert happy.return_value is None
    assert answered == (POSTS if bots else [])
    assert slack.text() == ""

    # Either the first read fails, or both do.
    def a_failed_read_is_made_again_for_the_next_post(result: Result[None]):
        assert len(result.calls(to=slack.conversations_history)) == len(POSTS)

    def only_a_post_whose_parent_was_read_is_answered_and_only_in_the_bots_thread(
        result: Result[None],
    ):
        assert answered == (POSTS[len(result.failed_calls()) :] if bots else [])

    def nothing_is_left_in_slack(result: Result[None]):
        assert slack.text() == ""
        assert not slack.reacted

    checked = check(
        runs,
        a_failed_read_is_made_again_for_the_next_post,
        only_a_post_whose_parent_was_read_is_answered_and_only_in_the_bots_thread,
        nothing_is_left_in_slack,
    )
    assert checked == 2 * len(ANY_SLACK_CALL)
