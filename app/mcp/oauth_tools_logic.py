"""
Logic functions for OAuth session management.
"""

from app.tools_logic import UserFacingError

# What stands for a server's sign-in link until AgentCore Identity gives one.
OAUTH_URL_PROCESSING = "processing"


def is_session_not_expired(session: dict | None, timestamp: int) -> bool:
    """
    Check if authentication session has not expired.

    Args:
        session (Optional[dict]): Session data.
        timestamp (int): Unix timestamp to compare against expiration.

    Returns:
        bool: True if session exists and has not expired, False otherwise.
    """
    if not session or "expires_at" not in session:
        return False
    return timestamp < session["expires_at"]


def expired_servers(sessions: dict[str, dict], timestamp: int) -> list[str]:
    """
    Name the servers a user's session has expired with.

    Args:
        sessions (dict[str, dict]): The user's sessions by server name.
        timestamp (int): Unix timestamp to compare against expiration.

    Returns:
        list[str]: The server names.
    """
    return [
        server_name
        for server_name, session in sessions.items()
        if not is_session_not_expired(session, timestamp)
    ]


def needs_tool_refresh(session: dict, *, timestamp: int, now: float) -> bool:
    """
    Tell whether a session's tools are to be fetched again.

    Args:
        session (dict): Session data. One that does not say when its tools
            are due has them fetched.
        timestamp (int): Unix timestamp to compare against expiration.
        now (float): The time on the clock the tools are due by.

    Returns:
        bool: True for a live session whose tools are due.
    """
    return (
        is_session_not_expired(session, timestamp)
        and session.get("tools_due_at", now) <= now
    )


def session_tools_by_server(sessions: dict[str, dict]) -> dict[str, list[dict]]:
    """
    Group the tools a user's sessions hold by server.

    Args:
        sessions (dict[str, dict]): The user's sessions by server name.

    Returns:
        dict[str, list[dict]]: The tools by server name. A server whose tools
            are not listed yet is left out, unlike one that has none.
    """
    return {
        server_name: session["tools"]
        for server_name, session in sessions.items()
        if "tools" in session
    }


def flatten_session_tools(sessions: dict[str, dict]) -> list[dict]:
    """
    List the tools a user's sessions hold, server after server.

    Args:
        sessions (dict[str, dict]): The user's sessions by server name.

    Returns:
        list[dict]: The tools in classic format.
    """
    return [
        tool for tools in session_tools_by_server(sessions).values() for tool in tools
    ]


def create_bearer_auth_headers(
    token: str,
    additional_headers: dict[str, str] | None = None,
) -> dict[str, str]:
    """
    Create authorization headers for Bearer token authentication.

    Args:
        token (str): OAuth access token.
        additional_headers (Optional[dict[str, str]]): Additional headers from server config.

    Returns:
        dict[str, str]: HTTP headers with Bearer authorization and additional headers.
    """
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    # Add additional headers if provided
    if additional_headers:
        headers.update(additional_headers)

    return headers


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
