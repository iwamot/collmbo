"""
A reply in a Slack thread, from its start to its end.
"""

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass

from cobito import (
    SHUTDOWN_TEXT,
    Arrival,
    ReplyEvent,
    ReplyRenderer,
    RotatingChatStream,
    WaitingReaction,
    report_reply_failure,
)
from slack_sdk.web.async_client import AsyncWebClient

from app.attempt import attempt
from app.bolt_logic import read_reply_failure
from app.elicitation_logic import Paused
from app.elicitation_service import set_aside_pause

logger = logging.getLogger(__name__)


@dataclass
class ReplyUnderWay:
    """What a reply has opened so far."""

    # Where a failure is told, once the reply has a message.
    streamer: RotatingChatStream | None = None


@asynccontextmanager
async def marked_as_waiting(
    client: AsyncWebClient, *, channel_id: str, message_ts: str
) -> AsyncGenerator[None]:
    """
    Have a post marked as being worked on while the body runs.

    A mark that cannot be put is left off.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        channel_id (str): The channel of the post.
        message_ts (str): The post.
    """
    waiting = WaitingReaction(client, channel_id=channel_id, message_ts=message_ts)
    try:
        await waiting.add()
        yield
    finally:
        # Not handled when it fails: `clear` does not raise then, and the mark
        # stays, which is only a marker on a post already replied to.
        await waiting.clear()


@asynccontextmanager
async def failure_told(
    client: AsyncWebClient, reply: ReplyUnderWay, *, channel_id: str, thread_ts: str
) -> AsyncGenerator[None]:
    """
    Have a failure of the body told in the thread, and raised only as one of
    telling it.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        reply (ReplyUnderWay): The reply, for its stream once it has one.
        channel_id (str): The channel of the reply.
        thread_ts (str): The thread of the reply.
    """
    try:
        yield
    except Exception as error:
        failure = read_reply_failure(error)
        logger.log(failure.level, failure.reason, exc_info=True)
        await report_reply_failure(
            client,
            channel_id=channel_id,
            thread_ts=thread_ts,
            streamer=reply.streamer,
            text=failure.text,
        )


@asynccontextmanager
async def stop_told(
    client: AsyncWebClient, reply: ReplyUnderWay, *, channel_id: str, thread_ts: str
) -> AsyncGenerator[None]:
    """
    Tell in a thread that the app stopped before the body showed anything.

    A reply that shows already is closed with the same words by
    `cobito.close_open_streams`.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        reply (ReplyUnderWay): What the reply has opened so far.
        channel_id (str): The channel of the thread.
        thread_ts (str): The thread.
    """
    try:
        yield
    except asyncio.CancelledError:
        if reply.streamer is None or reply.streamer.ts is None:
            await attempt(
                lambda: client.chat_postMessage(
                    channel=channel_id, thread_ts=thread_ts, text=SHUTDOWN_TEXT
                ),
                failure="Could not tell a thread that its reply was stopped",
            )
        raise


@asynccontextmanager
async def reply_under_way(
    client: AsyncWebClient, *, channel_id: str, thread_ts: str, waiting_ts: str
) -> AsyncGenerator[ReplyUnderWay]:
    """
    Have a post marked as being worked on while the body replies to it.

    However the body ends, the mark goes. A failure is told in the thread, and
    is raised only as one of telling it. So is the app stopping, when nothing
    of the reply shows yet.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        channel_id (str): The channel of the reply.
        thread_ts (str): The thread of the reply.
        waiting_ts (str): The post to mark.

    Yields:
        ReplyUnderWay: For the body to note what it opens.
    """
    reply = ReplyUnderWay()
    async with (
        marked_as_waiting(client, channel_id=channel_id, message_ts=waiting_ts),
        failure_told(client, reply, channel_id=channel_id, thread_ts=thread_ts),
        stop_told(client, reply, channel_id=channel_id, thread_ts=thread_ts),
    ):
        yield reply


async def show_reply(
    streamer: RotatingChatStream,
    events: AsyncGenerator[ReplyEvent | Paused],
    *,
    arrival: Arrival,
    metadata: dict | None,
) -> list[Paused]:
    """
    Show a reply in its thread as it streams.

    Args:
        streamer (RotatingChatStream): The reply's messages.
        events (AsyncGenerator[ReplyEvent | Paused]): The reply.
        arrival (Arrival): Is told when the reply begins to arrive.
        metadata (dict | None): What the reply's last message is to keep.

    Returns:
        list[Paused]: The question the reply stopped for, if it did.
    """
    paused: list[Paused] = []
    renderer = ReplyRenderer(streamer)
    # A failed Slack call stops the reading here, so the reply is closed here
    # too, and the model's stream with it.
    async with aclosing(events):
        async for event in arrival.watch(set_aside_pause(events, paused)):
            await renderer.handle(event)
        await renderer.finish(metadata=metadata)
    return paused
