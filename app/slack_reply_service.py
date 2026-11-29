"""
This module shows a streamed reply in Slack.

The reply arrives as `ReplyEvent`s and goes into a chat stream: text is
appended as Markdown, which Slack renders as it is, and each tool call shows
in the reply's timeline as a task, in progress while it runs and complete
(or failed, for a rejected call) once it ends. A reply that outgrows one
message continues in the next (see `RotatingChatStream`).
"""

import logging
from collections.abc import AsyncIterator

from app.litellm_logic import ReplyEvent, TextDelta, ToolResult, ToolUse
from app.slack_stream_logic import tool_chunks
from app.slack_stream_service import RotatingChatStream

logger = logging.getLogger(__name__)


async def render_reply_to_slack(
    *,
    streamer: RotatingChatStream,
    events: AsyncIterator[ReplyEvent],
) -> None:
    """
    Streams the reply events into Slack and finalizes the reply.

    The reply is finalized even when the events stop with an exception (e.g.
    a timeout), so what had streamed stays as a finished message. While an
    exception is propagating, a failure to finalize is only logged so that
    the original cause reaches the user instead of being replaced.

    Args:
        streamer (RotatingChatStream): The stream for this reply.
        events (AsyncIterator[ReplyEvent]): The reply as it streams.

    Returns:
        None
    """
    tools: dict[str, ToolUse] = {}
    try:
        async for event in events:
            match event:
                case TextDelta(text=text):
                    await streamer.append(markdown_text=text)
                case ToolUse(tool_use_id=tool_use_id):
                    tools[tool_use_id] = event
                    await streamer.append(chunks=tool_chunks(event, "in_progress"))
                case ToolResult(tool_use_id=tool_use_id, error=error):
                    await streamer.append(
                        chunks=tool_chunks(
                            tools.pop(tool_use_id), "error" if error else "complete"
                        )
                    )
    except Exception:
        try:
            await streamer.stop()
        except Exception:
            logger.warning("Failed to finalize the reply", exc_info=True)
        raise
    await streamer.stop()
