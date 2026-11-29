"""
Service functions shared by the MCP clients that collmbo opens.

Each call opens its own session over streamable HTTP and closes it when done.
A server that cannot be reached, or that refuses the session (an expired OAuth
token, say), raises `MCPConnectionError`. A tool call that fails once the
session is open comes back as an error result instead, so the model sees what
went wrong and the reply goes on.
"""

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from mcp import ClientSession
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from mcp.types import CallToolResult, PaginatedRequestParams, TextContent, Tool

logger = logging.getLogger(__name__)


class MCPConnectionError(Exception):
    """Opening a session with an MCP server failed."""


@asynccontextmanager
async def _open_session(
    url: str, headers: dict[str, str] | None
) -> AsyncGenerator[ClientSession]:
    """
    Open and initialize a session with an MCP server.

    Args:
        url (str): The MCP server URL.
        headers (Optional[dict[str, str]]): Headers to send, or None.

    Yields:
        ClientSession: The initialized session.
    """
    async with (
        create_mcp_http_client(headers=headers) as http_client,
        streamable_http_client(url, http_client=http_client) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        yield session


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
) -> CallToolResult:
    """
    Call a tool on an MCP server.

    Args:
        url (str): The MCP server URL.
        headers (Optional[dict[str, str]]): Headers to send, or None.
        name (str): The tool's name on the server.
        arguments (dict): The arguments to pass to the tool.

    Returns:
        CallToolResult: The tool's result, or an error result when the call
            failed once the session was open.

    Raises:
        MCPConnectionError: If the session could not be opened.
    """
    result: CallToolResult | None = None
    try:
        async with _open_session(url, headers) as session:
            try:
                result = await session.call_tool(name, arguments)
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
