"""What a press of a Home tab button leaves when one call fails.

The Home tab offers Enable for a server each person signs in to, Cancel
while it waits for the person to sign in, and Disable once they have. Each
handler runs as it does for a press, against a Slack that keeps the view
last published. Each run fails one of the calls, at every position and in
every way it can fail, and once more each call that failure brought about.

Whatever fails, a press of Disable ends the session, and a press of Cancel
leaves nothing waiting for the person. When all that failed is reading the
person's time zone, the tab shows the servers as they are now. When
anything else failed, the tab says so in their place; and the press fails
only when that could not be published either.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import pytest
from botocore.exceptions import NoCredentialsError
from footfault import Boundary, Case, cases, check, only_when, raises, restores

from app.bolt_listeners import (
    handle_cancel_mcp_oauth_action,
    handle_disable_mcp_oauth_action,
    handle_enable_mcp_oauth_action,
)
from app.mcp import agentcore_service, config_service, oauth_tools_service
from app.mcp import oauth_control_service as control
from app.mcp.config_logic import normalize_mcp_config
from tests.home_tab_failures_test import ENDS, ERROR, SLACK_FAILURES, HomeSlack
from tests.oauth_enable_failures_test import Identity, list_tools
from tests.reply_failures_test import ANY_SLACK_CALL, LOST, PERSON

SERVER = "mail"
LINK = "https://auth.example/authorize"
# AgentCore Identity cannot be used: there are no credentials for it.
NO_CREDENTIALS = raises(NoCredentialsError)


@pytest.fixture(autouse=True)
def configured(monkeypatch: pytest.MonkeyPatch) -> None:
    config = {
        "servers": [
            {
                "name": SERVER,
                "url": "https://mail.example/mcp",
                "auth_type": "user_federation",
                "agentcore_provider": "mail-provider",
            }
        ]
    }
    monkeypatch.setattr(config_service, "mcp_config", normalize_mcp_config(config))
    monkeypatch.setattr(oauth_tools_service, "user_oauth_sessions", {})
    monkeypatch.setattr(control, "user_oauth_urls", {})
    monkeypatch.setattr(control, "user_oauth_verification_codes", {})
    monkeypatch.setattr(agentcore_service, "active_oauth_pollers", {})


def forget() -> None:
    oauth_tools_service.user_oauth_sessions.clear()
    control.user_oauth_urls.clear()
    control.user_oauth_verification_codes.clear()
    agentcore_service.active_oauth_pollers.clear()


def signed_in() -> None:
    forget()
    oauth_tools_service.set_user_oauth_session(PERSON, SERVER, "token", ENDS)


def waiting() -> agentcore_service.CancellableTokenPoller:
    forget()
    control.set_user_oauth_url(PERSON, SERVER, LINK)
    control.set_user_oauth_oauth_verification_code(PERSON, SERVER, "12345678")
    poller = agentcore_service.CancellableTokenPoller(lambda: None)
    key = agentcore_service.create_poller_key(PERSON, SERVER)
    agentcore_service.active_oauth_pollers[key] = poller
    return poller


def session_left() -> dict:
    return oauth_tools_service.get_user_oauth_session_for_server(PERSON, SERVER)


def waits_for_the_person() -> bool:
    return SERVER in control.get_user_oauth_urls(
        PERSON
    ) or SERVER in control.get_user_oauth_verification_codes(PERSON)


def press(
    slack: HomeSlack,
    handler: Callable[..., Awaitable[None]],
    action: str,
) -> Callable[[], Exception | None]:
    """A press of the button, which gives what it raised."""

    async def pressed() -> Exception | None:
        body = {"user": {"id": PERSON}, "actions": [{"action_id": f"{action}_0"}]}
        try:
            await handler(body=body, client=slack)
        except SLACK_FAILURES as error:
            return error
        return None

    return lambda: asyncio.run(pressed())


def slack_boundaries(slack: HomeSlack) -> list[Boundary]:
    return [
        Boundary(slack, "users_info", failures=ANY_SLACK_CALL),
        Boundary(slack, "views_publish", failures=[*ANY_SLACK_CALL, LOST]),
    ]


def only_the_time_zone_failed(case: Case) -> bool:
    return all(call.boundary.name == "users_info" for call in case.failed_calls)


def the_tab_promises(
    slack: HomeSlack, shown: str
) -> tuple[Callable[[Case], None], ...]:
    """What the tab shows after a press, whichever button it was."""

    def the_press_fails_only_when_the_error_could_not_be_published(case: Case):
        published = case.calls_to("views_publish")
        last_failed = bool(published) and published[-1] in case.failed_calls
        assert (case.result is not None) == (
            last_failed and not only_the_time_zone_failed(case)
        ), case.result

    def when_only_the_time_zone_failed_the_tab_shows_the_servers(case: Case):
        only_when(only_the_time_zone_failed(case))
        view = slack.view
        assert view is not None
        assert ERROR not in view, view
        assert shown in view, view

    def when_anything_else_failed_the_tab_says_so(case: Case):
        only_when(not only_the_time_zone_failed(case))
        only_when(case.result is None)
        view = slack.view
        assert view is not None
        assert ERROR in view, view

    return (
        the_press_fails_only_when_the_error_could_not_be_published,
        when_only_the_time_zone_failed_the_tab_shows_the_servers,
        when_anything_else_failed_the_tab_says_so,
    )


def test_a_press_of_disable_ends_the_session_whatever_fails():
    slack = HomeSlack()
    back = restores(slack)

    def before() -> None:
        back()
        signed_in()

    runs = cases(
        press(slack, handle_disable_mcp_oauth_action, "disable_mcp_oauth"),
        slack_boundaries(slack),
        before=before,
        second_failures=True,
    )
    happy = next(runs)
    assert happy.result is None
    assert slack.view is not None
    assert "Enable" in slack.view
    assert "expires at" not in slack.view

    def the_session_is_ended(case: Case):
        assert session_left() == {}

    check(runs, the_session_is_ended, *the_tab_promises(slack, "Enable"))


def test_a_press_of_cancel_leaves_nothing_waiting_whatever_fails():
    slack = HomeSlack()
    back = restores(slack)
    pollers: list[agentcore_service.CancellableTokenPoller] = []

    def before() -> None:
        back()
        pollers.append(waiting())

    runs = cases(
        press(slack, handle_cancel_mcp_oauth_action, "cancel_mcp_oauth"),
        slack_boundaries(slack),
        before=before,
        second_failures=True,
    )
    happy = next(runs)
    assert happy.result is None
    assert slack.view is not None
    assert "Enable" in slack.view
    assert LINK not in slack.view

    def nothing_waits_for_the_person(case: Case):
        assert not waits_for_the_person()

    def the_polling_is_cancelled(case: Case):
        assert pollers[-1].cancelled
        assert not agentcore_service.active_oauth_pollers

    check(
        runs,
        nothing_waits_for_the_person,
        the_polling_is_cancelled,
        *the_tab_promises(slack, "Enable"),
    )


def test_a_press_of_enable_signs_the_person_in_or_says_what_failed():
    slack = HomeSlack()
    back = restores(slack)

    def before() -> None:
        back()
        forget()

    runs = cases(
        press(slack, handle_enable_mcp_oauth_action, "enable_mcp_oauth"),
        [
            *slack_boundaries(slack),
            Boundary(
                agentcore_service,
                "IdentityClient",
                answer=Identity,
                failures=[NO_CREDENTIALS],
            ),
            Boundary(
                agentcore_service,
                "create_workload_identity_token",
                answer=lambda **_: "identity-token",
            ),
            Boundary(control, "fetch_mcp_oauth_tools", answer=list_tools),
        ],
        before=before,
        second_failures=True,
    )
    happy = next(runs)
    assert happy.result is None
    assert slack.view is not None
    assert "Disable" in slack.view

    def a_press_that_shows_no_error_signed_the_person_in(case: Case):
        only_when(case.result is None)
        view = slack.view
        assert view is not None
        only_when(ERROR not in view)
        assert session_left().get("tools")

    def a_press_that_did_not_sign_the_person_in_leaves_nothing_waiting(case: Case):
        only_when(not session_left().get("tools"))
        assert not waits_for_the_person()

    check(
        runs,
        a_press_that_shows_no_error_signed_the_person_in,
        a_press_that_did_not_sign_the_person_in_leaves_nothing_waiting,
        *the_tab_promises(slack, "Disable"),
    )
