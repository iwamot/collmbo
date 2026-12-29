"""
This module contains logic for handling Slack events and interactions.
"""

from collections.abc import Collection

from cobito import is_post_in_dm, is_post_mentioned
from slack_bolt.context.base_context import BaseContext
from slack_bolt.request.payload_utils import is_event


def should_skip_event(body: dict, payload: dict) -> bool:
    """
    Determine if the event should be skipped based on its type and subtype.

    Args:
        body (dict): The request body.
        payload (dict): The request payload.

    Returns:
        bool: True if the event should be skipped, False otherwise.
    """
    return (
        is_event(body)
        and payload.get("type") == "message"
        and payload.get("subtype") in ["message_changed", "message_deleted"]
    )


def is_asked_directly(payload: dict, *, bot_user_id: str | None) -> bool:
    """
    Tell whether a post turns to the bot itself.

    The bot answers every post in a thread it is part of, and people talk to
    each other there too. A mention or a DM leaves no doubt that whoever posted
    waits for the bot.

    Args:
        payload (dict): The Slack post payload.
        bot_user_id (str | None): The bot's own user ID.

    Returns:
        bool: True if the post mentions the bot or is in a DM with it.
    """
    return is_post_mentioned(bot_user_id, payload) or is_post_in_dm(payload)


def extract_user_id_from_context(context: BaseContext) -> str | None:
    """
    Extract the user ID from a Bolt context object.

    Args:
        context (BaseContext): The Bolt context object.

    Returns:
        Optional[str]: The user ID if available, None otherwise.
    """
    return context.actor_user_id or context.user_id


def extract_bot_scopes_from_context(context: BaseContext) -> Collection[str] | None:
    """
    Extract the bot token's scopes from a Bolt context object.

    Args:
        context (BaseContext): The Bolt context object.

    Returns:
        Collection[str] | None: The scopes, or None when they are not known.
    """
    if context.authorize_result is None:
        return None
    return context.authorize_result.bot_scopes
