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

import aiohttp
import pytest
from footfault import Patch, Result, check, run
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from app.bolt_listeners import handle_app_home_opened
from app.mcp import config_service, oauth_tools_service
from app.mcp.config_logic import normalize_mcp_config
from tests.reply_failures_test import ANY_SLACK_CALL, PERSON, response

SLACK_FAILURES = (SlackApiError, aiohttp.ClientError, TimeoutError)

ERROR = "A system error occurred."
# 2100-01-01 00:00:00 UTC, which is 09:00:00 in Tokyo.
ENDS = 4102444800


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
    slack = HomeSlack()

    async def open_home() -> Exception | None:
        try:
            await handle_app_home_opened(
                client=slack, event={"type": "app_home_opened", "user": PERSON}
            )
        except SLACK_FAILURES as error:
            return error
        return None

    runs = run(
        open_home,
        [
            Patch(slack.users_info, failures=ANY_SLACK_CALL),
            Patch(slack.views_publish, failures=ANY_SLACK_CALL),
        ],
        reset=[slack],
    )
    happy = next(runs)
    assert happy.return_value is None
    shown = slack.view
    assert shown is not None
    assert "*desk*" in shown
    assert "*mail* (expires at 09:00:00)" in shown

    def publishes_failed(result: Result) -> int:
        return len(result.failed_calls(to=slack.views_publish))

    def opening_fails_when_the_error_could_not_be_published_either(result: Result):
        if publishes_failed(result) == 2:
            assert isinstance(result.return_value, SLACK_FAILURES)

    def opening_does_not_fail_otherwise(result: Result):
        if publishes_failed(result) != 2:
            assert result.return_value is None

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
