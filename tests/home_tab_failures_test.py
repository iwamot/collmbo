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

import asyncio

import aiohttp
import pytest
from footfault import Boundary, cases
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from app.bolt_listeners import handle_app_home_opened
from app.mcp import config_service, oauth_tools_service
from app.mcp.config_logic import normalize_mcp_config
from tests.reply_failures_test import ANY_SLACK_CALL, LOST, PERSON, response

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

    def before() -> None:
        slack.view = None

    runs = cases(
        lambda: asyncio.run(open_home()),
        [
            Boundary(slack, "users_info", failures=ANY_SLACK_CALL),
            Boundary(slack, "views_publish", failures=[*ANY_SLACK_CALL, LOST]),
        ],
        before=before,
        second_failures=True,
    )
    happy = next(runs)
    assert happy.result is None
    shown = slack.view
    assert shown is not None
    assert "*desk*" in shown
    assert "*mail* (expires at 09:00:00)" in shown

    checked = 0
    for case in runs:
        checked += 1
        failed = [call.boundary.name for call in case.calls if call.failure]
        publishes = failed.count("views_publish")
        view = slack.view
        if publishes == 2:
            # The error could not be published either.
            assert isinstance(case.result, SLACK_FAILURES), case
            continue
        assert case.result is None, case
        assert view is not None, case
        if publishes == 1:
            # The servers did not reach the tab: an error is in their place.
            assert ERROR in view, (case, view)
            assert "desk" not in view, (case, view)
            continue
        assert ERROR not in view, (case, view)
        assert "*desk*" in view, (case, view)
        # Without the person's time zone, the time is in UTC.
        ends = "00:00:00" if "users_info" in failed else "09:00:00"
        assert f"*mail* (expires at {ends})" in view, (case, view)
    assert checked >= len(happy.calls)
