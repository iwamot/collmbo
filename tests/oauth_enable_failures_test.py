"""What enabling a server each person signs in to leaves when a call fails.

`enable_user_oauth_session` runs as it does for a press of the Home tab's
Enable button. AgentCore Identity answers at once, showing the sign-in
link and then giving the token; the server's tools are listed and the Home
tab is updated as each step ends. Each run fails one of these calls, at
every position.

Once the server's tools are listed, the person is signed in: a later
failure, such as updating the Home tab, does not end the session. When
listing the tools fails, there is no session. An enabling that fails
leaves nothing waiting for the person to sign in: no "please wait", no
sign-in link and no code, so the Home tab offers Enable again. Nor does
one that waited for the person past its time. One that was cancelled
leaves no session; clearing what it showed is the cancel's part.
"""

from __future__ import annotations

import time

import pytest
from footfault import Boundary, Case, cases, check, only_when, raises
from slack_sdk.web.async_client import AsyncWebClient

from app.mcp import agentcore_service, config_service, oauth_tools_service
from app.mcp import oauth_control_service as control
from app.mcp.config_logic import normalize_mcp_config

PERSON = "U0AAA0001"
SERVER = "notes"
TOOLS = [{"type": "function", "function": {"name": "read_note"}}]
# Waiting for the person to sign in ends past its time, or is cancelled.
TIMED_OUT = raises(TimeoutError)
CANCELLED = raises(agentcore_service.OAuthPollingCancelled)


class Identity:
    """AgentCore Identity, which asks the person to sign in and then gives
    the token."""

    def __init__(self, region: str) -> None:
        self.dp_client = None

    async def get_token(self, *, on_auth_url, **_: object) -> str:
        await on_auth_url("https://auth.example/authorize")
        return "token"


class HomeTab:
    async def update(self, client: object, user_id: str) -> None:
        pass


async def list_tools(*, user_id: str, server_name: str, **_: object) -> None:
    oauth_tools_service.set_user_oauth_mcp_tools(
        user_id, server_name, TOOLS, time.monotonic() + 60
    )


@pytest.fixture(autouse=True)
def configured(monkeypatch: pytest.MonkeyPatch) -> None:
    config = {
        "servers": [
            {
                "name": SERVER,
                "url": "http://127.0.0.1:8000/mcp",
                "auth_type": "user_federation",
                "agentcore_provider": "notes-provider",
            }
        ]
    }
    monkeypatch.setattr(config_service, "mcp_config", normalize_mcp_config(config))
    monkeypatch.setattr(oauth_tools_service, "user_oauth_sessions", {})
    monkeypatch.setattr(control, "user_oauth_urls", {})
    monkeypatch.setattr(control, "user_oauth_verification_codes", {})
    monkeypatch.setattr(agentcore_service, "active_oauth_pollers", {})


def session_left() -> dict:
    return oauth_tools_service.get_user_oauth_session_for_server(PERSON, SERVER)


def waiting_ended(case: Case) -> bool:
    return case.failure in (TIMED_OUT, CANCELLED)


def nothing_waits_for_the_person() -> None:
    assert SERVER not in control.get_user_oauth_urls(PERSON)
    assert SERVER not in control.get_user_oauth_verification_codes(PERSON)


def an_enabling_whose_waiting_ended_raises_nothing(case: Case):
    only_when(waiting_ended(case))
    assert case.result is None


def an_enabling_whose_waiting_ended_leaves_no_session(case: Case):
    only_when(waiting_ended(case))
    assert session_left() == {}


def an_enabling_that_waited_past_its_time_leaves_nothing_waiting(case: Case):
    only_when(case.failure is TIMED_OUT)
    nothing_waits_for_the_person()


def an_enabling_that_fails_leaves_nothing_waiting(case: Case):
    only_when(not waiting_ended(case))
    only_when(case.result is not None)
    nothing_waits_for_the_person()


def once_the_tools_are_listed_the_person_is_signed_in(case: Case):
    only_when(not waiting_ended(case))
    only_when(case.calls_to("fetch_mcp_oauth_tools"))
    only_when(not case.failed("fetch_mcp_oauth_tools"))
    assert session_left().get("tools") == TOOLS


def when_listing_the_tools_fails_there_is_no_session(case: Case):
    only_when(not waiting_ended(case))
    only_when(case.failed("fetch_mcp_oauth_tools"))
    assert session_left().get("tools") is None


def test_a_listed_server_stays_enabled_whatever_fails_after():
    home = HomeTab()
    # Only the Home tab is updated through it, and that is answered here.
    slack = AsyncWebClient()

    async def enable() -> RuntimeError | None:
        try:
            await control.enable_user_oauth_session(slack, PERSON, 0, home.update)
        except RuntimeError as error:
            return error
        return None

    def before() -> None:
        oauth_tools_service.user_oauth_sessions.clear()
        control.user_oauth_urls.clear()
        control.user_oauth_verification_codes.clear()

    failing = [raises(RuntimeError)]
    boundaries = [
        Boundary(
            agentcore_service, "IdentityClient", answer=Identity, failures=failing
        ),
        Boundary(
            agentcore_service,
            "create_workload_identity_token",
            answer=lambda **_: "identity-token",
            failures=failing,
        ),
        Boundary(
            Identity,
            "get_token",
            failures=[*failing, TIMED_OUT, CANCELLED],
        ),
        Boundary(control, "fetch_mcp_oauth_tools", answer=list_tools, failures=failing),
        Boundary(HomeTab, "update", failures=failing),
    ]
    runs = cases(enable, boundaries, before=before)
    happy = next(runs)
    assert happy.result is None
    session = oauth_tools_service.get_user_oauth_session_for_server(PERSON, SERVER)
    assert session["tools"] == TOOLS
    check(
        runs,
        an_enabling_whose_waiting_ended_raises_nothing,
        an_enabling_whose_waiting_ended_leaves_no_session,
        an_enabling_that_waited_past_its_time_leaves_nothing_waiting,
        an_enabling_that_fails_leaves_nothing_waiting,
        once_the_tools_are_listed_the_person_is_signed_in,
        when_listing_the_tools_fails_there_is_no_session,
    )
