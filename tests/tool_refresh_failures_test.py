"""What checking the MCP servers' tool listings leaves when a request fails.

Collmbo has listed the tools of two servers it authenticates itself, and of
two a person has signed in to, and every listing has gone stale. Each server
has a new tool in place of the old one. The check the refresh loop makes
runs, and then the next one. The servers are real MCP servers running in the
test's own process, reached over HTTP through ASGI. Each run fails one
request of the first check where it reaches its server, at every position
and in every way it can fail: that request alone, or every later one of the
check too.

Whatever fails, the check raises nothing, as the loop would end with it. A
failure costs only the server it hit: the others give their new tools. A
server a person signed in to keeps the tools it had, and the person stays
signed in; one Collmbo authenticates itself gives none meanwhile. The next
check, with the failure over, brings the new tools of every server.
"""

from __future__ import annotations

import asyncio
import dataclasses
from contextlib import AsyncExitStack
from copy import deepcopy

import httpx2
import pytest
from footfault import Boundary, Call, Case, cases, check, raises, returns
from mcp.server.mcpserver import MCPServer
from starlette.applications import Starlette

from app.mcp import (
    client_service,
    config_service,
    oauth_tools_service,
    shared_tools_service,
)
from app.mcp.cache_logic import LONGEST_LISTING_SECONDS, SHORTEST_LISTING_SECONDS
from app.mcp.config_logic import normalize_mcp_config

PERSON = "U0AAA0001"
SHARED = ("clock", "wiki")
SIGNED_IN = ("desk", "notes")
# Each server at a port of its own, which its guard against DNS rebinding
# accepts.
PORTS = {name: 8000 + i for i, name in enumerate((*SHARED, *SIGNED_IN))}

ONCE = [
    raises(lambda: httpx2.ConnectError("connection refused")),
    raises(lambda: httpx2.ReadTimeout("timed out")),
    raises(lambda: httpx2.RemoteProtocolError("peer closed connection")),
    returns("401", lambda: httpx2.Response(401)),
    returns("503", lambda: httpx2.Response(503)),
]


class Clock:
    """The time the listings go stale by."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.now


clock = Clock()


def in_first_check(*_: object, **__: object) -> bool:
    return clock.now == LONGEST_LISTING_SECONDS


# What fails a request is over by the next check.
ANY_REQUEST = [
    dataclasses.replace(failure, when=in_first_check, lasting=lasting)
    for failure in ONCE
    for lasting in (False, True)
]


def server_of(call: Call) -> str:
    """The server a request was sent to."""
    request = call.args[1]
    assert isinstance(request, httpx2.Request)
    return next(name for name, port in PORTS.items() if port == request.url.port)


def serve(name: str, does: str) -> Starlette:
    """A server with one tool, as an ASGI app; each runs only once."""
    server = MCPServer(name)
    server.add_tool(lambda: "done", name="run", description=does)
    return server.streamable_http_app(json_response=True, stateless_http=True)


def listed() -> dict[str, list[str]]:
    """What the tools a reply to the person would have do, by server."""
    does = [
        tool["function"]["description"]
        for tool in (
            *shared_tools_service.get_shared_mcp_tools(),
            *oauth_tools_service.get_flattened_user_oauth_mcp_tools(PERSON),
        )
    ]
    return {name: [d for d in does if name in d] for name in PORTS}


async def check_listings() -> None:
    await shared_tools_service.load_shared_mcp_tools()
    await oauth_tools_service.refresh_oauth_mcp_tools()


def test_a_failed_listing_costs_only_its_server_until_the_next_check(
    monkeypatch: pytest.MonkeyPatch,
):
    config = {
        "servers": [
            {
                "name": name,
                "url": f"http://127.0.0.1:{port}/mcp",
                "auth_type": "none" if name in SHARED else "user_federation",
            }
            for name, port in PORTS.items()
        ]
    }
    monkeypatch.setattr(config_service, "mcp_config", normalize_mcp_config(config))
    monkeypatch.setattr(clock, "now", 0.0)
    monkeypatch.setattr(shared_tools_service, "time", clock)
    monkeypatch.setattr(oauth_tools_service, "time", clock)
    apps: dict[int, Starlette] = {}

    def local_client(
        headers: dict[str, str] | None = None, **_: object
    ) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(
            mounts={
                f"http://127.0.0.1:{port}": httpx2.ASGITransport(app=app)
                for port, app in apps.items()
            },
            headers=headers,
        )

    monkeypatch.setattr(client_service, "create_mcp_http_client", local_client)

    async def with_servers(suffix: str, checks: int) -> list[dict[str, list[str]]]:
        """Check with every server up, each with a tool of this suffix."""
        async with AsyncExitStack() as servers:
            for name, port in PORTS.items():
                apps[port] = serve(name, f"{name}_{suffix}")
                await servers.enter_async_context(
                    apps[port].router.lifespan_context(apps[port])
                )
            after = []
            for _ in range(checks):
                await check_listings()
                after.append(listed())
                clock.now += SHORTEST_LISTING_SECONDS
            return after

    def forget_listings() -> None:
        monkeypatch.setattr(
            client_service, "_LISTINGS", type(client_service._LISTINGS)()
        )

    # Every listing is made once, and then goes stale.
    monkeypatch.setattr(shared_tools_service, "_loaded", {})
    monkeypatch.setattr(oauth_tools_service, "user_oauth_sessions", {})
    forget_listings()
    for name in SIGNED_IN:
        oauth_tools_service.set_user_oauth_session(
            PERSON, name, f"token-{name}", 10 * LONGEST_LISTING_SECONDS
        )
    [old] = asyncio.run(with_servers("old", 1))
    assert old == {name: [f"{name}_old"] for name in PORTS}
    loaded = dict(shared_tools_service._loaded)
    sessions = deepcopy(oauth_tools_service.user_oauth_sessions[PERSON])

    def before() -> None:
        clock.now = LONGEST_LISTING_SECONDS
        monkeypatch.setattr(shared_tools_service, "_loaded", dict(loaded))
        oauth_tools_service.user_oauth_sessions[PERSON] = deepcopy(sessions)
        forget_listings()

    runs = cases(
        lambda: asyncio.run(with_servers("new", 2)),
        [Boundary(httpx2.ASGITransport, "handle_async_request", failures=ANY_REQUEST)],
        before=before,
    )
    new = {name: [f"{name}_new"] for name in PORTS}
    happy = next(runs)
    assert happy.result == [new, new]

    def hit(case: Case) -> set[str]:
        return {server_of(call) for call in case.failed_calls}

    def a_failure_costs_only_the_server_it_hit(case: Case):
        first, _ = case.result
        for name in PORTS:
            if name not in hit(case):
                assert first[name] == new[name], name

    def a_server_that_was_hit_gives_its_new_tools_or_those_it_has_meanwhile(
        case: Case,
    ):
        first, _ = case.result
        for name in PORTS:
            # A server a person signed in to keeps the tools it had; one
            # Collmbo authenticates itself gives none.
            meanwhile = [] if name in SHARED else old[name]
            if name in hit(case):
                assert first[name] in (meanwhile, new[name]), name

    def the_person_stays_signed_in(case: Case):
        signed_in = oauth_tools_service.get_user_oauth_sessions(PERSON)
        assert set(signed_in) == set(SIGNED_IN)

    def the_next_check_brings_the_new_tools_of_every_server(case: Case):
        _, second = case.result
        assert second == new

    check(
        runs,
        a_failure_costs_only_the_server_it_hit,
        a_server_that_was_hit_gives_its_new_tools_or_those_it_has_meanwhile,
        the_person_stays_signed_in,
        the_next_check_brings_the_new_tools_of_every_server,
    )
