"""
Service functions for shared MCP tools integration.
"""

import asyncio
import logging
import os
import time
from dataclasses import dataclass

from cobito import FileOutput
from mcp.types import InputRequiredResult, InputResponses

from app.mcp.cache_logic import (
    SHORTEST_LISTING_SECONDS,
    UNHINTED_LISTING_SECONDS,
    cache_partition,
)
from app.mcp.client_service import call_tool, list_all_tools
from app.mcp.config_logic import SharedServer, build_bearer_headers
from app.mcp.config_service import get_bearer_servers, get_no_auth_servers
from app.mcp.oauth_tools_service import refresh_oauth_mcp_tools
from app.mcp.tools_logic import render_tool_result, transform_mcp_spec_to_classic_tool

logger = logging.getLogger(__name__)

# How often the listings are checked for one that has gone stale. Only a
# stale one is fetched again, each on its own server's schedule.
REFRESH_CHECK_SECONDS = SHORTEST_LISTING_SECONDS


@dataclass(frozen=True)
class _Loaded:
    """A server's tools in classic format, and when to fetch them again."""

    tools: list[dict]
    due_at: float


# By auth type and server index.
_loaded: dict[tuple[str, int], _Loaded] = {}


async def _load_server(
    *,
    auth_type: str,
    server_index: int,
    server: SharedServer,
    headers: dict[str, str] | None,
    now: float,
) -> _Loaded:
    """
    Load the tools of one server Collmbo authenticates itself.

    A server that cannot be listed contributes no tools, and is tried again
    at the next check.
    """
    url = server["url"]
    partition = cache_partition(auth_type, server["name"], None)
    try:
        listing = await list_all_tools(url, headers, partition)
    except Exception:
        logger.warning("Failed to load MCP tools from %s", url, exc_info=True)
        return _Loaded([], now + SHORTEST_LISTING_SECONDS)
    tools = [
        transform_mcp_spec_to_classic_tool(
            mcp_spec=tool, auth_type=auth_type, server_index=server_index
        )
        for tool in listing.tools
    ]
    return _Loaded(tools, now + listing.lifetime_seconds)


async def load_shared_mcp_tools() -> None:
    """
    Load the tools of the servers Collmbo authenticates itself (none and
    bearer) whose listings have gone stale, or were never loaded.
    """
    now = time.monotonic()
    servers: list[tuple[str, int, SharedServer]] = [
        *(("none", i, s) for i, s in enumerate(get_no_auth_servers())),
        *(("bearer", i, s) for i, s in enumerate(get_bearer_servers())),
    ]
    for auth_type, idx, server in servers:
        key = (auth_type, idx)
        loaded = _loaded.get(key)
        if loaded is not None and loaded.due_at > now:
            continue
        headers = None
        if auth_type == "bearer":
            headers = build_bearer_headers(get_bearer_servers()[idx], os.environ)
            if headers is None:
                logger.warning(
                    "Skipping bearer MCP server %s: its token env var is not set",
                    server["name"],
                )
                _loaded[key] = _Loaded([], now + UNHINTED_LISTING_SECONDS)
                continue
        _loaded[key] = await _load_server(
            auth_type=auth_type,
            server_index=idx,
            server=server,
            headers=headers,
            now=now,
        )


def get_shared_mcp_tools() -> list[dict]:
    """
    Get the loaded shared MCP tools: the no-auth servers' first, then the
    bearer servers', each in configuration order.

    Returns:
        list[dict]: Shared MCP tools in classic format.
    """
    order = {"none": 0, "bearer": 1}
    return [
        tool
        for _, loaded in sorted(
            _loaded.items(), key=lambda i: (order[i[0][0]], i[0][1])
        )
        for tool in loaded.tools
    ]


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
    result = await call_tool(
        url=server_url,
        headers=headers,
        partition=partition,
        name=tool_name,
        arguments=arguments,
        input_responses=input_responses,
        request_state=request_state,
    )
    if isinstance(result, InputRequiredResult):
        return result
    return render_tool_result(result, upload_files=upload_files)
