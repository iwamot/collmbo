"""Slack chat streaming with rollover past the message length limit.

Slack caps one streamed message at an undocumented total length (about
12,000 characters, measured 2026-11-27): once the accumulated text would
cross it, chat.appendStream and chat.stopStream fail with `msg_too_long`.
Long replies are normal, so a reply moves on to a fresh streamed
message in the same thread, and the reader sees it continue there.

Where it moves on is chosen where it can be: past SOFT_MESSAGE_LENGTH the
message ends at the next paragraph break outside a code block, so no code
block or table is cut in two. A paragraph that reaches Slack's limit first
is cut where Slack refuses it: the full message is finalized as it stands,
the text the SDK helper had not yet delivered is replayed into the fresh
one, and a code block the cut fell inside is opened again there.
"""

from __future__ import annotations

import logging

from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_chat_stream import AsyncChatStream
from slack_sdk.web.async_client import AsyncWebClient

from app.slack_stream_logic import (
    SOFT_MESSAGE_LENGTH,
    PendingAppends,
    is_message_too_long,
    open_fence,
    split_point,
)

logger = logging.getLogger(__name__)


class RotatingChatStream:
    """A streaming reply that rolls over to a new message when one fills up.

    Wraps the SDK's `AsyncChatStream` with the same append/stop surface. On
    `msg_too_long` the current message is finalized as-is (a normal stop, no
    error shown), a new stream opens in the same thread, and the undelivered
    tail continues there.

    The stream opens lazily, on the first append: a run that delivers
    nothing to render (a failure before the first token) leaves no message
    behind. The waiting reaction, not an empty stream, is what shows the
    reply is being worked on.
    """

    def __init__(
        self,
        client: AsyncWebClient,
        *,
        channel: str,
        thread_ts: str,
        recipient_team_id: str | None,
        recipient_user_id: str | None,
        buffer_size: int,
    ):
        self._client = client
        self._channel = channel
        self._thread_ts = thread_ts
        self._recipient_team_id = recipient_team_id
        self._recipient_user_id = recipient_user_id
        self._buffer_size = buffer_size
        self._streamer: AsyncChatStream | None = None
        self._pending = PendingAppends()
        # The markdown handed to the current message, delivered or not.
        self._text = ""

    async def append(
        self,
        *,
        markdown_text: str | None = None,
        chunks: list[dict] | None = None,
    ) -> None:
        """
        Append to the reply, rolling over to a new message if it is full.

        Args:
            markdown_text (str | None): Markdown to append to the reply.
            chunks (list[dict] | None): Streaming chunks (e.g. task updates).

        Returns:
            None
        """
        if self._streamer is None:
            self._streamer = await self._new_streamer()
        if markdown_text and not chunks:
            split = split_point(self._text, markdown_text, SOFT_MESSAGE_LENGTH)
            if split is not None:
                at, fence = split
                # The part up to the break is appended as it is: checked
                # again, it would end at the same break.
                if at > 0:
                    await self._append_or_rotate(markdown_text=markdown_text[:at])
                await self._move_on(fence=fence)
                if at < len(markdown_text):
                    await self.append(markdown_text=markdown_text[at:])
                return
        await self._append_or_rotate(markdown_text=markdown_text, chunks=chunks)

    async def stop(
        self,
        *,
        markdown_text: str | None = None,
        chunks: list[dict] | None = None,
    ) -> None:
        """
        Finalize the reply, rolling over first if the close would overflow.

        A reply that never opened and closes with no new content is a no-op:
        the SDK helper's stop would start a stream just to close it, leaving
        an empty message in the thread.

        Args:
            markdown_text (str | None): Markdown to append before closing.
            chunks (list[dict] | None): Streaming chunks to close with.

        Returns:
            None
        """
        if self._streamer is None and markdown_text is None and not chunks:
            return
        self._pending.record(markdown_text=markdown_text, chunks=chunks)
        if self._streamer is None:
            self._streamer = await self._new_streamer()
        try:
            await self._streamer.stop(markdown_text=markdown_text, chunks=chunks)
        except SlackApiError as error:
            if not is_message_too_long(error):
                raise
            await self._rotate()
            await self._require_streamer().stop()
        else:
            self._pending.clear()

    async def _rotate(self) -> None:
        """Finalize the full message and continue in a fresh one.

        Replays the undelivered appends into the new stream directly on the
        SDK helper: if even the replay overflows (a single oversized delta),
        the error propagates to the caller's failure handling rather than
        rotating forever.
        """
        current = self._require_streamer()
        if current.ts is not None:
            await self._client.chat_stopStream(channel=self._channel, ts=current.ts)
        logger.debug(
            "Streamed message hit the length limit; continuing in a new message "
            "(channel: %s, thread: %s)",
            self._channel,
            self._thread_ts,
        )
        replay = self._pending.drain()
        undelivered = "".join(item.markdown_text or "" for item in replay)
        # Slack closes the code block a finalized message ends inside, so the
        # one the cut fell in is opened again for the rest of it.
        fence = open_fence(self._text[: len(self._text) - len(undelivered)])
        self._text = ""
        self._streamer = await self._new_streamer()
        if fence is not None:
            await self._append_to_streamer(markdown_text=fence + "\n", chunks=None)
        for item in replay:
            await self._append_to_streamer(
                markdown_text=item.markdown_text, chunks=item.chunks
            )

    async def _append_or_rotate(
        self, *, markdown_text: str | None, chunks: list[dict] | None = None
    ) -> None:
        """Append to the current message, rolling over where Slack refuses."""
        try:
            await self._append_to_streamer(markdown_text=markdown_text, chunks=chunks)
        except SlackApiError as error:
            if not is_message_too_long(error):
                raise
            await self._rotate()

    async def _move_on(self, *, fence: str | None) -> None:
        """Finalize the current message at a break and open the next one.

        The SDK helper delivers what it still holds as it stops. Should that
        overflow after all, the usual rollover takes the message from there,
        and the reply already continues in a fresh one. A break inside a code
        block opens the next message with the block's fence.
        """
        try:
            await self._require_streamer().stop()
        except SlackApiError as error:
            if not is_message_too_long(error):
                raise
            await self._rotate()
            return
        self._pending.clear()
        self._text = ""
        self._streamer = await self._new_streamer()
        if fence is not None:
            await self._append_or_rotate(markdown_text=fence + "\n")

    async def _append_to_streamer(
        self, *, markdown_text: str | None, chunks: list[dict] | None
    ) -> None:
        """Append to the open stream, keeping the append until it lands.

        The SDK helper returns a response only for a call that reached the
        API; a buffered call returns None, leaving the append in the tail
        for a rollover to replay.
        """
        self._pending.record(markdown_text=markdown_text, chunks=chunks)
        self._text += markdown_text or ""
        response = await self._require_streamer().append(
            markdown_text=markdown_text, chunks=chunks
        )
        if response is not None:
            self._pending.clear()

    async def _new_streamer(self) -> AsyncChatStream:
        return await self._client.chat_stream(
            channel=self._channel,
            thread_ts=self._thread_ts,
            recipient_team_id=self._recipient_team_id,
            recipient_user_id=self._recipient_user_id,
            task_display_mode="plan",
            buffer_size=self._buffer_size,
        )

    def _require_streamer(self) -> AsyncChatStream:
        if self._streamer is None:
            raise RuntimeError("The stream has not been opened by an append")
        return self._streamer
