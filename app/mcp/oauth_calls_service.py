"""
The calls and refreshes of the tools of people's OAuth sessions.
"""

import time

from cobito import FileOutput
from mcp.types import CallToolResult, InputRequiredResult, InputResponses

from app.mcp.client_service import call_tool
from app.mcp.config_logic import OAuthServer
from app.mcp.oauth_session_service import call_with_session, refresh_session_tools
from app.mcp.oauth_sessions import oauth_sessions
from app.mcp.oauth_tools_logic import access_to_server, sessions_to_refresh
from app.mcp.tools_logic import render_call_result


async def refresh_oauth_mcp_tools() -> None:
    """
    Fetch again the tools of every live OAuth session whose listing has gone
    stale.
    """
    for due in sessions_to_refresh(
        oauth_sessions.all(), timestamp=int(time.time()), now=time.monotonic()
    ):
        await refresh_session_tools(
            user_id=due.user_id,
            server_name=due.server_name,
            session=due.session,
        )


async def process_oauth_mcp_tool_call(
    *,
    tool_name: str,
    arguments: dict,
    user_id: str,
    server: OAuthServer,
    input_responses: InputResponses | None = None,
    request_state: str | None = None,
) -> tuple[str, list[FileOutput]] | InputRequiredResult:
    """
    Processes an OAuth MCP tool call.

    Args:
        tool_name (str): The name of the tool to call.
        arguments (dict): The arguments to pass to the function.
        user_id (str): The user ID for authentication.
        server (OAuthServer): The server.
        input_responses (InputResponses | None): The answers to the input
            the server asked for when the call was made before.
        request_state (str | None): The state the server returned with it.

    Returns:
        tuple[str, list[FileOutput]] | InputRequiredResult: The response for
            the model and the files for the thread, or the server's request
            for the user's input.
    """

    async def call(token: str) -> CallToolResult | InputRequiredResult:
        access = access_to_server(server, user_id=user_id, token=token)
        return await call_tool(
            url=access.url,
            headers=access.headers,
            partition=access.partition,
            name=tool_name,
            arguments=arguments,
            input_responses=input_responses,
            request_state=request_state,
        )

    result = await call_with_session(user_id, server["name"], call)
    return render_call_result(result, upload_files=server["upload_files"])
