"""What enabling a server each person signs in to leaves when a call fails.

`enable_user_oauth_session` runs as it does for a press of the Home tab's
Enable button. AgentCore Identity keeps the workload Collmbo signs people
in as, which is created the first time and found there after; it answers at
once, showing the sign-in link and then giving the token; the server's
tools are listed and the Home tab is updated as each step ends. Each run
fails one of these calls, at every position and in every way its library
fails.

Once the server's tools are listed, the person is signed in: a later
failure, such as updating the Home tab, does not end the session. When
listing the tools fails, there is no session. An enabling that fails
leaves nothing waiting for the person to sign in: no "please wait", no
sign-in link and no code, so the Home tab offers Enable again. Nor does
one that waited for the person past its time. Only waiting that ends so, or
a sign-in that is cancelled, ends an enabling quietly: a call that fails
fails it, however the call fails, a time-out among them. The person can
cancel from the moment "please wait" shows, before there is a link, and
start again right after. One that was cancelled leaves no session and shows
nothing more, whether or not a call fails after; what shows is of the one
they started again. By the
time the sign-in link is shown, the workload allows the address the person
comes back to, whether it was just created or already there.

Disabling a server and cancelling a sign-in end what they end even when the
Home tab cannot be updated, and fail then.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable

import pytest
from botocore.exceptions import (
    ClientError,
    EndpointConnectionError,
    NoCredentialsError,
    ReadTimeoutError,
)
from footfault import Failure, Patch, Result, check, run
from slack_sdk.web.async_client import AsyncWebClient

from app.mcp import agentcore_service, config_service, oauth_tools_service
from app.mcp import oauth_control_service as control
from app.mcp.client_service import MCPAuthorizationError, MCPConnectionError
from app.mcp.config_logic import normalize_mcp_config
from tests.reply_failures_test import ANY_SLACK_CALL

PERSON = "U0AAA0001"
SERVER = "notes"
TOOLS = [{"type": "function", "function": {"name": "read_note"}}]
WORKLOAD = "desk"
CALLBACK = "https://collmbo.example/oauth/callback"
# The addresses each workload allows people to come back to.
workloads: dict[str, list[str]] = {}
# Waiting for the person to sign in ends past its time, or is cancelled.
TIMED_OUT = Failure(agentcore_service.OAuthPollingTimedOut)
CANCELLED = Failure(agentcore_service.OAuthPollingCancelled)
# What the Home tab shows of a sign-in the person started again.
AGAIN = "https://auth.example/again"


def cancel_and_start_again() -> None:
    agentcore_service.cancel_sign_in(PERSON, SERVER)
    agentcore_service.start_sign_in(PERSON, SERVER)
    control.set_user_oauth_url(PERSON, SERVER, AGAIN)


def answered_after_a_cancel(*_: object, **__: object) -> dict[str, str]:
    cancel_and_start_again()
    return {"workloadAccessToken": "identity-token"}


def failed_after_a_cancel(*_: object, **__: object) -> None:
    cancel_and_start_again()
    raise throttled()


# The person cancels while "please wait" shows, before there is a link.
CANCELLED_EARLY = [
    Failure(answered_after_a_cancel, label="cancelled, then answered"),
    Failure(failed_after_a_cancel, label="cancelled, then failed"),
]
ENDPOINT = "https://bedrock-agentcore.us-east-1.amazonaws.com"


def throttled() -> ClientError:
    error = {"Code": "ThrottlingException", "Message": "Rate exceeded"}
    return ClientError({"Error": error}, "AgentCoreIdentity")


# How a call to AgentCore Identity fails: the service refuses it, it cannot
# be reached, or its answer does not come in time.
ANY_AWS_CALL = [
    Failure(throttled()),
    Failure(EndpointConnectionError(endpoint_url=ENDPOINT)),
    Failure(ReadTimeoutError(endpoint_url=ENDPOINT)),
]
# How listing the server's tools fails: it cannot be reached, or it refuses
# the token.
ANY_LISTING = [
    Failure(MCPConnectionError("Could not list the tools")),
    Failure(MCPAuthorizationError("refused the credential")),
]


class Identity:
    """AgentCore Identity, which asks the person to sign in and then gives
    the token."""

    def __init__(self, region: str) -> None:
        self.dp_client = None

    def create_workload_identity(
        self, name: str, allowed_resource_oauth_2_return_urls: list[str]
    ) -> dict[str, str]:
        if name in workloads:
            # As the service answers: a validation error, told apart from
            # the others by its message alone.
            error = {
                "Code": "ValidationException",
                "Message": f"WorkloadIdentity with name '{name}' already exists.",
            }
            raise ClientError({"Error": error}, "CreateWorkloadIdentity")
        workloads[name] = list(allowed_resource_oauth_2_return_urls)
        return {"name": name}

    def update_workload_identity(
        self, name: str, allowed_resource_oauth_2_return_urls: list[str]
    ) -> dict[str, str]:
        workloads[name] = list(allowed_resource_oauth_2_return_urls)
        return {"name": name}

    def get_workload_access_token(
        self, workload_name: str, user_id: str
    ) -> dict[str, str]:
        if workload_name not in workloads:
            error = {"Code": "ResourceNotFoundException", "Message": "not found"}
            raise ClientError({"Error": error}, "GetWorkloadAccessTokenForUserId")
        return {"workloadAccessToken": "identity-token"}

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
        "workload_name": WORKLOAD,
        "oauth_callback_url": CALLBACK,
        "servers": [
            {
                "name": SERVER,
                "url": "http://127.0.0.1:8000/mcp",
                "auth_type": "user_federation",
                "agentcore_provider": "notes-provider",
            }
        ],
    }
    monkeypatch.setattr(config_service, "mcp_config", normalize_mcp_config(config))
    monkeypatch.setattr(oauth_tools_service, "user_oauth_sessions", {})
    monkeypatch.setattr(control, "user_oauth_urls", {})
    monkeypatch.setattr(control, "user_oauth_verification_codes", {})
    monkeypatch.setattr(agentcore_service, "active_sign_ins", {})


def session_left() -> dict:
    return oauth_tools_service.get_user_oauth_session_for_server(PERSON, SERVER)


def waiting_ended(result: Result) -> bool:
    """Whether the enabling only ended, with nothing else failing."""
    ends = (TIMED_OUT, CANCELLED, *CANCELLED_EARLY)
    return all(failure in ends for failure in result.failures())


def nothing_waits_for_the_person() -> None:
    assert SERVER not in control.get_user_oauth_urls(PERSON)
    assert SERVER not in control.get_user_oauth_verification_codes(PERSON)


def an_enabling_whose_waiting_ended_raises_nothing(result: Result):
    if waiting_ended(result):
        assert result.raised is None


def an_enabling_whose_waiting_ended_leaves_no_session(result: Result):
    if waiting_ended(result):
        assert session_left() == {}


def an_enabling_that_waited_past_its_time_leaves_nothing_waiting(result: Result):
    if TIMED_OUT in result.failures():
        nothing_waits_for_the_person()


def an_enabling_cancelled_early_leaves_what_was_started_again(result: Result):
    if any(failure in CANCELLED_EARLY for failure in result.failures()):
        assert shown() == (AGAIN, None)
        [under_way] = agentcore_service.active_sign_ins.values()
        assert not under_way.cancelled
    else:
        assert agentcore_service.active_sign_ins == {}


def a_call_that_fails_fails_the_enabling(result: Result):
    if not waiting_ended(result):
        assert result.raised is not None


def an_enabling_that_fails_leaves_nothing_waiting(result: Result):
    if not waiting_ended(result) and result.raised is not None:
        nothing_waits_for_the_person()


def once_the_tools_are_listed_the_person_is_signed_in(result: Result):
    if (
        not waiting_ended(result)
        and result.calls(to=control.fetch_mcp_oauth_tools)
        and not result.failed_calls(to=control.fetch_mcp_oauth_tools)
    ):
        assert session_left().get("tools") == TOOLS


def when_listing_the_tools_fails_there_is_no_session(result: Result):
    if not waiting_ended(result) and result.failed_calls(
        to=control.fetch_mcp_oauth_tools
    ):
        assert session_left().get("tools") is None


def the_workload_allows_the_way_back_once_the_sign_in_link_is_shown(result: Result):
    if result.calls(to=Identity.get_token):
        assert CALLBACK in workloads.get(WORKLOAD, [])


@pytest.mark.parametrize(
    "there",
    [None, ["https://old.example/callback"]],
    ids=["a new workload", "a workload already there"],
)
def test_a_listed_server_stays_enabled_whatever_fails_after(there: list[str] | None):
    home = HomeTab()
    # Only the Home tab is updated through it, and that is answered here.
    slack = AsyncWebClient()

    def nobody_signed_in() -> None:
        oauth_tools_service.user_oauth_sessions.clear()
        control.user_oauth_urls.clear()
        control.user_oauth_verification_codes.clear()
        agentcore_service.active_sign_ins.clear()
        workloads.clear()
        if there is not None:
            workloads[WORKLOAD] = list(there)

    patches = [
        Patch(
            agentcore_service.IdentityClient,
            fake=Identity,
            failures=[Failure(NoCredentialsError)],
        ),
        Patch(
            Identity.create_workload_identity,
            failures=ANY_AWS_CALL,
        ),
        Patch(Identity.update_workload_identity, failures=ANY_AWS_CALL),
        Patch(
            Identity.get_workload_access_token,
            failures=[*ANY_AWS_CALL, *CANCELLED_EARLY],
        ),
        Patch(Identity.get_token, failures=[*ANY_AWS_CALL, TIMED_OUT, CANCELLED]),
        Patch(control.fetch_mcp_oauth_tools, fake=list_tools, failures=ANY_LISTING),
        Patch(HomeTab.update, failures=ANY_SLACK_CALL),
    ]
    runs = run(
        control.enable_user_oauth_session,
        args=lambda: [slack, PERSON, 0, home.update],
        patches=patches,
        reset=[nobody_signed_in],
    )
    next(runs)
    session = oauth_tools_service.get_user_oauth_session_for_server(PERSON, SERVER)
    assert session["tools"] == TOOLS
    check(
        runs,
        an_enabling_whose_waiting_ended_raises_nothing,
        an_enabling_whose_waiting_ended_leaves_no_session,
        an_enabling_that_waited_past_its_time_leaves_nothing_waiting,
        an_enabling_cancelled_early_leaves_what_was_started_again,
        a_call_that_fails_fails_the_enabling,
        an_enabling_that_fails_leaves_nothing_waiting,
        once_the_tools_are_listed_the_person_is_signed_in,
        when_listing_the_tools_fails_there_is_no_session,
        the_workload_allows_the_way_back_once_the_sign_in_link_is_shown,
    )


@pytest.mark.parametrize(
    "end",
    [control.disable_user_oauth_session, control.cancel_user_oauth_polling],
    ids=["disable", "cancel"],
)
def test_what_the_person_ends_is_ended_even_if_the_home_tab_is_not_updated(
    end: Callable[..., Awaitable[None]],
):
    home = HomeTab()
    slack = AsyncWebClient()
    disables = end is control.disable_user_oauth_session

    def under_way() -> None:
        control.set_user_oauth_url(PERSON, SERVER, "https://auth.example/authorize")
        control.set_user_oauth_oauth_verification_code(PERSON, SERVER, "12345678")
        if disables:
            oauth_tools_service.set_user_oauth_session(PERSON, SERVER, "token", 1)
        else:
            agentcore_service.start_sign_in(PERSON, SERVER)

    runs = run(
        end,
        args=lambda: [slack, PERSON, 0, home.update],
        patches=[Patch(HomeTab.update, failures=ANY_SLACK_CALL)],
        reset=[under_way],
    )
    next(runs)

    def a_tab_that_is_not_updated_fails_the_press(result: Result):
        assert result.raised is result.failures()[0].effect

    def nothing_is_left_of_it(result: Result):
        nothing_waits_for_the_person()
        assert session_left() == {}
        assert agentcore_service.active_sign_ins == {}

    check(runs, a_tab_that_is_not_updated_fails_the_press, nothing_is_left_of_it)


LINK = ("https://auth.example/authorize", "12345678")


async def update_home(client: object, user_id: str) -> None:
    # Looked up as it is called, so that a call can be failed.
    await HomeTab().update(client, user_id)


def under_way() -> None:
    """The person has been shown the sign-in link."""
    oauth_tools_service.user_oauth_sessions.clear()
    control.set_user_oauth_url(PERSON, SERVER, LINK[0])
    control.set_user_oauth_oauth_verification_code(PERSON, SERVER, LINK[1])


def shown() -> tuple[str | None, str | None]:
    """The link and the code the Home tab shows."""
    return (
        control.get_user_oauth_urls(PERSON).get(SERVER),
        control.get_user_oauth_verification_codes(PERSON).get(SERVER),
    )


def the_failure_comes_out(result: Result):
    assert result.raised is result.failures()[0].effect


def test_the_link_is_kept_to_be_shown_even_if_the_home_tab_is_not_updated():
    sign_in = agentcore_service.start_sign_in(PERSON, SERVER)

    def please_wait() -> None:
        control.set_user_oauth_url_as_processing(PERSON, SERVER)
        control.clear_user_oauth_oauth_verification_code(PERSON, SERVER)

    runs = run(
        control.create_auth_url_callback(
            sign_in, AsyncWebClient(), PERSON, SERVER, update_home
        ),
        args=[*LINK],
        patches=[Patch(HomeTab.update, failures=ANY_SLACK_CALL)],
        reset=[please_wait],
    )
    next(runs)

    def the_link_and_its_code_are_kept(result: Result):
        assert shown() == LINK

    check(runs, the_failure_comes_out, the_link_and_its_code_are_kept)


def test_a_token_signs_the_person_in_only_once_the_tools_are_listed():
    runs = run(
        control.create_token_callback(
            AsyncWebClient(), PERSON, SERVER, "http://desk.example/mcp", update_home
        ),
        args=["token"],
        patches=[
            Patch(HomeTab.update, failures=ANY_SLACK_CALL),
            Patch(control.fetch_mcp_oauth_tools, fake=list_tools, failures=ANY_LISTING),
        ],
        reset=[under_way],
    )
    next(runs)
    assert session_left().items() >= {"token": "token", "tools": TOOLS}.items()

    def nothing_waits(result: Result):
        nothing_waits_for_the_person()

    def tools_that_cannot_be_listed_leave_no_session(result: Result):
        if result.failed_calls(to=control.fetch_mcp_oauth_tools):
            assert session_left() == {}

    def once_they_are_listed_the_session_stays(result: Result):
        listings = result.calls(to=control.fetch_mcp_oauth_tools)
        if listings and not result.failed_calls(to=control.fetch_mcp_oauth_tools):
            assert session_left()["tools"] == TOOLS

    check(
        runs,
        the_failure_comes_out,
        nothing_waits,
        tools_that_cannot_be_listed_leave_no_session,
        once_they_are_listed_the_session_stays,
    )


def test_a_person_who_took_too_long_is_offered_to_start_again():
    runs = run(
        control.create_timeout_callback(AsyncWebClient(), PERSON, SERVER, update_home),
        patches=[Patch(HomeTab.update, failures=ANY_SLACK_CALL)],
        reset=[under_way],
    )
    next(runs)

    def nothing_waits(result: Result):
        nothing_waits_for_the_person()

    check(runs, the_failure_comes_out, nothing_waits)
