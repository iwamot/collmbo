"""
The loading and the calls of the tools of the MCP servers everyone shares.
"""

import asyncio
import logging
import os
import time

from cobito import FileOutput
from mcp.types import InputRequiredResult, InputResponses

from app.attempt import attempt
from app.mcp.cache_logic import SHORTEST_LISTING_SECONDS, cache_partition
from app.mcp.client_logic import MCPAuthorizationError, failed_call_result
from app.mcp.client_service import call_tool, list_all_tools
from app.mcp.config_service import get_bearer_servers, get_no_auth_servers
from app.mcp.oauth_calls_service import refresh_oauth_mcp_tools
from app.mcp.shared_tools_logic import (
    LoadedTools,
    ServerKey,
    ServerToLoad,
    ServerWithoutToken,
    list_loaded_tools,
    loaded_tools,
    servers_to_load,
)
from app.mcp.tools_logic import render_call_result

logger = logging.getLogger(__name__)

# How often the listings are checked for one that has gone stale. Only a
# stale one is fetched again, each on its own server's schedule.
REFRESH_CHECK_SECONDS = SHORTEST_LISTING_SECONDS

# What each server gave, by auth type and server index.
_loaded: dict[ServerKey, LoadedTools] = {}


def get_shared_mcp_tools() -> list[dict]:
    """
    Get the loaded shared MCP tools: the no-auth servers' first, then the
    bearer servers', each in configuration order.

    Returns:
        list[dict]: Shared MCP tools in classic format.
    """
    return list_loaded_tools(_loaded)


async def load_server(due: ServerToLoad | ServerWithoutToken, *, now: float) -> None:
    """
    Load the tools of one server Collmbo authenticates itself.

    A server that cannot be listed contributes no tools.
    """
    if isinstance(due, ServerWithoutToken):
        logger.warning(
            "Skipping bearer MCP server %s: its token env var is not set",
            due.server["name"],
        )
        _loaded[due.key] = loaded_tools(due, None, now=now)
        return
    url = due.server["url"]
    headers = due.headers
    listing = await attempt(
        lambda: list_all_tools(
            url, headers, cache_partition(due.key[0], due.server["name"], None)
        ),
        failure=f"Failed to load MCP tools from {url}",
    )
    given = None if isinstance(listing, Exception) else listing
    _loaded[due.key] = loaded_tools(due, given, now=now)


async def load_shared_mcp_tools() -> None:
    """
    Load the tools of the servers Collmbo authenticates itself (none and
    bearer) whose listings have gone stale, or were never loaded.
    """
    now = time.monotonic()
    for due in servers_to_load(
        no_auth_servers=get_no_auth_servers(),
        bearer_servers=get_bearer_servers(),
        loaded=_loaded,
        now=now,
        env=os.environ,
    ):
        await load_server(due, now=now)


async def start_shared_mcp_tools_refresh_loop() -> asyncio.Task[None]:
    """
    Load the MCP tools, then keep them fresh in the background.

    Each check fetches only the listings that have gone stale: the shared
    servers', and those of every user's live OAuth session.

    Returns:
        asyncio.Task[None]: The refresh loop, for the caller to cancel on
            shutdown.
    """
    await load_shared_mcp_tools()

    async def refresh_loop() -> None:
        while True:
            await asyncio.sleep(REFRESH_CHECK_SECONDS)
            await load_shared_mcp_tools()
            await refresh_oauth_mcp_tools()

    return asyncio.create_task(refresh_loop(), name="shared-mcp-tools-refresh")


async def process_shared_mcp_tool_call(
    *,
    server_url: str,
    tool_name: str,
    arguments: dict,
    upload_files: bool,
    partition: str,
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
        partition (str): The credential the headers carry.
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
    try:
        result = await call_tool(
            url=server_url,
            headers=headers,
            partition=partition,
            name=tool_name,
            arguments=arguments,
            input_responses=input_responses,
            request_state=request_state,
        )
    except MCPAuthorizationError as err:
        # The credential is Collmbo's own, so nobody in the thread can do
        # anything about its refusal: the model is told of it as of any other
        # failure.
        logger.warning("MCP tool %s failed", tool_name, exc_info=True)
        result = failed_call_result(err)
    return render_call_result(result, upload_files=upload_files)
