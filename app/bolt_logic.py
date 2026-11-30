"""
This module contains logic for handling Slack events and interactions.
"""

from slack_bolt.context.base_context import BaseContext
from slack_bolt.request.payload_utils import is_event
from slack_sdk.http_retry.builtin_async_handlers import AsyncRateLimitErrorRetryHandler


def append_rate_limit_retry_handler(retry_handlers: list, max_retry_count: int) -> None:
    """
    Append an AsyncRateLimitErrorRetryHandler to the list of retry handlers.

    Args:
        retry_handlers (list): The list of existing retry handlers.
        max_retry_count (int): The maximum number of retries for rate limit errors.

    Returns:
        None
    """
    retry_handlers.append(
        AsyncRateLimitErrorRetryHandler(max_retry_count=max_retry_count)
    )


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
