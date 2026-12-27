"""What a person's sessions with MCP servers come to when a server fails.

A person has signed in to the servers, and their tools were listed with the
person's token. Each run fails one listing or call, in every way
`client_service` says it can fail.

A listing that fails leaves the session and the tools it had. When all of
them are refreshed, it raises nothing, as the refresh loop would end with it,
and the next check brings the new tools. Only a call the server refuses the
token of ends the session, and then the person is asked to sign in again; any
other failure raises as it does for any server, and leaves the session as it
was.
"""

from __future__ import annotations

import asyncio
from copy import deepcopy

import pytest
from footfault import Failure, Patch, Result, check, run
from mcp.types import CallToolResult, TextContent, Tool

from app.mcp import client_service, config_service, oauth_tools_service
from app.mcp.cache_logic import LONGEST_LISTING_SECONDS, SHORTEST_LISTING_SECONDS
from app.mcp.client_service import ToolListing
from app.mcp.config_logic import normalize_mcp_config
from app.tools_logic import UserFacingError
from tests.mcp.shared_tools_failures_test import REFUSED, UNREACHABLE, Clock, url_of

PERSON = "U0AAA0001"
SERVERS = ("desk", "notes")
TOKENS = {name: f"token-{name}" for name in SERVERS}
OLD = [{"function": {"description": "old"}}]


class Clocks(Clock):
    """The time the listings go stale by, and that sessions end by."""

    def time(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clocks:
    """The person signed in to every server, whose listings are all stale."""
    config = {
        "servers": [
            {"name": name, "url": url_of(name), "auth_type": "user_federation"}
            for name in SERVERS
        ]
    }
    monkeypatch.setattr(config_service, "mcp_config", normalize_mcp_config(config))
    monkeypatch.setattr(oauth_tools_service, "user_oauth_sessions", {})
    clock = Clocks()
    monkeypatch.setattr(oauth_tools_service, "time", clock)
    return clock


def sign_in(clock: Clocks) -> None:
    clock.now = LONGEST_LISTING_SECONDS
    oauth_tools_service.user_oauth_sessions[PERSON] = {
        name: {
            "token": TOKENS[name],
            "expires_at": 10 * LONGEST_LISTING_SECONDS,
            "tools": deepcopy(OLD),
            "tools_due_at": clock.now,
        }
        for name in SERVERS
    }


def sessions() -> dict[str, dict]:
    return deepcopy(oauth_tools_service.user_oauth_sessions.get(PERSON, {}))


def does(tools: list[dict]) -> list[str]:
    return [tool["function"]["description"] for tool in tools]


async def list_tools(url: str, headers: dict[str, str], _: str) -> ToolListing:
    name = next(name for name in SERVERS if url == url_of(name))
    assert headers["Authorization"] == f"Bearer token-{name}"
    tool = Tool(name="run", description=f"{name} new", input_schema={})
    return ToolListing([tool], LONGEST_LISTING_SECONDS)


def test_fetching_keeps_the_new_tools_or_raises_and_leaves_the_old(clock: Clocks):
    runs = run(
        oauth_tools_service.fetch_mcp_oauth_tools,
        kwargs={
            "user_id": PERSON,
            "server_name": "desk",
            "server_url": url_of("desk"),
            "token": TOKENS["desk"],
        },
        patches=[
            Patch(
                client_service.list_all_tools,
                fake=list_tools,
                failures=[Failure(UNREACHABLE), Failure(REFUSED)],
            )
        ],
        reset=[lambda: sign_in(clock)],
    )
    happy = next(runs)
    assert does(happy.return_value) == ["desk new"]
    assert sessions()["desk"]["tools"] == happy.return_value
    sign_in(clock)
    before = sessions()

    def a_failed_listing_raises(result: Result):
        assert result.raised is result.failures()[0].effect

    def a_failed_listing_changes_no_session(result: Result):
        assert sessions() == before

    check(runs, a_failed_listing_raises, a_failed_listing_changes_no_session)


def tools_left() -> dict[str, list[str]]:
    return {name: does(session["tools"]) for name, session in sessions().items()}


def test_a_failed_refresh_keeps_the_old_tools_until_the_next_check(
    clock: Clocks, monkeypatch: pytest.MonkeyPatch
):
    # The next check, once the run is over, finds every server well.
    monkeypatch.setattr(oauth_tools_service, "list_all_tools", list_tools)
    runs = run(
        oauth_tools_service.refresh_oauth_mcp_tools,
        patches=[
            Patch(
                oauth_tools_service.list_all_tools,
                failures=[Failure(UNREACHABLE), Failure(REFUSED)],
            )
        ],
        reset=[lambda: sign_in(clock)],
    )
    new = {name: [f"{name} new"] for name in SERVERS}
    happy = next(runs)
    assert tools_left() == new
    assert len(happy.calls()) == len(SERVERS)

    def nothing_is_raised(result: Result):
        assert result.raised is None

    # The person stays signed in to every server.
    def a_server_that_failed_keeps_its_tools_and_the_others_have_new_ones(
        result: Result,
    ):
        failed = {call.args[0] for call in result.failed_calls()}
        assert tools_left() == {
            name: ["old"] if url_of(name) in failed else new[name] for name in SERVERS
        }

    def the_next_check_brings_the_new_tools_of_every_server(result: Result):
        clock.now += SHORTEST_LISTING_SECONDS
        asyncio.run(oauth_tools_service.refresh_oauth_mcp_tools())
        assert tools_left() == new

    check(
        runs,
        nothing_is_raised,
        a_server_that_failed_keeps_its_tools_and_the_others_have_new_ones,
        the_next_check_brings_the_new_tools_of_every_server,
    )


def test_tools_that_are_fresh_are_not_listed_again(
    clock: Clocks, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(oauth_tools_service, "list_all_tools", list_tools)
    sign_in(clock)
    asyncio.run(oauth_tools_service.refresh_oauth_mcp_tools())

    async def not_to_be_asked(*_: object) -> ToolListing:
        raise AssertionError("the tools are fresh")

    monkeypatch.setattr(oauth_tools_service, "list_all_tools", not_to_be_asked)
    before = sessions()
    clock.now += LONGEST_LISTING_SECONDS - 1
    asyncio.run(oauth_tools_service.refresh_oauth_mcp_tools())
    assert sessions() == before


def test_only_a_refused_token_ends_the_session(clock: Clocks):
    async def answer(*, headers: dict[str, str], **_: object) -> CallToolResult:
        assert headers["Authorization"] == "Bearer token-desk"
        return CallToolResult(content=[TextContent(type="text", text="09:30")])

    refused = Failure(REFUSED)
    runs = run(
        oauth_tools_service.process_oauth_mcp_tool_call,
        kwargs={
            "tool_name": "now",
            "arguments": {},
            "user_id": PERSON,
            "server_index": 0,
        },
        patches=[
            Patch(
                client_service.call_tool,
                fake=answer,
                failures=[Failure(UNREACHABLE), refused],
            )
        ],
        reset=[lambda: sign_in(clock)],
    )
    sign_in(clock)
    before = sessions()
    assert next(runs).return_value == ("09:30", [])
    assert sessions() == before

    def a_refused_token_ends_its_session_alone_and_asks_to_sign_in_again(
        result: Result,
    ):
        if refused in result.failures():
            assert isinstance(result.raised, UserFacingError)
            assert "desk" in str(result.raised)
            assert sessions() == {"notes": before["notes"]}

    def any_other_failure_raises_and_leaves_the_sessions(result: Result):
        if refused not in result.failures():
            assert result.raised is UNREACHABLE
            assert sessions() == before

    check(
        runs,
        a_refused_token_ends_its_session_alone_and_asks_to_sign_in_again,
        any_other_failure_raises_and_leaves_the_sessions,
    )
