"""
Service functions for shared MCP tools integration.
"""

import asyncio
import logging
import os

from cobito import FileOutput
from mcp.types import InputRequiredResult, InputResponses

from app.mcp.client_service import call_tool, list_all_tools
from app.mcp.config_logic import build_bearer_headers
from app.mcp.config_service import get_bearer_servers, get_no_auth_servers
from app.mcp.tools_logic import render_tool_result, transform_mcp_spec_to_classic_tool

logger = logging.getLogger(__name__)

REFRESH_INTERVAL_SECONDS = 3600

shared_mcp_tools: list[dict] = []


async def _load_server_tools(
    *,
    url: str,
    headers: dict[str, str] | None,
    auth_type: str,
    server_index: int,
) -> list[dict]:
    """
    Load and transform the tools exposed by a single MCP server.

    Args:
        url (str): The MCP server URL.
        headers (Optional[dict[str, str]]): Headers to send, or None.
        auth_type (str): The auth type to encode into tool names.
        server_index (int): The server index within its auth-type group.

    Returns:
        list[dict]: Tools in classic format.
    """
    return [
        transform_mcp_spec_to_classic_tool(
            mcp_spec=tool,
            auth_type=auth_type,
            server_index=server_index,
        )
        for tool in await list_all_tools(url, headers)
    ]


async def load_shared_mcp_tools() -> None:
    """
    Loads tools from servers Collmbo authenticates itself (none and bearer)
    and updates the cache.
    """
    global shared_mcp_tools
    result: list[dict] = []
    for idx, server in enumerate(get_no_auth_servers()):
        url = server["url"]
        try:
            result.extend(
                await _load_server_tools(
                    url=url, headers=None, auth_type="none", server_index=idx
                )
            )
        except Exception:
            logger.warning("Failed to load MCP tools from %s", url, exc_info=True)
    for idx, server in enumerate(get_bearer_servers()):
        url = server["url"]
        headers = build_bearer_headers(server, os.environ)
        if headers is None:
            logger.warning(
                "Skipping bearer MCP server %s: token env var %r is not set",
                server.get("name"),
                server.get("token_env"),
            )
            continue
        try:
            result.extend(
                await _load_server_tools(
                    url=url, headers=headers, auth_type="bearer", server_index=idx
                )
            )
        except Exception:
            logger.warning("Failed to load MCP tools from %s", url, exc_info=True)
    shared_mcp_tools = result


def get_shared_mcp_tools() -> list[dict]:
    """
    Get the cached list of shared MCP tools.

    Returns:
        list[dict]: Cached shared MCP tools in classic format.
    """
    return shared_mcp_tools


async def start_shared_mcp_tools_refresh_loop() -> asyncio.Task[None]:
    """
    Load the shared MCP tools, then keep refreshing them in the background.

    Returns:
        asyncio.Task[None]: The refresh loop, for the caller to cancel on
            shutdown.
    """
    await load_shared_mcp_tools()

    async def refresh_loop() -> None:
        while True:
            await asyncio.sleep(REFRESH_INTERVAL_SECONDS)
            await load_shared_mcp_tools()
            logger.info(f"Shared MCP tools refreshed: {len(shared_mcp_tools)} tools")

    return asyncio.create_task(refresh_loop(), name="shared-mcp-tools-refresh")


async def process_shared_mcp_tool_call(
    *,
    server_url: str,
    tool_name: str,
    arguments: dict,
    upload_files: bool,
    headers: dict[str, str] | None = None,
    input_responses: InputResponses | None = None,
    request_state: str | None = None,
) -> tuple[str, list[FileOutput]] | InputRequiredResult:
    """
    Processes a shared MCP tool call.

    Args:
        server_url (str): The URL of the MCP server.
        tool_name (str): The name of the tool to call.
        arguments (dict): The arguments to pass to the function.
        upload_files (bool): Whether the server's files go to the thread.
        headers (Optional[dict[str, str]]): Headers to send (e.g. a bearer
            Authorization header), or None for no-auth servers.
        input_responses (InputResponses | None): The answers to the input
            the server asked for when the call was made before.
        request_state (str | None): The state the server returned with it.

    Returns:
        tuple[str, list[FileOutput]] | InputRequiredResult: The response for
            the model and the files for the thread, or the server's request
            for the user's input.
    """
    result = await call_tool(
        url=server_url,
        headers=headers,
        name=tool_name,
        arguments=arguments,
        input_responses=input_responses,
        request_state=request_state,
    )
    if isinstance(result, InputRequiredResult):
        return result
    return render_tool_result(result, upload_files=upload_files)
