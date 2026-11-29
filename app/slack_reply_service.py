"""
This module shows a streamed reply in Slack.

The reply arrives as `ReplyEvent`s and goes into a chat stream: text is
appended as Markdown, which Slack renders as it is, and each tool call shows
in the reply's timeline as a task, in progress while it runs and complete
(or failed, for a rejected call) once it ends. A reply that outgrows one
message continues in the next (see `RotatingChatStream`).
"""

from collections.abc import AsyncIterator

from app.litellm_logic import ReplyEvent, TextDelta, ToolResult, ToolUse
from app.message_logic import tool_chunks
from app.slack_stream_service import RotatingChatStream


async def render_reply_to_slack(
    *,
    streamer: RotatingChatStream,
    events: AsyncIterator[ReplyEvent],
    metadata: dict | None = None,
) -> None:
    """
    Streams the reply events into Slack and finalizes the reply.

    When the events stop with an exception (e.g. a timeout), the reply is left
    open for the caller to finalize with a note saying what went wrong.

    Args:
        streamer (RotatingChatStream): The stream for this reply.
        events (AsyncIterator[ReplyEvent]): The reply as it streams.
        metadata (dict | None): Message metadata for the finished reply.

    Returns:
        None
    """
    active_tool: ToolUse | None = None
    async for event in events:
        match event:
            case ToolUse():
                chunks = tool_chunks(completed=active_tool, started=event)
                active_tool = event
                await streamer.append(chunks=chunks)
            case ToolResult(tool_use_id=tool_use_id, error=error):
                if active_tool is not None and tool_use_id == active_tool.tool_use_id:
                    await streamer.append(
                        chunks=tool_chunks(completed=active_tool, error=error)
                    )
                    active_tool = None
            case TextDelta(text=text):
                if active_tool is not None:
                    await streamer.append(chunks=tool_chunks(completed=active_tool))
                    active_tool = None
                await streamer.append(markdown_text=text)
    await streamer.stop(
        chunks=tool_chunks(completed=active_tool) if active_tool else None,
        metadata=metadata,
    )
