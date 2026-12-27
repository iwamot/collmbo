"""What a call to an MCP tool gives the model when one request in it fails.

The tools of a server Collmbo authenticates itself are loaded, and the
model's call to one is processed, as they are for a reply. The server is a
real MCP server running in the test's own process, reached over HTTP
through ASGI, so every request the client makes reaches it as it would over
the network. Each run fails one of the requests, at every position and in
every way it can fail, or that one and every later one, or the server's
clock its tool reads.

A server whose tools cannot be loaded gives no tools, and nothing raises.
Once the tools are loaded, the call raises only when its session cannot be
opened. Otherwise the model is answered exactly once: with the tool's
answer, or with the failure when the tool failed or a request after the
session opened did. This holds too for a tool that first answers that it is
still working, which has the call sent again, and for a tool whose
arguments the server came to route by after its tools were loaded: the call
is refused for the headers it lacks, the tools are listed again, and the
call is sent again.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Annotated, NamedTuple

import httpx2
import pytest
from footfault import Failure, Patch, Result, check, run
from litellm.types.utils import ChatCompletionMessageToolCall, Function
from mcp.server.caching import CacheHint
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.request_state import RequestStateSecurity
from mcp_types import InputRequiredResult
from pydantic import Field
from starlette.applications import Starlette

from app.mcp import client_service, config_service, shared_tools_service
from app.mcp.config_logic import normalize_mcp_config
from app.tools_service import process_tool_calls

# A server's own address, which its guard against DNS rebinding accepts.
URL = "http://127.0.0.1:8000/mcp"


class Clock:
    """What the server's tool reads the time from."""

    def read(self) -> str:
        return "09:30"


clock = Clock()


SEALED = RequestStateSecurity(keys=[b"k" * 32])


AT_ONCE = "answers at once"
WORKS_FIRST = "works first"
STALE = "refused for a stale listing"


def serve(mode: str) -> tuple[Starlette, Callable[[], None]]:
    """
    A server with one tool, as an ASGI app; each runs only once.

    It comes with what the server changes once its tools are loaded.
    """
    if mode == STALE:
        return serve_rerouted()
    server = MCPServer("clock", request_state_security=SEALED)

    @server.tool()
    def now(ctx: Context) -> str | InputRequiredResult:
        """Tell the time."""
        if mode == WORKS_FIRST and not ctx.request_state:
            # It asks for nothing, so the client is to call again.
            return InputRequiredResult(request_state="working")
        return clock.read()

    app = server.streamable_http_app(json_response=True, stateless_http=True)
    return app, lambda: None


def serve_rerouted() -> tuple[Starlette, Callable[[], None]]:
    """A server that comes to route calls by the tool's one argument."""
    # The listing is kept, so the call is made with the one loaded.
    kept = CacheHint(ttl_ms=600_000)
    server = MCPServer("clock", cache_hints={"tools/list": kept})

    def now(zone: str) -> str:
        """Tell the time."""
        return clock.read()

    def now_routed(
        zone: Annotated[str, Field(json_schema_extra={"x-mcp-header": "Zone"})],
    ) -> str:
        """Tell the time."""
        return clock.read()

    def reroute() -> None:
        server.remove_tool("now")
        server.add_tool(now_routed, name="now")

    server.add_tool(now)
    app = server.streamable_http_app(json_response=True, stateless_http=True)
    return app, reroute


# How a request fails: it cannot connect, the answer does not come in time,
# or the connection is cut while it comes.
ANY_REQUEST = [
    Failure(httpx2.ConnectError("connection refused")),
    Failure(httpx2.ReadTimeout("timed out")),
    Failure(httpx2.RemoteProtocolError("peer closed connection")),
]
# How the tool fails on the server.
TOOL_FAILURE = Failure(RuntimeError("the clock stopped"))


def method(request: object) -> str | None:
    """Name the JSON-RPC method a request sends, if it sends one."""
    content = getattr(request, "content", b"")
    try:
        body = json.loads(content)
    except ValueError:
        return None
    return body.get("method") if isinstance(body, dict) else None


class Outcome(NamedTuple):
    """The tools loaded, the messages the call added, and what it raised."""

    names: list[str]
    messages: list[dict]
    raised: BaseException | None


async def no_pause(*_: object) -> None:
    raise AssertionError("the tool never asks for input")


@pytest.fixture
def one_server(monkeypatch: pytest.MonkeyPatch) -> None:
    config = {"servers": [{"name": "clock", "url": URL, "auth_type": "none"}]}
    monkeypatch.setattr(config_service, "mcp_config", normalize_mcp_config(config))


@pytest.mark.usefixtures("one_server")
@pytest.mark.parametrize("mode", [AT_ONCE, WORKS_FIRST, STALE])
def test_one_failed_request_leaves_no_tools_or_one_answer_or_a_raise(
    mode: str, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(client_service, "STATE_ONLY_WAIT_SECONDS", 0)

    async def load_and_call() -> Outcome:
        app, change = serve(mode)

        def local_client(
            headers: dict[str, str] | None = None, **_: object
        ) -> httpx2.AsyncClient:
            # Its requests reach the server in this process.
            return httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), headers=headers
            )

        monkeypatch.setattr(client_service, "create_mcp_http_client", local_client)
        async with app.router.lifespan_context(app):
            await shared_tools_service.load_shared_mcp_tools()
            names = [
                tool["function"]["name"]
                for tool in shared_tools_service.get_shared_mcp_tools()
            ]
            if not names:
                return Outcome(names, [], None)
            change()
            messages: list[dict] = []
            arguments = '{"zone": "JST"}' if mode == STALE else "{}"
            call = ChatCompletionMessageToolCall(
                id="call-1", function=Function(name=names[0], arguments=arguments)
            )
            try:
                async for _ in process_tool_calls(
                    tool_calls=[call],
                    messages=messages,
                    turn_start=0,
                    tool_names=frozenset(names),
                    rejections=[],
                    pause=no_pause,
                ):
                    pass
            except client_service.MCPConnectionError as error:
                return Outcome(names, messages, error)
            return Outcome(names, messages, None)

    def forget_the_tools() -> None:
        # Every run loads the tools afresh, and lists them again for the
        # call, so its requests line up with the first run's.
        monkeypatch.setattr(shared_tools_service, "_loaded", {})
        monkeypatch.setattr(
            client_service, "_LISTINGS", type(client_service._LISTINGS)()
        )

    patches = [
        Patch(httpx2.AsyncClient.send, failures=ANY_REQUEST),
        Patch(clock.read, failures=[TOOL_FAILURE]),
    ]
    runs = run(load_and_call, patches, reset=[forget_the_tools])
    happy = next(runs)
    names, messages, raised = happy.return_value
    assert raised is None
    assert len(names) == 1
    assert [message["content"] for message in messages] == ["09:30"]
    sends = [
        (index, method(call.args[1]))
        for index, call in enumerate(happy.calls())
        if call.function == httpx2.AsyncClient.send
    ]
    # The tools are loaded in a session of their own, then the call opens
    # another, lists the tools in it, and calls the tool: once more when it
    # was told the tool is still working, or when the call was refused and
    # the tools were listed again.
    calls_at = [index for index, sent in sends if sent == "tools/call"]
    assert len(calls_at) == (1 if mode == AT_ONCE else 2)
    if mode == STALE:
        relisted = [sent for index, sent in sends if index > calls_at[0]]
        assert relisted == ["tools/list", "tools/call"]
    # Nothing is sent once the answer has come, so no request fails with the
    # answer in hand.
    assert sends[-1][0] == calls_at[-1]
    second_session = max(
        index for index, sent in sends if sent in ("initialize", "server/discover")
    )

    def failed_at(result: Result[Outcome]) -> int:
        return next(i for i, call in enumerate(result.calls()) if call.failure)

    def listing_failed(result: Result[Outcome]) -> bool:
        return failed_at(result) < second_session and not result.return_value.names

    def session_opened(result: Result[Outcome]) -> bool:
        return not listing_failed(result) and failed_at(result) != second_session

    def answer(result: Result[Outcome]) -> str:
        messages = result.return_value.messages
        assert len(messages) == 1, messages
        return messages[0]["content"]

    # The listing failed: the server gives no tools for now.
    def a_server_whose_tools_cannot_be_loaded_adds_nothing_and_nothing_raises(
        result: Result[Outcome],
    ):
        if listing_failed(result):
            assert (
                result.return_value.messages == []
                and result.return_value.raised is None
            )

    def only_a_failed_listing_leaves_no_tools(result: Result[Outcome]):
        if not listing_failed(result):
            assert result.return_value.names

    def the_call_raises_only_when_its_session_cannot_be_opened(result: Result[Outcome]):
        if not listing_failed(result):
            opening = failed_at(result) == second_session
            assert (result.return_value.raised is not None) == opening

    def once_its_session_opened_the_model_is_answered_exactly_once(
        result: Result[Outcome],
    ):
        if session_opened(result):
            assert len(result.return_value.messages) == 1, result.return_value.messages

    def a_tool_that_failed_answers_with_the_failure(result: Result[Outcome]):
        if session_opened(result) and TOOL_FAILURE in result.failures():
            content = answer(result)
            assert "Error executing tool" in content, content

    # Every request that can fail does so before the answer comes. The client
    # keeps an answer it has when closing the session fails (`call_tool`),
    # which no run here reaches: a request that came to fail there would
    # break this promise, and that case would need a promise of its own.
    def a_request_that_failed_answers_with_the_failure(result: Result[Outcome]):
        if session_opened(result) and TOOL_FAILURE not in result.failures():
            content = answer(result)
            assert "Tool execution failed" in content, content

    check(
        runs,
        a_server_whose_tools_cannot_be_loaded_adds_nothing_and_nothing_raises,
        only_a_failed_listing_leaves_no_tools,
        the_call_raises_only_when_its_session_cannot_be_opened,
        once_its_session_opened_the_model_is_answered_exactly_once,
        a_tool_that_failed_answers_with_the_failure,
        a_request_that_failed_answers_with_the_failure,
    )
