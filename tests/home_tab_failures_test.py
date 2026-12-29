"""What opening the Home tab shows when one call fails.

Opening the tab publishes the servers, and when a server the person signed
in to is listed, the time its session ends, in the person's own time zone.
Slack is a fake that keeps the view last published, and each run fails one
of its calls, at every position and in every way a Slack call can fail, and
once more each call that failure brought about. Whatever fails, the tab
shows the servers, in UTC when the time zone could not be read; or, when
publishing them failed, an error in their place; and opening fails only
when the error could not be published either.
"""

from __future__ import annotations

import pytest
from footfault import Failure, Patch, Result, check, run
from slack_sdk.web.async_client import AsyncWebClient
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from app.bolt_listeners import handle_app_home_opened
from app.home_tab_service import get_user_timezone, update_home_tab
from app.mcp import config_service, oauth_tools_service
from app.mcp.config_logic import normalize_mcp_config
from tests.reply_failures_test import ANY_SLACK_CALL, PERSON, response

ERROR = "A system error occurred."
# 2100-01-01 00:00:00 UTC, which is 09:00:00 in Tokyo.
ENDS = 4102444800
# Slack answers, with no time zone in what it knows of the person.
NO_ZONE = Failure(
    response({"ok": True, "user": {"id": PERSON, "tz": None}}), label="no time zone"
)


class HomeSlack(AsyncWebClient):
    """The person's Home tab, as last published."""

    def __init__(self) -> None:
        super().__init__()
        self.view: str | None = None

    async def users_info(self, **kwargs: object) -> AsyncSlackResponse:
        user = {"id": kwargs.get("user"), "tz": "Asia/Tokyo"}
        return response({"ok": True, "user": user})

    async def views_publish(self, **kwargs: object) -> AsyncSlackResponse:
        self.view = str(kwargs.get("view"))
        return response({"ok": True})


def test_opening_home_shows_the_servers_or_an_error(monkeypatch: pytest.MonkeyPatch):
    config = {
        "servers": [
            {"name": "desk", "url": "https://desk.example/mcp", "auth_type": "none"},
            {
                "name": "mail",
                "url": "https://mail.example/mcp",
                "auth_type": "user_federation",
                "agentcore_provider": "mail-provider",
            },
        ]
    }
    monkeypatch.setattr(config_service, "mcp_config", normalize_mcp_config(config))
    monkeypatch.setattr(oauth_tools_service, "user_oauth_sessions", {})
    oauth_tools_service.set_user_oauth_session(PERSON, "mail", "token", ENDS)
    oauth_tools_service.set_user_oauth_mcp_tools(PERSON, "mail", [], due_at=0.0)
    slack = HomeSlack()

    runs = run(
        handle_app_home_opened,
        kwargs={"client": slack, "event": {"type": "app_home_opened", "user": PERSON}},
        patches=[
            Patch(slack.users_info, failures=[*ANY_SLACK_CALL, NO_ZONE]),
            Patch(slack.views_publish, failures=ANY_SLACK_CALL),
        ],
        reset=[slack],
    )
    next(runs)
    shown = slack.view
    assert shown is not None
    assert "*desk*" in shown
    assert "*mail* (expires at 09:00:00)" in shown

    def publishes_failed(result: Result) -> int:
        return len(result.failed_calls(to=slack.views_publish))

    def opening_fails_when_the_error_could_not_be_published_either(result: Result):
        if publishes_failed(result) == 2:
            last = result.failures(to=slack.views_publish)[-1]
            assert result.raised is last.effect

    def opening_does_not_fail_otherwise(result: Result):
        if publishes_failed(result) != 2:
            assert result.raised is None

    def when_publishing_the_servers_failed_an_error_is_in_their_place(result: Result):
        if publishes_failed(result) == 1:
            view = slack.view
            assert view is not None
            # The servers did not reach the tab.
            assert ERROR in view, view
            assert "desk" not in view, view

    def when_no_publishing_failed_the_tab_shows_the_servers(result: Result):
        if publishes_failed(result) == 0:
            view = slack.view
            assert view is not None
            assert ERROR not in view, view
            assert "*desk*" in view, view

    def the_time_is_in_utc_when_the_time_zone_could_not_be_read(result: Result):
        if publishes_failed(result) == 0 and result.failed_calls(to=slack.users_info):
            view = slack.view
            assert view is not None
            assert "*mail* (expires at 00:00:00)" in view, view

    check(
        runs,
        opening_fails_when_the_error_could_not_be_published_either,
        opening_does_not_fail_otherwise,
        when_publishing_the_servers_failed_an_error_is_in_their_place,
        when_no_publishing_failed_the_tab_shows_the_servers,
        the_time_is_in_utc_when_the_time_zone_could_not_be_read,
    )


def test_a_time_zone_that_cannot_be_read_is_utc():
    slack = HomeSlack()

    runs = run(
        get_user_timezone,
        args=[slack, PERSON],
        patches=[Patch(slack.users_info, failures=[*ANY_SLACK_CALL, NO_ZONE])],
    )
    assert next(runs).return_value == "Asia/Tokyo"

    def the_time_zone_is_utc(result: Result):
        assert (result.raised, result.return_value) == (None, "UTC")

    check(runs, the_time_zone_is_utc)


def test_updating_home_fails_only_when_it_could_not_be_published(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(config_service, "mcp_config", normalize_mcp_config(None))
    slack = HomeSlack()

    runs = run(
        update_home_tab,
        args=[slack, PERSON],
        patches=[
            Patch(slack.users_info, failures=[*ANY_SLACK_CALL, NO_ZONE]),
            Patch(slack.views_publish, failures=ANY_SLACK_CALL),
        ],
        reset=[slack],
    )
    next(runs)
    shown = slack.view
    assert shown is not None

    def an_update_that_succeeds_shows_the_tab(result: Result):
        if result.raised is None:
            assert slack.view == shown

    def an_update_fails_exactly_when_publishing_did(result: Result):
        failed = result.failures(to=slack.views_publish)
        assert result.raised is (failed[0].effect if failed else None)

    check(
        runs,
        an_update_that_succeeds_shows_the_tab,
        an_update_fails_exactly_when_publishing_did,
    )
