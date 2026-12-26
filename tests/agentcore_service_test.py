import asyncio

import pytest

from app.mcp import agentcore_service
from app.mcp.agentcore_service import (
    CancellableTokenPoller,
    OAuthPollingCancelled,
    active_oauth_pollers,
    cancel_oauth_polling,
    create_poller_key,
    forget_oauth_poller,
    get_oauth_polling_status,
    shutdown_all_oauth_pollers,
)


def test_a_cancel_stops_the_polling_without_waiting_for_the_next_poll(
    monkeypatch: pytest.MonkeyPatch,
):
    # The next poll would be a minute away.
    monkeypatch.setattr(agentcore_service, "OAUTH_POLLING_INTERVAL_SECONDS", 60)
    asked = 0

    def ask() -> str | None:
        nonlocal asked
        asked += 1
        return None

    poller = CancellableTokenPoller(ask)

    async def cancel_while_polling() -> None:
        polling = asyncio.create_task(poller.poll_for_token())
        await asyncio.sleep(0)
        poller.cancel()
        async with asyncio.timeout(1):
            await polling

    with pytest.raises(OAuthPollingCancelled):
        asyncio.run(cancel_while_polling())
    assert asked == 0
    assert poller.cancelled


def test_the_polling_gives_the_token_once_it_is_ready(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(agentcore_service, "OAUTH_POLLING_INTERVAL_SECONDS", 0)
    answers = iter([None, None, "token"])

    poller = CancellableTokenPoller(lambda: next(answers))

    assert asyncio.run(poller.poll_for_token()) == "token"


def test_the_polling_times_out_when_no_token_arrives(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(agentcore_service, "OAUTH_POLLING_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(agentcore_service, "OAUTH_POLLING_TIMEOUT_SECONDS", 0.05)

    poller = CancellableTokenPoller(lambda: None)

    with pytest.raises(agentcore_service.OAuthPollingTimedOut):
        asyncio.run(poller.poll_for_token())


def test_a_cancelled_poller_finishing_leaves_the_one_that_replaced_it():
    key = create_poller_key("U0AAA0001", "drive")
    old = CancellableTokenPoller(lambda: None)
    new = CancellableTokenPoller(lambda: None)
    active_oauth_pollers[key] = old
    try:
        # The person cancels, then starts again before the old one finishes.
        assert cancel_oauth_polling("U0AAA0001", "drive")
        active_oauth_pollers[key] = new
        forget_oauth_poller(key, old)

        assert get_oauth_polling_status("U0AAA0001", "drive")
        assert cancel_oauth_polling("U0AAA0001", "drive")
        assert new.cancelled
        assert key not in active_oauth_pollers
    finally:
        active_oauth_pollers.pop(key, None)


def test_shutting_down_ends_every_polling_in_flight_and_lists_none(
    monkeypatch: pytest.MonkeyPatch,
):
    # The next poll would be a minute away.
    monkeypatch.setattr(agentcore_service, "OAUTH_POLLING_INTERVAL_SECONDS", 60)
    monkeypatch.setattr(agentcore_service, "active_oauth_pollers", {})
    pollers = [CancellableTokenPoller(lambda: None) for _ in range(2)]
    for person, poller in zip(("U1", "U2"), pollers, strict=True):
        key = create_poller_key(person, "mail")
        agentcore_service.active_oauth_pollers[key] = poller

    async def shut_down_while_polling() -> list[BaseException | str]:
        pollings = [asyncio.create_task(poller.poll_for_token()) for poller in pollers]
        await asyncio.sleep(0)
        shutdown_all_oauth_pollers()
        async with asyncio.timeout(1):
            return await asyncio.gather(*pollings, return_exceptions=True)

    ended = asyncio.run(shut_down_while_polling())

    assert [type(end) for end in ended] == [OAuthPollingCancelled] * 2
    assert agentcore_service.active_oauth_pollers == {}
