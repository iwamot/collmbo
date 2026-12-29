"""What listing and calling an MCP server's tools give when a request fails.

The server is a real MCP server running in the test's own process, reached
over HTTP through ASGI. Each run fails one of the requests where it reaches
the server, at every position and in every way it can fail, the server
refusing the credential among them, and then each request that failure
brings about.

A listing holds every tool of the server or fails: it never holds the first
pages alone. A call raises only when its session cannot be opened, and says
the credential was refused only when the server refused it. Once the session
is open the call gives one result: the tool's answer, or the failure when the
tool failed or a request did. This holds too for a tool that first answers
that it is still working, which has the call sent again, and for a tool whose
arguments the server came to route by after its tools were listed: the call
is refused for the headers it lacks, the tools are listed again, and the call
is sent again. And it holds for a tool whose answer is not in the shape it was
listed with: the answer is given as it came.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable
from copy import deepcopy
from typing import Annotated

import httpx2
import pytest
from footfault import Failure, Patch, Result, check, run
from mcp import MCPError
from mcp.client import Client, ClientSession
from mcp.server.caching import CacheHint
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.request_state import RequestStateSecurity
from mcp.types import (
    HEADER_MISMATCH,
    INVALID_REQUEST,
    CallToolResult,
    ListToolsResult,
    TextContent,
    Tool,
)
from mcp_types import InputRequiredResult
from pydantic import Field
from starlette.applications import Starlette

from app.mcp import client_service
from app.mcp.client_service import (
    MCPAuthorizationError,
    MCPConnectionError,
    call_tool,
    list_all_tools,
)

# A server's own address, which its guard against DNS rebinding accepts.
URL = "http://127.0.0.1:8000/mcp"
PARTITION = "clock"
SEALED = RequestStateSecurity(keys=[b"k" * 32])


class Clock:
    """What the server's tool reads the time from."""

    def read(self) -> str:
        return "09:30"


clock = Clock()

AT_ONCE = "answers at once"
WORKS_FIRST = "works first"
STALE = "refused for a stale listing"
RESHAPED = "answers in another shape than listed"


def server_that(mode: str) -> MCPServer:
    """A server with one tool, `now`."""
    # The listing is kept, so a call is made with the one kept.
    server = MCPServer(
        "clock",
        request_state_security=SEALED,
        cache_hints={"tools/list": CacheHint(ttl_ms=600_000)},
    )

    def now(zone: str, ctx: Context) -> str | InputRequiredResult:
        """Tell the time."""
        if mode == WORKS_FIRST and not ctx.request_state:
            # It asks for nothing, so the client is to call again.
            return InputRequiredResult(request_state="working")
        return clock.read()

    def now_routed(
        zone: Annotated[str, Field(json_schema_extra={"x-mcp-header": "Zone"})],
    ) -> str:
        """Tell the time."""
        return clock.read()

    def now_reshaped(zone: str) -> CallToolResult:
        """Tell the time."""
        return CallToolResult(content=[TextContent(type="text", text=clock.read())])

    tools = {STALE: now_routed, RESHAPED: now_reshaped}
    server.add_tool(tools.get(mode, now), name="now")
    return server


# How a request fails: it cannot connect, the answer does not come in time
# (httpx2 gives that no message), the connection is cut while it comes, or the server has a bad moment.
ANY_REQUEST = [
    Failure(httpx2.ConnectError("connection refused")),
    Failure(httpx2.ReadTimeout("")),
    Failure(httpx2.RemoteProtocolError("peer closed connection")),
    Failure(httpx2.Response(503), label="503"),
]
# The server refusing the credential.
REFUSED = Failure(httpx2.Response(401), label="401")
# How the tool fails on the server.
TOOL_FAILURE = Failure(RuntimeError("the clock stopped"))


def method(request: object) -> str | None:
    """Name the JSON-RPC method a request sends, if it sends one."""
    assert isinstance(request, httpx2.Request)
    try:
        body = json.loads(request.content)
    except ValueError:
        return None
    return body.get("method") if isinstance(body, dict) else None


def failed_methods(result: Result) -> list[str | None]:
    """What the failed requests were sending."""
    failed = result.failed_calls(to=httpx2.ASGITransport.handle_async_request)
    return [method(call.args[1]) for call in failed]


class Servers:
    """The servers in this process, each run's its own: one's sessions run once."""

    def __init__(self) -> None:
        self.latest: Starlette | None = None
        self._serving: asyncio.Task[None] | None = None

    async def start(self, app: Starlette) -> None:
        """Have it serve until the event loop ends."""
        up = asyncio.Event()

        async def serve() -> None:
            async with app.router.lifespan_context(app):
                up.set()
                await asyncio.Event().wait()

        self.latest = app
        self._serving = asyncio.create_task(serve())
        await up.wait()

    def client(
        self, headers: dict[str, str] | None = None, **_: object
    ) -> httpx2.AsyncClient:
        """A client whose requests reach the latest server."""
        assert self.latest is not None
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.latest), headers=headers
        )


@pytest.fixture
def servers(monkeypatch: pytest.MonkeyPatch) -> Servers:
    servers = Servers()
    monkeypatch.setattr(client_service, "create_mcp_http_client", servers.client)
    return servers


def on_a_server(
    servers: Servers, mode: str, *args: object
) -> Callable[[], Awaitable[list[object]]]:
    """Give the arguments once a server is there to be reached."""

    async def started() -> list[object]:
        app = server_that(mode).streamable_http_app(
            json_response=True, stateless_http=True
        )
        await servers.start(app)
        return list(args)

    return started


def only_a_refused_credential_is_said_to_be_refused(result: Result):
    if isinstance(result.raised, MCPAuthorizationError):
        assert all(failure is REFUSED for failure in result.failures())


class LeftError(Exception):
    """What is raised within a session, and comes out of it as it is."""


@pytest.mark.parametrize("raising", [False, True])
def test_a_session_opens_or_says_whether_the_credential_was_refused(
    raising: bool, servers: Servers
):
    within: list[str] = []

    async def open_and_leave() -> None:
        """Open a session and leave it, as it ends or by raising."""
        with contextlib.suppress(LeftError):
            async with client_service._open_session(URL, None, PARTITION) as client:
                assert client.server_info is not None
                within.append(client.server_info.name)
                if raising:
                    raise LeftError

    runs = run(
        open_and_leave,
        args=on_a_server(servers, AT_ONCE),
        patches=[
            Patch(
                httpx2.ASGITransport.handle_async_request,
                failures=[*ANY_REQUEST, REFUSED],
            )
        ],
        reset=[within],
    )

    def one_that_opens_raises_nothing_of_its_own(result: Result):
        if within:
            assert within == ["clock"]
            assert result.raised is None

    def one_that_does_not_open_raises_why(result: Result):
        if not within:
            refused = result.failures()[-1] is REFUSED
            kind = MCPAuthorizationError if refused else MCPConnectionError
            assert type(result.raised) is kind

    check(
        runs,
        one_that_opens_raises_nothing_of_its_own,
        one_that_does_not_open_raises_why,
    )


PAGES = {None: ("a", "2"), "2": ("b", "3"), "3": ("c", None)}


async def give_page(
    _: Client, *, cursor: str | None = None, **__: object
) -> ListToolsResult:
    name, following = PAGES[cursor]
    tool = Tool(name=name, input_schema={"type": "object"})
    return ListToolsResult(tools=[tool], next_cursor=following)


LISTING = Patch(
    Client.list_tools,
    fake=give_page,
    failures=[
        Failure(httpx2.ReadTimeout("")),
        Failure(httpx2.ConnectError("connection refused")),
    ],
)


def test_a_listing_holds_every_tool_or_fails(servers: Servers):
    runs = run(
        list_all_tools,
        args=on_a_server(servers, AT_ONCE, URL, None, PARTITION),
        patches=[
            Patch(
                httpx2.ASGITransport.handle_async_request,
                failures=[*ANY_REQUEST, REFUSED],
            ),
            LISTING,
        ],
    )

    def names(result: Result) -> list[str]:
        return [tool.name for tool in result.return_value.tools]

    happy = next(runs)
    assert names(happy) == ["a", "b", "c"]

    def a_listing_that_is_given_is_whole(result: Result):
        if result.raised is None:
            assert names(result) == ["a", "b", "c"]

    def a_page_that_fails_fails_the_listing(result: Result):
        if result.failed_calls(to=Client.list_tools):
            assert isinstance(result.raised, MCPConnectionError)

    check(
        runs,
        a_listing_that_is_given_is_whole,
        a_page_that_fails_fails_the_listing,
        only_a_refused_credential_is_said_to_be_refused,
    )


@pytest.mark.parametrize(("name", "read"), [("a", 1), ("b", 2), ("c", 3), ("?", 3)])
def test_listing_again_reads_anew_up_to_the_tool_or_fails(name: str, read: int):
    runs = run(client_service._relist, args=[Client(URL), name], patches=[LISTING])
    asked = [call.kwargs for call in next(runs).calls()]
    assert asked == [
        {"cursor": cursor, "cache_mode": "refresh"} for cursor in list(PAGES)[:read]
    ]

    def a_page_that_fails_fails_it(result: Result):
        assert result.raised is result.failures()[0].effect

    check(runs, a_page_that_fails_fails_it)


# The server refuses a call for headers that do not match its schema.
MISMATCH = Failure(MCPError(code=HEADER_MISMATCH, message="headers do not match"))


def test_a_call_refused_for_its_headers_is_sent_once_more_with_the_tools_listed_anew():
    connected: list[asyncio.Task[None]] = []

    async def give_result(*_: object, **__: object) -> CallToolResult:
        return CallToolResult(content=[TextContent(type="text", text="09:30")])

    async def once_connected() -> list[object]:
        ready: asyncio.Future[Client] = asyncio.get_running_loop().create_future()

        async def connect() -> None:
            async with Client(server_that(AT_ONCE)) as client:
                ready.set_result(client)
                await asyncio.Event().wait()

        # It stays connected until the event loop ends.
        connected[:] = [asyncio.create_task(connect())]
        return [await ready, "now", {"zone": "JST"}, None, "state"]

    runs = run(
        client_service._send_call,
        args=once_connected,
        patches=[
            Patch(
                ClientSession.call_tool,
                fake=give_result,
                failures=[
                    MISMATCH,
                    Failure(MCPError(code=INVALID_REQUEST, message="no")),
                    Failure(httpx2.ReadTimeout("")),
                ],
            ),
            LISTING,
        ],
    )
    assert next(runs).return_value.content[0].text == "09:30"

    def only_one_refusal_for_the_headers_is_got_over(result: Result):
        failures = result.failures()
        assert result.raised is (
            None if failures == [MISMATCH] else failures[-1].effect
        )

    def it_is_sent_again_only_after_that_and_with_the_tools_listed(result: Result):
        sent = [call.function for call in result.calls()]
        refused = result.failures()[0] is MISMATCH
        listed = refused and not result.failed_calls(to=Client.list_tools)
        assert sent.count(ClientSession.call_tool) == (2 if listed else 1)
        assert (Client.list_tools in sent) == refused
        assert sent[-1] == ClientSession.call_tool or not listed

    def it_is_sent_the_same_both_times(result: Result):
        sent = result.calls(to=ClientSession.call_tool)
        if len(sent) == 2:
            first, again = ((call.args[1:], call.kwargs) for call in sent)
            assert first == again

    check(
        runs,
        only_one_refusal_for_the_headers_is_got_over,
        it_is_sent_again_only_after_that_and_with_the_tools_listed,
        it_is_sent_the_same_both_times,
    )


@pytest.mark.parametrize("mode", [AT_ONCE, WORKS_FIRST, STALE, RESHAPED])
def test_a_call_gives_one_result_unless_its_session_cannot_be_opened(
    mode: str, servers: Servers, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(client_service, "STATE_ONLY_WAIT_SECONDS", 0)
    kept = type(client_service._LISTINGS)()
    monkeypatch.setattr(client_service, "_LISTINGS", kept)
    if mode in (STALE, RESHAPED):
        # Listed before the server came to route calls by the argument, or to
        # answer without the structured content its tool was listed with.
        async def list_them() -> None:
            await on_a_server(servers, AT_ONCE)()
            await list_all_tools(URL, None, PARTITION)

        asyncio.run(list_them())

    def as_listed() -> None:
        monkeypatch.setattr(client_service, "_LISTINGS", deepcopy(kept))

    runs = run(
        call_tool,
        args=on_a_server(servers, mode),
        kwargs={
            "url": URL,
            "headers": None,
            "partition": PARTITION,
            "name": "now",
            "arguments": {"zone": "JST"},
        },
        patches=[
            Patch(
                httpx2.ASGITransport.handle_async_request,
                failures=[*ANY_REQUEST, REFUSED],
            ),
            Patch(clock.read, failures=[TOOL_FAILURE]),
        ],
        reset=[as_listed],
    )

    def text(result: Result) -> str:
        given = result.return_value
        assert isinstance(given, CallToolResult)
        [block] = given.content
        assert isinstance(block, TextContent)
        return block.text

    happy = next(runs)
    assert text(happy) == "09:30"
    sent = [
        method(sending.args[1])
        for sending in happy.calls(to=httpx2.ASGITransport.handle_async_request)
    ]
    assert sent.count("tools/call") == (2 if mode in (WORKS_FIRST, STALE) else 1)
    if mode == STALE:
        first = sent.index("tools/call")
        assert sent[first + 1 :] == ["tools/list", "tools/call"]

    def raised(result: Result) -> bool:
        return isinstance(result.raised, MCPConnectionError)

    def failed_once_open(result: Result) -> bool:
        return any(
            name in ("tools/list", "tools/call") for name in failed_methods(result)
        )

    def the_call_raises_only_when_its_session_cannot_be_opened(result: Result):
        if raised(result):
            assert failed_methods(result)
            assert not failed_once_open(result)

    def a_request_that_fails_once_it_is_open_gives_the_failure(result: Result):
        if failed_once_open(result):
            assert result.raised is None
            assert result.return_value.is_error
            before, _, why = text(result).partition("Tool execution failed: ")
            assert not before, text(result)
            assert why, "the model is told what failed"

    def a_tool_that_failed_gives_the_failure(result: Result):
        if TOOL_FAILURE in result.failures():
            assert result.raised is None
            assert result.return_value.is_error
            assert "Error executing tool" in text(result), text(result)

    # When asking for the server's versions fails, the session may still open
    # on an older protocol, which has no way to say "still working".
    def any_other_call_gives_the_tools_answer(result: Result):
        if raised(result) or failed_once_open(result):
            return
        if TOOL_FAILURE in result.failures():
            return
        older = mode == WORKS_FIRST and bool(failed_methods(result))
        assert (text(result) == "09:30") != older

    check(
        runs,
        the_call_raises_only_when_its_session_cannot_be_opened,
        a_request_that_fails_once_it_is_open_gives_the_failure,
        a_tool_that_failed_gives_the_failure,
        any_other_call_gives_the_tools_answer,
        only_a_refused_credential_is_said_to_be_refused,
    )
