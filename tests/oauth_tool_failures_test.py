"""What a call to a tool of a server each person signs in to leaves when one
request in it fails.

A person has signed in to the server, and its tools were listed with their
token. The model's call to one of them is processed as it is for a reply.
The server is a real MCP server running in the test's own process, reached
over HTTP through ASGI. Each run fails one of the call's requests where it
reaches the server, at every position and in every way it can fail, the
server refusing the token among them, and then each request that failure
brings about.

When the server refuses the token while the call opens its session, the
call ends the person's session and raises the error that asks them to sign
in again. A session that cannot be opened otherwise raises as it does for
any server, and one that opened answers the model exactly once; either way
the person's session, and its tools, are left as they were.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import NamedTuple

import httpx2
import pytest
from footfault import Failure, Patch, Result, check, run
from litellm.types.utils import ChatCompletionMessageToolCall, Function
from mcp.server.mcpserver import MCPServer
from starlette.applications import Starlette

from app.mcp import client_service, config_service, oauth_tools_service
from app.mcp.client_service import MCPConnectionError
from app.mcp.config_logic import normalize_mcp_config
from app.tools_logic import UserFacingError
from app.tools_service import process_tool_calls

# A server's own address, which its guard against DNS rebinding accepts.
URL = "http://127.0.0.1:8000/mcp"
PERSON = "U0AAA0001"
SERVER = "desk"
# The person's token, which the server takes as it comes.
ACCESS = "ya29.person"


def serve() -> Starlette:
    """A server with one tool, as an ASGI app; each runs only once."""
    server = MCPServer(SERVER)

    @server.tool()
    def now() -> str:
        """Tell the time."""
        return "09:30"

    return server.streamable_http_app(json_response=True, stateless_http=True)


# How a request fails: it cannot connect, the answer does not come in time,
# or the connection is cut while it comes.
ANY_REQUEST = [
    Failure(httpx2.ConnectError("connection refused")),
    Failure(httpx2.ReadTimeout("timed out")),
    Failure(httpx2.RemoteProtocolError("peer closed connection")),
]
# The server refusing the token, as it does once the token expired or was
# revoked.
REFUSED = Failure(httpx2.Response(401), label="401")


class Outcome(NamedTuple):
    """The messages the call added, the session it left, and what it raised."""

    messages: list[dict]
    session: dict
    raised: UserFacingError | MCPConnectionError | None


@pytest.fixture
def signed_in(monkeypatch: pytest.MonkeyPatch) -> list[Starlette]:
    """The person signed in to the server, its tools listed with their token."""
    config = {"servers": [{"name": SERVER, "url": URL, "auth_type": "user_federation"}]}
    monkeypatch.setattr(config_service, "mcp_config", normalize_mcp_config(config))
    monkeypatch.setattr(oauth_tools_service, "user_oauth_sessions", {})
    monkeypatch.setattr(client_service, "_LISTINGS", type(client_service._LISTINGS)())
    servers: list[Starlette] = []

    def local_client(
        headers: dict[str, str] | None = None, **_: object
    ) -> httpx2.AsyncClient:
        # Its requests reach the latest server, in this process.
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=servers[-1]), headers=headers
        )

    monkeypatch.setattr(client_service, "create_mcp_http_client", local_client)

    async def sign_in() -> None:
        oauth_tools_service.set_user_oauth_session(
            PERSON, SERVER, ACCESS, int(time.time()) + 3600
        )
        await oauth_tools_service.fetch_mcp_oauth_tools(
            user_id=PERSON, server_name=SERVER, server_url=URL, token=ACCESS
        )

    asyncio.run(on_a_server(servers, sign_in))
    return servers


async def on_a_server[T](
    servers: list[Starlette], run: Callable[[], Awaitable[T]]
) -> T:
    """Run with a server of its own: a server's sessions run only once."""
    servers.append(serve())
    async with servers[-1].router.lifespan_context(servers[-1]):
        return await run()


def test_only_a_refused_token_ends_the_session(signed_in: list[Starlette]):
    signed_in_session = dict(
        oauth_tools_service.get_user_oauth_session_for_server(PERSON, SERVER)
    )
    [tool] = signed_in_session["tools"]

    async def call() -> Outcome:
        messages: list[dict] = []
        raised = None
        tool_call = ChatCompletionMessageToolCall(
            id="call-1",
            function=Function(name=tool["function"]["name"], arguments="{}"),
        )
        try:
            async for _ in process_tool_calls(
                tool_calls=[tool_call],
                messages=messages,
                turn_start=0,
                tool_names=frozenset([tool["function"]["name"]]),
                rejections=[],
                pause=no_pause,
                user_id=PERSON,
            ):
                pass
        except (UserFacingError, MCPConnectionError) as error:
            raised = error
        return Outcome(
            messages,
            dict(oauth_tools_service.get_user_oauth_session_for_server(PERSON, SERVER)),
            raised,
        )

    def signed_in_again() -> None:
        oauth_tools_service.user_oauth_sessions[PERSON] = {
            SERVER: dict(signed_in_session)
        }

    runs = run(
        lambda: asyncio.run(on_a_server(signed_in, call)),
        [
            # Failed where they reach the server, the requests still pass
            # through the client's event hooks, as they do over the network.
            Patch(
                httpx2.ASGITransport.handle_async_request,
                failures=[*ANY_REQUEST, REFUSED],
            )
        ],
        reset=[signed_in_again],
    )
    happy = next(runs)
    assert [m["content"] for m in happy.return_value.messages] == ["09:30"]
    assert happy.return_value.session == signed_in_session
    assert happy.return_value.raised is None

    def asks_to_sign_in_again(result: Result[Outcome]) -> bool:
        return isinstance(result.return_value.raised, UserFacingError)

    def a_call_that_asks_to_sign_in_again_has_ended_the_session(
        result: Result[Outcome],
    ):
        if asks_to_sign_in_again(result):
            assert result.return_value.session == {}

    # Refused while opening, after a fallback that was refused too when the
    # first request was.
    def only_a_refused_token_asks_to_sign_in_again(result: Result[Outcome]):
        if asks_to_sign_in_again(result):
            assert all(call.failure is REFUSED for call in result.failed_calls())

    def any_other_failure_leaves_the_session_as_it_was(result: Result[Outcome]):
        if not asks_to_sign_in_again(result):
            assert result.return_value.session == signed_in_session

    def a_session_that_opened_answers_the_model_exactly_once(result: Result[Outcome]):
        if not asks_to_sign_in_again(result) and result.return_value.raised is None:
            assert len(result.return_value.messages) == 1, result.return_value.messages

    def a_session_that_could_not_be_opened_answers_nothing(result: Result[Outcome]):
        if not asks_to_sign_in_again(result) and result.return_value.raised is not None:
            assert result.return_value.messages == []

    check(
        runs,
        a_call_that_asks_to_sign_in_again_has_ended_the_session,
        only_a_refused_token_asks_to_sign_in_again,
        any_other_failure_leaves_the_session_as_it_was,
        a_session_that_opened_answers_the_model_exactly_once,
        a_session_that_could_not_be_opened_answers_nothing,
    )


async def no_pause(*_: object) -> None:
    raise AssertionError("the tool never asks for input")
