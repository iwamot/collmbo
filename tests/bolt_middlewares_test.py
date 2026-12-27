"""Which deliveries reach the listeners: not one Slack sends again, and not
the notices of edited or deleted messages."""

import asyncio
from collections.abc import Sequence

import pytest
from slack_bolt.request.async_request import AsyncBoltRequest

from app.bolt_middlewares import before_authorize


def message(**extra: object) -> dict:
    event = {"type": "message", "channel": "C1", "ts": "1.1", "text": "hi", **extra}
    return {"type": "event_callback", "event": event}


@pytest.mark.parametrize(
    ("body", "headers", "answered"),
    [
        (message(), {}, True),
        # Socket Mode numbers the first delivery 0.
        (message(), {"x-slack-retry-num": ["0"]}, True),
        (message(), {"x-slack-retry-num": ["1"]}, False),
        (message(subtype="message_changed"), {}, False),
        (message(subtype="message_deleted"), {}, False),
        (message(subtype="file_share"), {}, True),
    ],
)
def test_only_a_new_post_delivered_first_goes_on(
    body: dict, headers: dict[str, Sequence[str]], answered: bool
):
    went_on: list[bool] = []

    async def next_() -> None:
        went_on.append(True)

    request = AsyncBoltRequest(body=body, mode="socket_mode", headers=headers)
    response = asyncio.run(before_authorize(request, body, body["event"], next_))

    assert bool(went_on) == answered
    # Slack is answered all the same, or it would send the event again.
    assert (response is None) == answered
    assert response is None or response.status == 200
