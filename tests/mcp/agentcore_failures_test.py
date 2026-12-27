"""What each step of signing a person in through AgentCore Identity leaves when
a call fails.

An identity token is given only for a workload that allows the address the
person comes back to.

Collmbo asks AgentCore Identity again and again whether the person has signed
in. The waiting ends when they have, past its time, or as soon as they press
Cancel. Each run fails one of the askings, at every position and in every way
it can fail.

A failed asking ends the waiting with that failure, which is told apart from
the person having taken too long or having cancelled, and nothing is asked
after it. A token is given only when the service gave it.

A whole sign-in hands over the token only when the service gave one, tells
of a person who took too long, ends quietly when they cancelled, and fails
otherwise. Nobody is waited for once it ended.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest
from botocore.exceptions import NoCredentialsError
from footfault import Failure, Patch, Result, check, run

from app.mcp import agentcore_service
from app.mcp.agentcore_service import (
    CancellableTokenPoller,
    OAuthPollingCancelled,
    OAuthPollingTimedOut,
)
from tests.oauth_enable_failures_test import (
    ANY_AWS_CALL,
    CALLBACK,
    TIMED_OUT,
    WORKLOAD,
    Identity,
    workloads,
)

ASKINGS = 3
# Long enough for the askings, which do not wait between them.
TIME = 1
FAR_OFF = 60


class Service:
    """Has no token until the last asking."""

    def __init__(self, at_last: Callable[[], str | None]) -> None:
        self.asked = 0
        self.at_last = at_last

    def ask(self) -> str | None:
        self.asked += 1
        return self.at_last() if self.asked == ASKINGS else None


def test_a_failed_asking_ends_the_waiting_with_that_failure(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(agentcore_service, "OAUTH_POLLING_INTERVAL_SECONDS", 0)
    service = Service(lambda: "token")
    runs = run(
        CancellableTokenPoller.poll_for_token,
        args=lambda: [CancellableTokenPoller(service.ask)],
        patches=[Patch(service.ask, failures=ANY_AWS_CALL)],
        reset=[service],
    )
    happy = next(runs)
    assert happy.return_value == "token"
    assert len(happy.calls()) == ASKINGS

    def the_waiting_ends_with_the_failure(result: Result):
        assert result.raised is result.failures()[0].effect

    def nothing_is_asked_after_it(result: Result):
        assert result.calls()[-1] in result.failed_calls()
        assert len(result.failed_calls()) == 1

    checked = check(runs, the_waiting_ends_with_the_failure, nothing_is_asked_after_it)
    assert checked == ASKINGS * len(ANY_AWS_CALL)


@pytest.mark.parametrize("ended", [OAuthPollingTimedOut, OAuthPollingCancelled])
def test_the_waiting_ends_at_its_time_or_as_soon_as_it_is_cancelled(
    ended: type[Exception], monkeypatch: pytest.MonkeyPatch
):
    cancels = ended is OAuthPollingCancelled
    monkeypatch.setattr(agentcore_service, "OAUTH_POLLING_INTERVAL_SECONDS", 0)
    limit = FAR_OFF if cancels else TIME
    monkeypatch.setattr(agentcore_service, "OAUTH_POLLING_TIMEOUT_SECONDS", limit)

    async def wait() -> None:
        loop = asyncio.get_running_loop()

        def end_comes() -> None:
            # Long before the next asking would.
            monkeypatch.setattr(
                agentcore_service, "OAUTH_POLLING_INTERVAL_SECONDS", FAR_OFF
            )
            if cancels:
                loop.call_soon_threadsafe(poller.cancel)

        service = Service(end_comes)
        poller = CancellableTokenPoller(service.ask)
        with pytest.raises(ended):
            async with asyncio.timeout(FAR_OFF / 2):
                await poller.poll_for_token()
        assert service.asked == ASKINGS
        assert poller.cancelled == cancels

    asyncio.run(wait())


@pytest.mark.parametrize(
    "there",
    [None, ["https://old.example/callback"]],
    ids=["a new workload", "a workload already there"],
)
def test_an_identity_token_is_given_only_once_the_way_back_is_allowed(
    there: list[str] | None, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(agentcore_service, "IdentityClient", Identity)
    identity = agentcore_service.IdentityClient("us-east-1")

    def as_it_was() -> None:
        workloads.clear()
        if there is not None:
            workloads[WORKLOAD] = list(there)

    runs = run(
        agentcore_service.create_workload_identity_token,
        args=[identity, WORKLOAD, "U1_suffix", [CALLBACK]],
        patches=[
            Patch(identity.create_workload_identity, failures=ANY_AWS_CALL),
            Patch(identity.update_workload_identity, failures=ANY_AWS_CALL),
            Patch(identity.get_workload_access_token, failures=ANY_AWS_CALL),
        ],
        reset=[as_it_was],
    )
    assert next(runs).return_value == "identity-token"
    assert workloads == {WORKLOAD: [CALLBACK]}

    def a_failed_call_fails_it(result: Result):
        assert result.raised is result.failures()[0].effect

    def the_token_is_asked_for_only_once_the_way_back_is_allowed(result: Result):
        if result.calls(to=identity.get_workload_access_token):
            assert workloads == {WORKLOAD: [CALLBACK]}

    check(
        runs,
        a_failed_call_fails_it,
        the_token_is_asked_for_only_once_the_way_back_is_allowed,
    )


def start_again(*_: object, **__: object) -> None:
    """The person cancels, and starts anew before the first waiting ends."""
    assert agentcore_service.cancel_oauth_polling("U1", "mail")
    agentcore_service.active_oauth_pollers["U1:mail"] = CancellableTokenPoller(
        lambda: None
    )
    raise OAuthPollingCancelled


STARTED_AGAIN = Failure(start_again, label="cancelled and started again")


class Told:
    """What the person was shown, and what came of it."""

    def __init__(self) -> None:
        self.links: list[tuple[str, str]] = []
        self.tokens: list[str] = []
        self.timeouts = 0

    async def link(self, url: str, code: str) -> None:
        self.links.append((url, code))

    async def token(self, token: str) -> None:
        self.tokens.append(token)

    async def timeout(self) -> None:
        self.timeouts += 1


def test_a_sign_in_ends_with_the_token_or_says_how_it_ended(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(agentcore_service, "active_oauth_pollers", {})
    told = Told()

    runs = run(
        agentcore_service.initiate_oauth_flow_with_callback,
        kwargs={
            "region": "us-east-1",
            "workload_name": WORKLOAD,
            "user_id": "U1",
            "server_name": "mail",
            "provider_name": "mail-provider",
            "scopes": [],
            "callback_url": CALLBACK,
            "on_auth_url_callback": told.link,
            "on_token_callback": told.token,
            "on_timeout_callback": told.timeout,
        },
        patches=[
            Patch(
                agentcore_service.IdentityClient,
                fake=Identity,
                failures=[Failure(NoCredentialsError)],
            ),
            Patch(
                agentcore_service.create_workload_identity_token,
                fake=lambda **_: "identity-token",
                failures=ANY_AWS_CALL,
            ),
            Patch(
                Identity.get_token, failures=[*ANY_AWS_CALL, TIMED_OUT, STARTED_AGAIN]
            ),
        ],
        reset=[told, agentcore_service.active_oauth_pollers.clear],
    )
    next(runs)
    assert told.tokens == ["token"]
    assert told.timeouts == 0
    [(_, code)] = told.links
    assert len(code) == 8
    assert agentcore_service.active_oauth_pollers == {}

    def only_a_sign_in_that_ended_raises_nothing(result: Result):
        ended = result.failures()[0] in (TIMED_OUT, STARTED_AGAIN)
        assert (result.raised is None) == ended

    def no_token_is_handed_over(result: Result):
        assert told.tokens == []

    def only_a_person_who_took_too_long_is_told_of(result: Result):
        assert told.timeouts == (TIMED_OUT in result.failures())

    def nobody_is_waited_for_but_whoever_started_again(result: Result):
        waited = [p.cancelled for p in agentcore_service.active_oauth_pollers.values()]
        assert waited == ([False] if STARTED_AGAIN in result.failures() else [])

    check(
        runs,
        only_a_sign_in_that_ended_raises_nothing,
        no_token_is_handed_over,
        only_a_person_who_took_too_long_is_told_of,
        nobody_is_waited_for_but_whoever_started_again,
    )
