"""
This module contains middleware functions for the Slack Bolt app.
"""

import logging
from collections.abc import Awaitable, Callable

from slack_bolt import BoltResponse
from slack_bolt.request.async_request import AsyncBoltRequest

from app.bolt_logic import why_to_skip

logger = logging.getLogger(__name__)


async def before_authorize(
    request: AsyncBoltRequest,
    body: dict,
    payload: dict,
    next_: Callable[[], Awaitable[None]],
) -> BoltResponse | None:
    """
    Skip redelivered events and message changed/deleted events.

    Slack redelivers an event whose ack it never saw — over Socket Mode a
    connection swap can eat the ack after the first delivery already handed
    the work off, so answering the redelivery would just reply twice.
    Message changed/deleted events are skipped to reduce unnecessary
    workload; especially, "message_changed" events can be triggered many
    times when the app rapidly updates its streaming reply.

    Args:
        request (AsyncBoltRequest): The incoming request.
        body (dict): The request body.
        payload (dict): The request payload.
        next_ (Callable[[], Awaitable[None]]): The next middleware function to call.

    Returns:
        Optional[BoltResponse]: A BoltResponse object if the event is skipped, None otherwise.
    """
    reason = why_to_skip(request.headers, body, payload)
    if reason is not None:
        logger.debug(
            "Skipped the following middleware and listeners for this %s", reason
        )
        return BoltResponse(status=200, body="")
    await next_()
    return None
