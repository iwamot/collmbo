"""
This module shows a streamed reply in Slack.

The reply arrives as `ReplyEvent`s and goes into a chat stream: text is
appended as Markdown, which Slack renders as it is, and each tool call shows
in the reply's timeline as a task, in progress while it runs and complete
(or failed, for a rejected call) once it ends. A reply that outgrows one
message continues in the next (see `RotatingChatStream`).
"""

from collections.abc import AsyncIterator

from cobito import ReplyEvent, ReplyRenderer, RotatingChatStream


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
    renderer = ReplyRenderer(streamer)
    async for event in events:
        await renderer.handle(event)
    await renderer.finish(metadata=metadata)
