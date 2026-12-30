"""
A reply in a Slack thread, from its start to its end.
"""

import logging
from collections.abc import AsyncGenerator
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass

from cobito import (
    Arrival,
    FileCache,
    ReplyEvent,
    ReplyRenderer,
    RotatingChatStream,
    streamed_reply,
    waiting_reaction,
)
from slack_sdk.web.async_client import AsyncWebClient

from app.bolt_logic import read_reply_failure
from app.elicitation_logic import Paused
from app.elicitation_service import set_aside_pause
from app.env import SLACK_STREAM_BUFFER_SIZE
from app.s3_service import open_file_cache

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OpenReply:
    """What a reply is made with while it is open."""

    streamer: RotatingChatStream
    # The copies of files to look in before downloading them.
    file_cache: FileCache | None


@asynccontextmanager
async def failure_logged() -> AsyncGenerator[None]:
    """Have a failure of the body end in the log."""
    try:
        yield
    except Exception as error:
        failure = read_reply_failure(error)
        logger.log(failure.level, failure.reason, exc_info=True)


@asynccontextmanager
async def open_reply(
    client: AsyncWebClient,
    *,
    channel_id: str,
    thread_ts: str,
    team_id: str | None,
    recipient_user_id: str,
    waiting_ts: str,
) -> AsyncGenerator[OpenReply]:
    """
    Have a reply open in a thread while the body makes it.

    A post is marked as being worked on meanwhile. A failure of the body, and
    the app stopping, are told in the thread, and a failure goes no further
    than the log.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        channel_id (str): The channel of the reply.
        thread_ts (str): The thread of the reply.
        team_id (str | None): The workspace's team ID.
        recipient_user_id (str): Who the reply streams live for.
        waiting_ts (str): The post to mark.

    Yields:
        OpenReply: What to make the reply with.
    """
    async with (
        failure_logged(),
        open_file_cache(team_id) as file_cache,
        streamed_reply(
            client,
            channel=channel_id,
            thread_ts=thread_ts,
            recipient_team_id=team_id,
            recipient_user_id=recipient_user_id,
            buffer_size=SLACK_STREAM_BUFFER_SIZE,
            note_for=lambda error: read_reply_failure(error).text,
        ) as streamer,
        waiting_reaction(client, channel_id=channel_id, message_ts=waiting_ts),
    ):
        yield OpenReply(streamer, file_cache)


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
