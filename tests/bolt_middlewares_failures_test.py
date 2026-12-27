"""What the middleware ahead of every event does when what follows it fails.

What follows it is the rest of Bolt: finding out who the event is for, and
handing it to its listeners.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

import pytest
from footfault import Failure, Patch, Result, check, run
from slack_bolt.request.async_request import AsyncBoltRequest

from app.bolt_middlewares import before_authorize
from tests.reply_failures_test import ANY_SLACK_CALL


class Bolt:
    """What follows the middleware."""

    def __init__(self) -> None:
        self.went_on = 0

    async def go_on(self) -> None:
        self.went_on += 1


def event(subtype: str | None = None) -> dict[str, object]:
    payload = {"type": "message", "text": "hi"}
    return payload if subtype is None else {**payload, "subtype": subtype}


def delivery(payload: dict[str, object], retry: int | None) -> list[object]:
    """What the middleware is called with, but for what follows it."""
    body = {"type": "event_callback", "event": payload}
    headers: dict[str, Sequence[str]] = (
        {"x-slack-retry-num": [str(retry)]} if retry is not None else {}
    )
    request = AsyncBoltRequest(body=body, mode="socket_mode", headers=headers)
    return [request, body, payload]


@pytest.mark.parametrize(
    ("payload", "retry"),
    [
        (event(), None),
        # Socket Mode numbers the first delivery 0.
        (event(), 0),
        (event("file_share"), None),
    ],
)
def test_an_event_goes_on_and_what_fails_there_comes_out(
    payload: dict[str, object], retry: int | None
):
    bolt = Bolt()
    runs = run(
        before_authorize,
        args=lambda: [*delivery(payload, retry), bolt.go_on],
        patches=[
            Patch(bolt.go_on, failures=[*ANY_SLACK_CALL, Failure(RuntimeError("bug"))])
        ],
        reset=[bolt],
    )
    assert next(runs).return_value is None
    assert bolt.went_on == 1

    def the_failure_comes_out(result: Result):
        assert result.raised is result.failures()[0].effect

    check(runs, the_failure_comes_out)


@pytest.mark.parametrize(
    ("payload", "retry"),
    [
        (event(), 1),
        (event("message_changed"), None),
        (event("message_deleted"), None),
    ],
)
def test_a_redelivery_an_edit_and_a_deletion_are_acknowledged_and_go_no_further(
    payload: dict[str, object], retry: int | None
):
    bolt = Bolt()
    request, body, _ = delivery(payload, retry)
    assert isinstance(request, AsyncBoltRequest) and isinstance(body, dict)
    answer = asyncio.run(before_authorize(request, body, payload, bolt.go_on))
    assert answer is not None
    assert answer.status == 200
    assert bolt.went_on == 0
