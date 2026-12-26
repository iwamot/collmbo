"""What a call to an MCP tool gives the model when one request in it fails.

The tools of a server Collmbo authenticates itself are loaded, and the
model's call to one is processed, as they are for a reply. The server is a
real MCP server running in the test's own process, reached over HTTP
through ASGI, so every request the client makes reaches it as it would over
the network. Each run fails exactly one of the requests, or the server's
clock its tool reads, at every position and in every way it can fail.

A server whose tools cannot be loaded gives no tools, and nothing raises.
Once the tools are loaded, the call raises only when its session cannot be
opened. Otherwise the model is answered exactly once: with the tool's
answer, or with the failure when the tool failed or a request after the
session opened did. This holds too for a tool that first answers that it is
still working, which has the call sent again.
"""

from __future__ import annotations

import asyncio
import json
from typing import NamedTuple

import httpx2
import pytest
from footfault import Boundary, Case, cases, check, only_when, raises
from litellm.types.utils import ChatCompletionMessageToolCall, Function
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.request_state import RequestStateSecurity
from mcp_types import InputRequiredResult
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


def serve(works_first: bool) -> Starlette:
    """A server with one tool, as an ASGI app; each runs only once."""
    server = MCPServer("clock", request_state_security=SEALED)

    @server.tool()
    def now(ctx: Context) -> str | InputRequiredResult:
        """Tell the time."""
        if works_first and not ctx.request_state:
            # It asks for nothing, so the client is to call again.
            return InputRequiredResult(request_state="working")
        return clock.read()

    return server.streamable_http_app(json_response=True, stateless_http=True)


# How a request fails: it cannot connect, the answer does not come in time,
# or the connection is cut while it comes.
ANY_REQUEST = [
    raises(lambda: httpx2.ConnectError("connection refused")),
    raises(lambda: httpx2.ReadTimeout("timed out")),
    raises(lambda: httpx2.RemoteProtocolError("peer closed connection")),
]
# How the tool fails on the server.
TOOL_FAILURE = raises(lambda: RuntimeError("the clock stopped"))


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
@pytest.mark.parametrize(
    "works_first", [False, True], ids=["answers at once", "works first"]
)
def test_one_failed_request_leaves_no_tools_or_one_answer_or_a_raise(
    works_first: bool, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(client_service, "STATE_ONLY_WAIT_SECONDS", 0)

    async def load_and_call() -> Outcome:
        app = serve(works_first)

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
            messages: list[dict] = []
            call = ChatCompletionMessageToolCall(
                id="call-1", function=Function(name=names[0], arguments="{}")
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

    def before() -> None:
        # Every run loads the tools afresh, and lists them again for the
        # call, so its requests line up with the first run's.
        monkeypatch.setattr(shared_tools_service, "_loaded", {})
        monkeypatch.setattr(
            client_service, "_LISTINGS", type(client_service._LISTINGS)()
        )

    boundaries = [
        Boundary(httpx2.AsyncClient, "send", failures=ANY_REQUEST),
        Boundary(clock, "read", failures=[TOOL_FAILURE]),
    ]
    runs = cases(lambda: asyncio.run(load_and_call()), boundaries, before=before)
    happy = next(runs)
    names, messages, raised = happy.result
    assert raised is None
    assert len(names) == 1
    assert [message["content"] for message in messages] == ["09:30"]
    sends = [
        (index, method(call.args[1]))
        for index, call in enumerate(happy.calls)
        if call.boundary.name == "send"
    ]
    # The tools are loaded in a session of their own, then the call opens
    # another, lists the tools in it, and calls the tool: once more when it
    # was told the tool is still working.
    calls_at = [index for index, sent in sends if sent == "tools/call"]
    assert len(calls_at) == (2 if works_first else 1)
    # Nothing is sent once the answer has come, so no request fails with the
    # answer in hand.
    assert sends[-1][0] == calls_at[-1]
    second_session = max(
        index for index, sent in sends if sent in ("initialize", "server/discover")
    )

    def failed_at(case: Case[Outcome]) -> int:
        assert case.failed_at is not None
        return case.failed_at

    def listing_failed(case: Case[Outcome]) -> bool:
        return failed_at(case) < second_session and not case.result.names

    def session_opened(case: Case[Outcome]) -> bool:
        return not listing_failed(case) and failed_at(case) != second_session

    def answer(case: Case[Outcome]) -> str:
        messages = case.result.messages
        assert len(messages) == 1, messages
        return messages[0]["content"]

    # The listing failed: the server gives no tools for now.
    def a_server_whose_tools_cannot_be_loaded_adds_nothing_and_nothing_raises(
        case: Case[Outcome],
    ):
        only_when(listing_failed(case))
        assert case.result.messages == [] and case.result.raised is None

    def only_a_failed_listing_leaves_no_tools(case: Case[Outcome]):
        only_when(not listing_failed(case))
        assert case.result.names

    def the_call_raises_only_when_its_session_cannot_be_opened(case: Case[Outcome]):
        only_when(not listing_failed(case))
        opening = failed_at(case) == second_session
        assert (case.result.raised is not None) == opening

    def once_its_session_opened_the_model_is_answered_exactly_once(
        case: Case[Outcome],
    ):
        only_when(session_opened(case))
        assert len(case.result.messages) == 1, case.result.messages

    def a_tool_that_failed_answers_with_the_failure(case: Case[Outcome]):
        only_when(session_opened(case))
        only_when(case.failure is TOOL_FAILURE)
        content = answer(case)
        assert "Error executing tool" in content, content

    # Every request that can fail does so before the answer comes. The client
    # keeps an answer it has when closing the session fails (`call_tool`),
    # which no run here reaches: a request that came to fail there would
    # break this promise, and that case would need a promise of its own.
    def a_request_that_failed_answers_with_the_failure(case: Case[Outcome]):
        only_when(session_opened(case))
        only_when(case.failure is not TOOL_FAILURE)
        content = answer(case)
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
