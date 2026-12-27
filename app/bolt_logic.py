"""
This module contains logic for handling Slack events and interactions.
"""

from collections.abc import Collection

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
