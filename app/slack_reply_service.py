"""
This module shows a streamed reply in Slack.

The reply arrives as `ReplyEvent`s. Text goes into an in-progress message that
is rewritten with chat.update as it grows, with the loading character at the
end while more may follow. A message whose text passes
`SLACK_REPLY_TEXT_MAX_BYTES` is finished and the reply continues in a fresh
one, and so is a message that holds visible text when a tool-calling turn
ends, so the next turn has a message of its own.
"""

import logging
import threading
from collections.abc import Iterator

from slack_sdk.web import SlackResponse, WebClient

from app.env import (
    SLACK_FORMATTING_ENABLED,
    SLACK_LOADING_CHARACTER,
    SLACK_UPDATE_TEXT_BUFFER_SIZE,
)
from app.litellm_logic import (
    ReplyEvent,
    TextDelta,
    ToolRoundStart,
    has_visible_text,
)
from app.message_logic import (
    build_slack_reply_text,
    exceeds_slack_reply_text_limit,
)

logger = logging.getLogger(__name__)


def render_reply_to_slack(
    *,
    client: WebClient,
    channel: str,
    thread_ts: str | None,
    wip_reply: dict | SlackResponse,
    events: Iterator[ReplyEvent],
) -> None:
    """
    Shows the reply events in Slack, starting in the in-progress message.

    Args:
        client (WebClient): The Slack WebClient instance.
        channel (str): The Slack channel ID.
        thread_ts (Optional[str]): The timestamp of the thread to reply to.
        wip_reply (Union[dict, SlackResponse]): The message to stream into first.
        events (Iterator[ReplyEvent]): The reply as it streams.

    Returns:
        None
    """
    content = ""
    buffered_text = ""
    threads: list[threading.Thread] = []
    is_too_long = False
    completed = False
    try:
        for event in events:
            match event:
                case TextDelta(text=text):
                    if is_too_long:
                        finish_reply_message(
                            client=client,
                            channel=channel,
                            wip_reply=wip_reply,
                            content=content,
                            threads=threads,
                        )
                        wip_reply = post_loading_placeholder(
                            client=client, channel=channel, thread_ts=thread_ts
                        )
                        content, buffered_text, threads = "", "", []
                        is_too_long = False
                    content += text
                    buffered_text += text
                    if len(buffered_text) >= SLACK_UPDATE_TEXT_BUFFER_SIZE:
                        spawn_update_reply_text(
                            client=client,
                            channel=channel,
                            wip_reply=wip_reply,
                            assistant_content=content,
                            threads=threads,
                        )
                        buffered_text = ""
                        is_too_long = exceeds_slack_reply_text_limit(
                            build_slack_reply_text(
                                content, formatting_enabled=SLACK_FORMATTING_ENABLED
                            )
                        )
                case ToolRoundStart():
                    finish_reply_message(
                        client=client,
                        channel=channel,
                        wip_reply=wip_reply,
                        content=content,
                        threads=threads,
                    )
                    # A turn that showed no visible text (e.g. a pure tool
                    # call, or whitespace-only content from a reasoning model)
                    # leaves its placeholder for the next turn instead of
                    # stacking another one -- this is what stops multi-step
                    # replies from spamming loaders.
                    if has_visible_text(content):
                        wip_reply = post_loading_placeholder(
                            client=client, channel=channel, thread_ts=thread_ts
                        )
                    content, buffered_text, threads = "", "", []
                    is_too_long = False
        completed = True
    finally:
        # Runs even when the reply is aborted (e.g. by a timeout), so the
        # partial reply does not keep showing the loading character forever.
        # While an exception is propagating, a failure here is only logged so
        # that the original cause reaches the user instead of being replaced.
        try:
            finish_reply_message(
                client=client,
                channel=channel,
                wip_reply=wip_reply,
                content=content,
                threads=threads,
            )
        except Exception:
            if completed:
                raise
            logger.warning("Failed to update the final reply", exc_info=True)


def finish_reply_message(
    *,
    client: WebClient,
    channel: str,
    wip_reply: dict | SlackResponse,
    content: str,
    threads: list[threading.Thread],
) -> None:
    """
    Waits for pending updates, then shows the message without the loading character.

    Args:
        client (WebClient): The Slack WebClient instance.
        channel (str): The Slack channel ID.
        wip_reply (Union[dict, SlackResponse]): The message to finish.
        content (str): The assistant content streamed into the message.
        threads (list[threading.Thread]): The pending update threads.

    Returns:
        None
    """
    for t in threads:
        try:
            t.join()
        except Exception:
            logger.debug("Failed to join thread", exc_info=True)
    if len(content) > 0:
        update_reply_text(
            client=client,
            channel=channel,
            wip_reply=wip_reply,
            assistant_content=content,
            with_loading_character=False,
        )


def post_loading_placeholder(
    *,
    client: WebClient,
    channel: str,
    thread_ts: str | None,
) -> SlackResponse:
    """
    Posts a lightweight loading placeholder message to a Slack thread.

    Used between tool-calling rounds and when continuing a too-long reply, so the
    next chunk of the response has a message to stream into.

    Args:
        client (WebClient): The Slack WebClient instance.
        channel (str): The Slack channel ID.
        thread_ts (Optional[str]): The timestamp of the thread to reply to.

    Returns:
        SlackResponse: The Slack API response for the posted message.
    """
    return client.chat_postMessage(
        channel=channel,
        thread_ts=thread_ts,
        text=SLACK_LOADING_CHARACTER,
    )


def spawn_update_reply_text(
    *,
    client: WebClient,
    channel: str,
    wip_reply: dict | SlackResponse,
    assistant_content: str,
    threads: list[threading.Thread],
) -> None:
    """
    Spawns a thread to update the Slack message with the assistant's reply.

    Args:
        client (WebClient): The Slack WebClient instance.
        channel (str): The Slack channel ID.
        wip_reply (Union[dict, SlackResponse]): The message object for the in-progress reply.
        assistant_content (str): The content of the assistant's reply.
        threads (list[threading.Thread]): The list of threads to manage.

    Returns:
        None
    """
    thread = threading.Thread(
        target=update_reply_text,
        kwargs={
            "client": client,
            "channel": channel,
            "wip_reply": wip_reply,
            "assistant_content": assistant_content,
        },
    )
    thread.daemon = True
    thread.start()
    threads.append(thread)


def update_reply_text(
    *,
    client: WebClient,
    channel: str,
    wip_reply: dict | SlackResponse,
    assistant_content: str,
    with_loading_character: bool = True,
) -> None:
    """
    Updates the Slack message with the assistant's reply.

    Args:
        client (WebClient): The Slack WebClient instance.
        channel (str): The Slack channel ID.
        wip_reply (Union[dict, SlackResponse]): The message object for the in-progress reply.
        assistant_content (str): The content of the assistant's reply.
        with_loading_character (bool): Whether to append a loading character.

    Returns:
        None
    """
    wip_message = wip_reply["message"]
    if not wip_message:
        return
    text = build_slack_reply_text(
        assistant_content, formatting_enabled=SLACK_FORMATTING_ENABLED
    )
    if with_loading_character:
        text += SLACK_LOADING_CHARACTER
    # Slack rejects chat.update with empty text (no_text). Reasoning models can
    # emit whitespace-only content on a tool-call turn, which formats to "" here.
    if not text.strip():
        return
    client.chat_update(channel=channel, ts=wip_message["ts"], text=text)
