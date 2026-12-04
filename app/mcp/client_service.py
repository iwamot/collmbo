"""
Service functions shared by the MCP clients that collmbo opens.

Each call opens its own session over streamable HTTP and closes it when done.
A server that cannot be reached, or that refuses the session (an expired OAuth
token, say), raises `MCPConnectionError`. A tool call that fails once the
session is open comes back as an error result instead, so the model sees what
went wrong and the reply goes on.

Collmbo answers a server's elicitations: a tool call can come back as a
request for the user's input (`InputRequiredResult`), which Collmbo asks in
Slack and sends back with the call again. A server on a protocol older than
2026-07-28 asks in the middle of the call instead, which cannot wait for a
person, so that is refused.
"""

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import anyio
from mcp import ClientSession
from mcp.client import Client, ClientRequestContext
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from mcp.types import (
    INVALID_REQUEST,
    CallToolResult,
    ElicitRequestParams,
    ElicitResult,
    ErrorData,
    InputRequiredResult,
    InputResponses,
    PaginatedRequestParams,
    TextContent,
    Tool,
)

logger = logging.getLogger(__name__)

# A server can ask to be called again with nothing but its state, to finish
# work it has started. Collmbo does so after a short wait, this many times.
STATE_ONLY_ROUNDS = 10
STATE_ONLY_WAIT_SECONDS = 0.25


class MCPConnectionError(Exception):
    """Opening a session with an MCP server failed."""


async def _refuse_elicitation(
    context: ClientRequestContext, params: ElicitRequestParams
) -> ElicitResult | ErrorData:
    # Declaring an elicitation callback is what tells servers Collmbo takes
    # elicitations; it is only called by a server that asks mid-call.
    return ErrorData(
        code=INVALID_REQUEST,
        message="Collmbo asks for input only between calls (protocol 2026-07-28)",
    )


@asynccontextmanager
async def _open_session(
    url: str, headers: dict[str, str] | None
) -> AsyncGenerator[ClientSession]:
    """
    Open a session with an MCP server, on the newest protocol it speaks.

    A server on protocol 2026-07-28 or later is asked for its versions
    (`server/discover`); any other gets the older handshake (`initialize`).

    Args:
        url (str): The MCP server URL.
        headers (Optional[dict[str, str]]): Headers to send, or None.

    Yields:
        ClientSession: The session, ready for requests.
    """
    async with (
        create_mcp_http_client(headers=headers) as http_client,
        Client(
            streamable_http_client(url, http_client=http_client),
            mode="auto",
            elicitation_callback=_refuse_elicitation,
        ) as client,
    ):
        yield client.session


async def list_all_tools(url: str, headers: dict[str, str] | None) -> list[Tool]:
    """
    List every tool an MCP server exposes, following its pagination.

    A server may split tools/list into pages; reading only the first page would
    drop the rest without any error.

    Args:
        url (str): The MCP server URL.
        headers (Optional[dict[str, str]]): Headers to send, or None.

    Returns:
        list[Tool]: The tools from all pages, in the server's order.

    Raises:
        MCPConnectionError: If the tools could not be listed.
    """
    try:
        async with _open_session(url, headers) as session:
            tools: list[Tool] = []
            cursor: str | None = None
            while True:
                page = await session.list_tools(
                    params=PaginatedRequestParams(cursor=cursor)
                )
                tools.extend(page.tools)
                cursor = page.next_cursor
                if cursor is None:
                    return tools
    except Exception as err:
        raise MCPConnectionError(f"Could not list the tools of {url}") from err


async def call_tool(
    *,
    url: str,
    headers: dict[str, str] | None,
    name: str,
    arguments: dict,
    input_responses: InputResponses | None = None,
    request_state: str | None = None,
) -> CallToolResult | InputRequiredResult:
    """
    Call a tool on an MCP server.

    Args:
        url (str): The MCP server URL.
        headers (Optional[dict[str, str]]): Headers to send, or None.
        name (str): The tool's name on the server.
        arguments (dict): The arguments to pass to the tool.
        input_responses (InputResponses | None): The answers to the input
            the server asked for when this call was made before.
        request_state (str | None): The state the server returned with that
            request, sent back as it was.

    Returns:
        CallToolResult | InputRequiredResult: The tool's result, an error
            result when the call failed once the session was open, or the
            server's request for the user's input.

    Raises:
        MCPConnectionError: If the session could not be opened.
    """
    result: CallToolResult | InputRequiredResult | None = None
    try:
        async with _open_session(url, headers) as session:
            try:
                result = await session.call_tool(
                    name,
                    arguments,
                    input_responses=input_responses,
                    request_state=request_state,
                    allow_input_required=True,
                )
                for _ in range(STATE_ONLY_ROUNDS):
                    if (
                        not isinstance(result, InputRequiredResult)
                        or result.input_requests
                    ):
                        break
                    await anyio.sleep(STATE_ONLY_WAIT_SECONDS)
                    result = await session.call_tool(
                        name,
                        arguments,
                        request_state=result.request_state,
                        allow_input_required=True,
                    )
            except Exception as err:
                logger.warning("MCP tool %s failed", name, exc_info=True)
                result = CallToolResult(
                    content=[
                        TextContent(type="text", text=f"Tool execution failed: {err}")
                    ],
                    is_error=True,
                )
            return result
    except Exception as err:
        if result is None:
            raise MCPConnectionError(f"Could not connect to {url}") from err
        # The result is in hand; failing to close the session cleanly does not
        # change it.
        logger.debug("Failed to close the MCP session", exc_info=True)
        return result
