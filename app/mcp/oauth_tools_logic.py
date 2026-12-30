"""
Logic functions for OAuth session management.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TypedDict

from app.mcp.cache_logic import ToolListing, cache_partition, due_at, retry_at
from app.mcp.config_logic import OAuthServer
from app.mcp.tools_logic import transform_mcp_listing_to_classic_tools
from app.tools_logic import UserFacingError

# What stands for a server's sign-in link until AgentCore Identity gives one.
OAUTH_URL_PROCESSING = "processing"
# What stands for it once the person has signed in, until the tools are there.
OAUTH_URL_FETCHING = "fetching"


class Session(TypedDict):
    """A person's session with an OAuth server."""

    token: str
    # The Unix timestamp it expires at.
    expires_at: int
    # The server's tools in classic format.
    tools: list[dict]
    # The time on the clock at which they are to be fetched again.
    tools_due_at: float


def session_expiry(*, timestamp: int, duration_minutes: int) -> int:
    """
    Say when a session started now expires.

    Args:
        timestamp (int): The Unix time now.
        duration_minutes (int): How long a session lasts.

    Returns:
        int: The Unix timestamp it expires at.
    """
    return timestamp + duration_minutes * 60


def is_session_not_expired(session: Session | None, timestamp: int) -> bool:
    """
    Check if authentication session has not expired.

    Args:
        session (Session | None): The session.
        timestamp (int): Unix timestamp to compare against expiration.

    Returns:
        bool: True if session exists and has not expired, False otherwise.
    """
    return session is not None and timestamp < session["expires_at"]


def ended(session: Session) -> Session:
    """
    End a session, whose token its server refused.

    Args:
        session (Session): The session.

    Returns:
        Session: The session, expired at any time.
    """
    return {**session, "expires_at": 0}


def expired_servers(sessions: Mapping[str, Session], timestamp: int) -> list[str]:
    """
    Name the servers a user's session has expired with.

    Args:
        sessions (Mapping[str, Session]): The user's sessions by server name.
        timestamp (int): Unix timestamp to compare against expiration.

    Returns:
        list[str]: The server names.
    """
    return [
        server_name
        for server_name, session in sessions.items()
        if not is_session_not_expired(session, timestamp)
    ]


def needs_tool_refresh(session: Session, *, timestamp: int, now: float) -> bool:
    """
    Tell whether a session's tools are to be fetched again.

    Args:
        session (Session): The session.
        timestamp (int): Unix timestamp to compare against expiration.
        now (float): The time on the clock the tools are due by.

    Returns:
        bool: True for a live session whose tools are due.
    """
    return is_session_not_expired(session, timestamp) and session["tools_due_at"] <= now


def flatten_session_tools(sessions: Mapping[str, Session]) -> list[dict]:
    """
    List the tools a user's sessions hold, server after server.

    Args:
        sessions (Mapping[str, Session]): The user's sessions by server name.

    Returns:
        list[dict]: The tools in classic format.
    """
    return [tool for session in sessions.values() for tool in session["tools"]]


def create_bearer_auth_headers(
    token: str, additional_headers: Mapping[str, str]
) -> dict[str, str]:
    """
    Create authorization headers for Bearer token authentication.

    Args:
        token (str): OAuth access token.
        additional_headers (Mapping[str, str]): Additional headers from server
            config.

    Returns:
        dict[str, str]: HTTP headers with Bearer authorization and additional headers.
    """
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        **additional_headers,
    }


@dataclass(frozen=True)
class ServerAccess:
    """How a person's requests reach a server."""

    url: str
    # They hold a token, which is not to be shown.
    headers: dict[str, str] = field(repr=False)
    # Whose listings are served from the cache.
    partition: str


def access_to_server(server: OAuthServer, *, user_id: str, token: str) -> ServerAccess:
    """
    Say how a person's requests reach an OAuth server.

    Args:
        server (OAuthServer): The server.
        user_id (str): The user ID.
        token (str): The token of the person's session.

    Returns:
        ServerAccess: The URL, the headers and the cache partition.
    """
    return ServerAccess(
        url=server["url"],
        headers=create_bearer_auth_headers(token, server["additional_headers"]),
        partition=cache_partition("user_federation", server["name"], user_id),
    )


def new_session(
    listing: ToolListing, *, token: str, expires_at: int, server_index: int, now: float
) -> Session:
    """
    Build a person's session with a server.

    Args:
        listing (ToolListing): The tools the server gives them.
        token (str): OAuth token.
        expires_at (int): The Unix timestamp the session expires at.
        server_index (int): The OAuth server index.
        now (float): The time on the clock the tools are due by.

    Returns:
        Session: The session.
    """
    return {
        "token": token,
        "expires_at": expires_at,
        "tools": transform_mcp_listing_to_classic_tools(
            mcp_specs=listing.tools,
            auth_type="user_federation",
            server_index=server_index,
        ),
        "tools_due_at": due_at(listing, now),
    }


def refreshed(
    session: Session,
    listing: ToolListing | Exception,
    *,
    server_index: int,
    now: float,
) -> Session:
    """
    Put the tools just asked for in a session.

    Args:
        session (Session): The session.
        listing (ToolListing | Exception): The tools, or why they were not
            listed.
        server_index (int): The OAuth server index.
        now (float): The time on the clock the tools are due by.

    Returns:
        Session: The session with the tools and when they are due again.
            Without a listing it keeps the tools it had.
    """
    if isinstance(listing, Exception):
        return {**session, "tools_due_at": retry_at(now)}
    return new_session(
        listing,
        token=session["token"],
        expires_at=session["expires_at"],
        server_index=server_index,
        now=now,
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


def sessions_of(
    sessions: Mapping[str, dict[str, Session]], user_id: str
) -> dict[str, Session]:
    """
    Find a person's sessions.

    Args:
        sessions (Mapping[str, dict[str, Session]]): Everyone's sessions, by
            user ID and server name.
        user_id (str): The user ID.

    Returns:
        dict[str, Session]: The sessions themselves, by server name; empty if
            there are none.
    """
    return sessions.get(user_id, {})


def find_session(
    sessions: Mapping[str, Mapping[str, Session]], user_id: str, server_name: str
) -> Session | None:
    """
    Find a person's session with a server.

    Args:
        sessions (Mapping[str, Mapping[str, Session]]): Everyone's sessions, by
            user ID and server name.
        user_id (str): The user ID.
        server_name (str): The MCP server name.

    Returns:
        Session | None: The session itself, or None if there is none.
    """
    return sessions.get(user_id, {}).get(server_name)


@dataclass(frozen=True)
class SessionDue:
    """A session whose tools are to be fetched again."""

    user_id: str
    server_name: str
    # It holds a token, which is not to be shown.
    session: Session = field(repr=False)


def sessions_to_refresh(
    sessions: Mapping[str, Mapping[str, Session]], *, timestamp: int, now: float
) -> list[SessionDue]:
    """
    Say which sessions' tools are to be fetched again.

    Args:
        sessions (Mapping[str, Mapping[str, Session]]): The sessions of every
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
