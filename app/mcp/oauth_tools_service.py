"""
Service functions for MCP OAuth session management.
"""

import logging
import time

from cobito import FileOutput
from mcp.types import InputRequiredResult, InputResponses

from app.mcp.cache_logic import SHORTEST_LISTING_SECONDS, cache_partition
from app.mcp.client_service import MCPAuthorizationError, call_tool, list_all_tools
from app.mcp.config_service import get_oauth_server, get_oauth_server_index
from app.mcp.oauth_tools_logic import create_bearer_auth_headers, is_session_not_expired
from app.mcp.tools_logic import render_tool_result, transform_mcp_spec_to_classic_tool
from app.tools_logic import UserFacingError

logger = logging.getLogger(__name__)

user_oauth_sessions: dict[str, dict[str, dict]] = {}


def set_user_oauth_session(
    user_id: str,
    server_name: str,
    token: str,
    expires_at: int,
    tools: list[dict] | None = None,
) -> None:
    """
    Set OAuth session for a specific user and server.

    Args:
        user_id (str): The user ID.
        server_name (str): The MCP server name.
        token (str): The OAuth token.
        expires_at (int): Unix timestamp when the token expires.
        tools (list[dict] | None): Tools list to store with session.
    """
    if tools is None:
        tools = []
    if user_id not in user_oauth_sessions:
        user_oauth_sessions[user_id] = {}
    user_oauth_sessions[user_id][server_name] = {
        "token": token,
        "expires_at": expires_at,
        "tools": tools,
    }


def clear_user_oauth_session(user_id: str, server_name: str) -> None:
    """
    Clear OAuth session for a specific user and server.

    Args:
        user_id (str): The user ID.
        server_name (str): The MCP server name.
    """
    if user_id in user_oauth_sessions:
        user_oauth_sessions[user_id].pop(server_name, None)


def get_user_oauth_sessions(user_id: str) -> dict[str, dict]:
    """
    Get all OAuth sessions for a user.

    Args:
        user_id (str): The user ID.

    Returns:
        dict: All server sessions for the user.
    """
    return user_oauth_sessions.get(user_id, {})


def get_all_user_oauth_sessions() -> dict[str, dict[str, dict]]:
    """
    Get all user OAuth sessions.

    Returns:
        dict[str, dict[str, dict]]: All OAuth sessions indexed by user ID and server name.
    """
    return user_oauth_sessions


def expire_old_oauth_sessions(user_id: str) -> None:
    """
    Remove expired OAuth sessions for a user.

    Args:
        user_id (str): The user ID.
    """
    all_sessions = get_user_oauth_sessions(user_id)
    current_time = int(time.time())
    for server_name, session in list(all_sessions.items()):
        if not is_session_not_expired(session, current_time):
            clear_user_oauth_session(user_id, server_name)


def set_user_oauth_mcp_tools(
    user_id: str, server_name: str, tools: list[dict], due_at: float
) -> None:
    """
    Set MCP tools for a user's OAuth session.

    Args:
        user_id (str): The user ID.
        server_name (str): The MCP server name.
        tools (list[dict]): List of MCP tools to store.
        due_at (float): When to fetch them again, on `time.monotonic`'s clock.
    """
    if user_id in user_oauth_sessions and server_name in user_oauth_sessions[user_id]:
        session = user_oauth_sessions[user_id][server_name]
        session["tools"] = tools
        session["tools_due_at"] = due_at


def get_user_oauth_session_for_server(user_id: str, server_name: str) -> dict:
    """
    Get OAuth session for a specific user and server.

    Args:
        user_id (str): The user ID.
        server_name (str): The MCP server name.

    Returns:
        dict: Session data for the server, empty dict if not found.
    """
    if user_id in user_oauth_sessions and server_name in user_oauth_sessions[user_id]:
        return user_oauth_sessions[user_id][server_name]
    return {}


def get_user_oauth_mcp_tools(user_id: str) -> dict[str, list[dict]]:
    """
    Get all OAuth MCP tools for a user across all servers.

    Args:
        user_id (str): The user ID.

    Returns:
        dict: Tools grouped by server name.
    """
    sessions = get_user_oauth_sessions(user_id)
    return {
        server_name: session.get("tools", [])
        for server_name, session in sessions.items()
    }


def get_flattened_user_oauth_mcp_tools(user_id: str) -> list[dict]:
    """
    Get flattened OAuth MCP tools for a user.
    This function is only called for DM conversations.

    Args:
        user_id (str): User ID for authenticated tools.

    Returns:
        list[dict]: List of OAuth MCP tools in classic format.
    """
    result: list[dict] = []
    oauth_tools_map = get_user_oauth_mcp_tools(user_id)
    for tools in oauth_tools_map.values():
        result.extend(tools)
    return result


async def fetch_mcp_oauth_tools(
    user_id: str,
    server_name: str,
    server_url: str,
    token: str,
) -> list[dict]:
    """
    Fetch tools from OAuth-authenticated MCP server.

    Args:
        user_id (str): User ID for caching.
        server_name (str): Server name for caching.
        server_url (str): MCP server URL.
        token (str): OAuth access token.

    Returns:
        list[dict]: List of available tools.
    """
    tools = []

    # Get server configuration for additional headers
    server_index = get_oauth_server_index(server_name)
    if server_index is None:
        return []

    server_config = get_oauth_server(server_index)
    additional_headers = server_config.get("additional_headers", {})
    headers = create_bearer_auth_headers(token, additional_headers)

    listing = await list_all_tools(
        server_url, headers, cache_partition("user_federation", server_name, user_id)
    )

    for mcp_tool in listing.tools:
        classic_tool = transform_mcp_spec_to_classic_tool(
            mcp_spec=mcp_tool,
            auth_type="user_federation",
            server_index=server_index,
        )
        tools.append(classic_tool)

    set_user_oauth_mcp_tools(
        user_id=user_id,
        server_name=server_name,
        tools=tools,
        due_at=time.monotonic() + listing.lifetime_seconds,
    )
    return tools


async def refresh_oauth_mcp_tools() -> None:
    """
    Fetch again the tools of every live OAuth session whose listing has gone
    stale. A session that cannot be listed keeps the tools it had, and is
    tried again at the next check; a call that the server refuses is what
    ends the session.
    """
    now = time.monotonic()
    for user_id, sessions in list(user_oauth_sessions.items()):
        for server_name, session in list(sessions.items()):
            if not is_session_not_expired(session, int(time.time())):
                continue
            if session.get("tools_due_at", now) > now:
                continue
            server_index = get_oauth_server_index(server_name)
            if server_index is None:
                continue
            try:
                await fetch_mcp_oauth_tools(
                    user_id=user_id,
                    server_name=server_name,
                    server_url=get_oauth_server(server_index)["url"],
                    token=session["token"],
                )
            except Exception:
                logger.warning(
                    "Failed to refresh MCP tools from %s", server_name, exc_info=True
                )
                session["tools_due_at"] = now + SHORTEST_LISTING_SECONDS


async def process_oauth_mcp_tool_call(
    *,
    tool_name: str,
    arguments: dict,
    user_id: str,
    server_index: int,
    input_responses: InputResponses | None = None,
    request_state: str | None = None,
) -> tuple[str, list[FileOutput]] | InputRequiredResult:
    """
    Processes an OAuth MCP tool call.

    Args:
        tool_name (str): The name of the tool to call.
        arguments (dict): The arguments to pass to the function.
        user_id (str): The user ID for authentication.
        server_index (int): The OAuth server index.
        input_responses (InputResponses | None): The answers to the input
            the server asked for when the call was made before.
        request_state (str | None): The state the server returned with it.

    Returns:
        tuple[str, list[FileOutput]] | InputRequiredResult: The response for
            the model and the files for the thread, or the server's request
            for the user's input.
    """
    server_config = get_oauth_server(server_index)
    server_name = server_config["name"]
    session = get_user_oauth_session_for_server(user_id, server_name)
    # The session can expire between listing the tools and calling one
    if not session:
        raise reauthorization_required_error(server_name)

    additional_headers = server_config.get("additional_headers", {})
    headers = create_bearer_auth_headers(session["token"], additional_headers)

    try:
        result = await call_tool(
            url=server_config["url"],
            headers=headers,
            partition=cache_partition("user_federation", server_name, user_id),
            name=tool_name,
            arguments=arguments,
            input_responses=input_responses,
            request_state=request_state,
        )
    except MCPAuthorizationError as err:
        # The server refused the token, likely expired or revoked: clear the
        # session and cached tools. A server that could not be reached leaves
        # them, and the reply fails as it would for any other tool.
        clear_user_oauth_session(user_id, server_name)
        raise reauthorization_required_error(server_name) from err
    if isinstance(result, InputRequiredResult):
        return result
    return render_tool_result(
        result, upload_files=server_config.get("upload_files") is True
    )


def reauthorization_required_error(server_name: str) -> UserFacingError:
    """
    Builds the error raised when a user has no usable OAuth session for a server.

    Args:
        server_name (str): The MCP server name.

    Returns:
        UserFacingError: The error telling the user how to re-authorize.
    """
    return UserFacingError(
        f":warning: Authentication error for {server_name}. "
        "Please visit the Home tab to re-authorize."
    )
