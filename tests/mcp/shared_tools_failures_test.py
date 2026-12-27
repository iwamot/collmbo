"""What the tools of the servers Collmbo authenticates itself come to when a
server fails.

Each run fails one listing or call, in every way `client_service` says it can
fail. A listing that fails raises nothing, as the refresh loop would end with
it, and costs only its server's tools until the next check. A server whose
token is not set is never asked. A call that fails raises, and gives nothing
to take for an answer.
"""

from __future__ import annotations

import asyncio

import pytest
from footfault import Call, Failure, Patch, Result, check, run
from mcp.types import CallToolResult, TextContent, Tool

from app.mcp import client_service, config_service, shared_tools_service
from app.mcp.cache_logic import LONGEST_LISTING_SECONDS, SHORTEST_LISTING_SECONDS
from app.mcp.client_service import (
    MCPAuthorizationError,
    MCPConnectionError,
    ToolListing,
)
from app.mcp.config_logic import normalize_mcp_config

UNREACHABLE = MCPConnectionError("Could not connect")
REFUSED = MCPAuthorizationError("refused the credential")
SERVERS = ("clock", "wiki", "desk")
# This one takes a token.
BEARER = "wiki"


def url_of(name: str) -> str:
    return f"https://{name}.example/mcp"


class Clock:
    """The time the listings go stale by."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now


def listed() -> dict[str, list[str]]:
    """What each server's loaded tools do."""
    loaded = shared_tools_service._loaded.values()
    does = [t["function"]["description"] for each in loaded for t in each.tools]
    return {name: [d for d in does if name in d] for name in SERVERS}


async def list_tools(url: str, *_: object) -> ToolListing:
    name = next(name for name in SERVERS if url == url_of(name))
    tool = Tool(name="run", description=f"{name} new", input_schema={})
    return ToolListing([tool], LONGEST_LISTING_SECONDS)


NEW = {name: [f"{name} new"] for name in SERVERS}
OLD = shared_tools_service._Loaded(
    [{"function": {"description": "old"}}], LONGEST_LISTING_SECONDS
)
KEYS = [("none", 0), ("none", 1), ("bearer", 0), ("bearer", 1)]
ANY_FAILURE = [Failure(UNREACHABLE), Failure(REFUSED)]


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """The servers set up, one of them without its token."""
    vault = {"name": "vault", "url": url_of("vault"), "token_env": "VAULT_TOKEN"}
    config = {
        "servers": [
            {
                "name": name,
                "url": url_of(name),
                "auth_type": "bearer" if name == BEARER else "none",
                "token_env": "WIKI_TOKEN",
            }
            for name in SERVERS
        ]
        + [{**vault, "auth_type": "bearer"}]
    }
    monkeypatch.setenv("WIKI_TOKEN", "token-wiki")
    monkeypatch.delenv("VAULT_TOKEN", raising=False)
    monkeypatch.setattr(config_service, "mcp_config", normalize_mcp_config(config))
    clock = Clock()
    monkeypatch.setattr(shared_tools_service, "time", clock)
    monkeypatch.setattr(shared_tools_service, "_loaded", {})
    # Once a run is over, every server is well.
    monkeypatch.setattr(shared_tools_service, "list_all_tools", list_tools)
    return clock


def asked(call: Call) -> str:
    return str(call.args[0])


def nothing_is_raised(result: Result):
    assert result.raised is None


def a_server_that_failed_gives_no_tools_and_the_others_their_new_ones(result: Result):
    failed = {asked(call) for call in result.failed_calls()}
    assert listed() == {
        name: [] if url_of(name) in failed else NEW[name] for name in SERVERS
    }


def test_a_failed_listing_costs_only_its_server_until_the_next_check(clock: Clock):
    def go_stale() -> None:
        # Every listing was made once.
        clock.now = LONGEST_LISTING_SECONDS
        shared_tools_service._loaded.update(dict.fromkeys(KEYS, OLD))

    runs = run(
        shared_tools_service.load_shared_mcp_tools,
        patches=[Patch(shared_tools_service.list_all_tools, failures=ANY_FAILURE)],
        reset=[go_stale],
    )
    happy = next(runs)
    assert listed() == NEW
    assert len(happy.calls()) == len(SERVERS)

    def only_a_server_that_takes_a_token_is_sent_its_own(result: Result):
        for call in result.calls():
            takes = asked(call) == url_of(BEARER)
            own = {"Authorization": "Bearer token-wiki"} if takes else None
            assert call.args[1] == own, asked(call)

    def a_server_without_its_token_is_never_asked(result: Result):
        assert url_of("vault") not in [asked(call) for call in result.calls()]

    def the_next_check_brings_the_tools_of_every_server(result: Result):
        clock.now += SHORTEST_LISTING_SECONDS
        asyncio.run(shared_tools_service.load_shared_mcp_tools())
        assert listed() == NEW

    check(
        runs,
        nothing_is_raised,
        a_server_that_failed_gives_no_tools_and_the_others_their_new_ones,
        only_a_server_that_takes_a_token_is_sent_its_own,
        a_server_without_its_token_is_never_asked,
        the_next_check_brings_the_tools_of_every_server,
    )


def test_tools_that_are_fresh_are_not_listed_again(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
):
    asyncio.run(shared_tools_service.load_shared_mcp_tools())

    async def not_to_be_asked(*_: object) -> ToolListing:
        raise AssertionError("the tools are fresh")

    monkeypatch.setattr(shared_tools_service, "list_all_tools", not_to_be_asked)
    clock.now += LONGEST_LISTING_SECONDS - 1
    before = dict(shared_tools_service._loaded)
    # The server without its token has no listing, and is looked at sooner.
    del before["bearer", 1]
    asyncio.run(shared_tools_service.load_shared_mcp_tools())
    assert before.items() <= shared_tools_service._loaded.items()


@pytest.mark.usefixtures("clock")
def test_a_server_gives_its_tools_or_none_to_be_listed_again_soon():
    runs = run(
        shared_tools_service._load_server,
        kwargs={
            "auth_type": "none",
            "server_index": 0,
            "server": config_service.get_no_auth_servers()[0],
            "headers": None,
            "now": 100.0,
        },
        patches=[Patch(shared_tools_service.list_all_tools, failures=ANY_FAILURE)],
    )
    loaded = next(runs).return_value
    assert [t["function"]["description"] for t in loaded.tools] == NEW["clock"]
    assert loaded.due_at == 100 + LONGEST_LISTING_SECONDS

    def it_has_no_tools_until_the_next_check(result: Result):
        assert result.raised is None
        assert result.return_value.tools == []
        assert result.return_value.due_at == 100 + SHORTEST_LISTING_SECONDS

    check(runs, it_has_no_tools_until_the_next_check)


@pytest.mark.usefixtures("clock")
def test_starting_gives_the_refreshing_and_the_tools_of_the_servers_that_are_well():
    runs = run(
        shared_tools_service.start_shared_mcp_tools_refresh_loop,
        patches=[Patch(shared_tools_service.list_all_tools, failures=ANY_FAILURE)],
        reset=[shared_tools_service._loaded],
    )
    assert isinstance(next(runs).return_value, asyncio.Task)
    assert listed() == NEW

    def the_refreshing_is_given(result: Result):
        assert result.raised is None
        assert isinstance(result.return_value, asyncio.Task)

    check(
        runs,
        the_refreshing_is_given,
        a_server_that_failed_gives_no_tools_and_the_others_their_new_ones,
    )


def test_the_refreshing_goes_on_whatever_fails_until_it_is_cancelled(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(shared_tools_service, "REFRESH_CHECK_SECONDS", 0)
    checks: list[float] = []

    async def note_the_check() -> None:
        checks.append(clock.now)
        clock.now += LONGEST_LISTING_SECONDS

    # The last thing each check does.
    monkeypatch.setattr(shared_tools_service, "refresh_oauth_mcp_tools", note_the_check)

    async def refresh() -> bool:
        """Refresh until the second check is over; whether it still goes on."""
        refreshing = await shared_tools_service.start_shared_mcp_tools_refresh_loop()
        while len(checks) < 2 and not refreshing.done():
            await asyncio.sleep(0)
        going_on = not refreshing.done()
        refreshing.cancel()
        await asyncio.gather(refreshing, return_exceptions=True)
        return going_on

    def it_goes_on(result: Result[bool]):
        assert result.return_value is True

    check(
        run(
            refresh,
            [Patch(shared_tools_service.list_all_tools, failures=ANY_FAILURE)],
            reset=[clock, checks, shared_tools_service._loaded],
        ),
        it_goes_on,
    )


def test_a_call_gives_the_tools_answer_or_raises():
    async def answer(**_: object) -> CallToolResult:
        return CallToolResult(content=[TextContent(type="text", text="09:30")])

    runs = run(
        shared_tools_service.process_shared_mcp_tool_call,
        kwargs={
            "server_url": url_of("clock"),
            "tool_name": "now",
            "arguments": {},
            "upload_files": False,
            "partition": "clock",
        },
        patches=[Patch(client_service.call_tool, fake=answer, failures=ANY_FAILURE)],
    )
    assert next(runs).return_value == ("09:30", [])

    def a_call_that_fails_raises(result: Result):
        assert result.raised is result.failures()[0].effect

    check(runs, a_call_that_fails_raises)
