"""What rendering a reply leaves in Slack when the reply or Slack fails.

The reply is two pieces of text, streamed into the fake Slack of
`reply_failures_test`. Each run fails one piece of the reply, or one call to
Slack, in every way it can fail. A failure comes out, so that the caller
knows of it, and a reply that broke off is left open with what had arrived,
for the caller to close with a note.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from cobito import ReplyEvent, RotatingChatStream, TextDelta, close_open_streams
from footfault import Failure, Patch, Result, check, run

from app.slack_reply_service import render_reply_to_slack
from tests.reply_failures_test import (
    ANY_SLACK_CALL,
    CHANNEL,
    PERSON,
    POST,
    TEAM,
    FakeSlack,
)

PIECES = ("It is half ", "past nine.")


class Reply:
    """The reply as it streams, anew each time it is read."""

    def __aiter__(self) -> AsyncIterator[ReplyEvent]:
        return self.events()

    async def events(self) -> AsyncIterator[ReplyEvent]:
        for piece in PIECES:
            yield TextDelta(text=piece)


def test_a_reply_ends_whole_or_the_failure_comes_out():
    slack = FakeSlack()
    reply = Reply()
    streamer = RotatingChatStream(
        slack,
        channel=CHANNEL,
        thread_ts=POST,
        recipient_team_id=TEAM,
        recipient_user_id=PERSON,
        buffer_size=1,
    )
    runs = run(
        render_reply_to_slack,
        kwargs={"streamer": streamer, "events": reply},
        patches=[
            Patch(reply.events, failures=[Failure(TimeoutError("quiet"))]),
            Patch(slack.chat_startStream, failures=ANY_SLACK_CALL),
            Patch(slack.chat_appendStream, failures=ANY_SLACK_CALL),
            Patch(slack.chat_stopStream, failures=ANY_SLACK_CALL),
        ],
        reset=[slack, streamer],
    )
    whole = "".join(PIECES)
    next(runs)
    assert slack.text() == whole
    assert not slack.open

    def the_failure_comes_out(result: Result):
        assert result.raised is result.failures()[0].effect

    def the_reply_is_left_open_with_what_had_arrived(result: Result):
        text = slack.text()
        assert whole.startswith(text)
        assert bool(slack.open) == bool(slack.messages)

    check(runs, the_failure_comes_out, the_reply_is_left_open_with_what_had_arrived)
    # Close what the last run left open, so that no other test finds it.
    asyncio.run(close_open_streams())
