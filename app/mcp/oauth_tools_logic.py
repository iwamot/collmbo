"""
Logic functions for OAuth session management.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field

from app.mcp.cache_logic import ToolListing, cache_partition, retry_at
from app.mcp.tools_logic import transform_mcp_listing_to_classic_tools
from app.tools_logic import UserFacingError

# What stands for a server's sign-in link until AgentCore Identity gives one.
OAUTH_URL_PROCESSING = "processing"
# What stands for it once the person has signed in, until the tools are there.
OAUTH_URL_FETCHING = "fetching"


def session_expiry(*, timestamp: float, duration_minutes: int) -> int:
    """
    Say when a session started now expires.

    Args:
        timestamp (float): The Unix time now.
        duration_minutes (int): How long a session lasts.

    Returns:
        int: The Unix timestamp it expires at.
    """
    return int(timestamp) + duration_minutes * 60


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


def flatten_session_tools(sessions: dict[str, dict]) -> list[dict]:
    """
    List the tools a user's sessions hold, server after server.

    Args:
        sessions (dict[str, dict]): The user's sessions by server name.

    Returns:
        list[dict]: The tools in classic format.
    """
    return [tool for session in sessions.values() for tool in session["tools"]]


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


@dataclass(frozen=True)
class ServerAccess:
    """How a person's requests reach a server."""

    url: str
    # They hold a token, which is not to be shown.
    headers: dict[str, str] = field(repr=False)
    # Whose listings are served from the cache.
    partition: str


def access_to_server(server: dict, *, user_id: str, token: str) -> ServerAccess:
    """
    Say how a person's requests reach an OAuth server.

    Args:
        server (dict): The server as configured.
        user_id (str): The user ID.
        token (str): The token of the person's session.

    Returns:
        ServerAccess: The URL, the headers and the cache partition.
    """
    return ServerAccess(
        url=server["url"],
        headers=create_bearer_auth_headers(token, server.get("additional_headers")),
        partition=cache_partition("user_federation", server["name"], user_id),
    )


def held_tools(listing: ToolListing | None, *, server_index: int, now: float) -> dict:
    """
    Say what a session is to hold of the tools just asked for.

    Args:
        listing (ToolListing | None): The tools; None when they were not
            listed.
        server_index (int): The OAuth server index.
        now (float): The time on the clock the tools are due by.

    Returns:
        dict: The tools and when they are due again. Without a listing only
            the latter, for the session to keep the tools it had.
    """
    if listing is None:
        return {"tools_due_at": retry_at(now)}
    return {
        "tools": transform_mcp_listing_to_classic_tools(
            mcp_specs=listing.tools,
            auth_type="user_federation",
            server_index=server_index,
        ),
        "tools_due_at": now + listing.lifetime_seconds,
    }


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


def find_session(
    sessions: Mapping[str, Mapping[str, dict]], user_id: str, server_name: str
) -> dict:
    """
    Find a person's session with a server.

    Args:
        sessions (Mapping[str, Mapping[str, dict]]): Everyone's sessions, by
            user ID and server name.
        user_id (str): The user ID.
        server_name (str): The MCP server name.

    Returns:
        dict: The session itself, or an empty dict if there is none.
    """
    return sessions.get(user_id, {}).get(server_name, {})


@dataclass(frozen=True)
class SessionDue:
    """A session whose tools are to be fetched again."""

    user_id: str
    server_name: str
    # It holds a token, which is not to be shown.
    session: dict = field(repr=False)


def sessions_to_refresh(
    sessions: Mapping[str, Mapping[str, dict]], *, timestamp: int, now: float
) -> list[SessionDue]:
    """
    Say which sessions' tools are to be fetched again.

    Args:
        sessions (Mapping[str, Mapping[str, dict]]): The sessions of every
            user, by user and server.
        timestamp (int): Unix timestamp to compare against expiration.
        now (float): The time on the clock the tools are due by.

    Returns:
        list[SessionDue]: The sessions themselves, not copies.
    """
    return [
        SessionDue(user_id, server_name, session)
        for user_id, by_server in sessions.items()
        for server_name, session in by_server.items()
        if needs_tool_refresh(session, timestamp=timestamp, now=now)
    ]
