"""
This module contains middleware functions for the Slack Bolt app.
"""

import logging
from collections.abc import Awaitable, Callable

from slack_bolt import BoltResponse

from app.bolt_logic import should_skip_event

logger = logging.getLogger(__name__)


async def before_authorize(
    body: dict,
    payload: dict,
    next_: Callable[[], Awaitable[None]],
) -> BoltResponse | None:
    """
    Skip message changed/deleted events to reduce unnecessary workload.

    Especially, "message_changed" events can be triggered many times when the app rapidly updates
    its reply.

    Args:
        body (dict): The request body.
        payload (dict): The request payload.
        next_ (Callable[[], Awaitable[None]]): The next middleware function to call.

    Returns:
        Optional[BoltResponse]: A BoltResponse object if the event is skipped, None otherwise.
    """
    if should_skip_event(body, payload):
        logger.debug(
            "Skipped the following middleware and listeners "
            f"for this message event (subtype: {payload.get('subtype')})"
        )
        return BoltResponse(status=200, body="")
    await next_()
    return None
