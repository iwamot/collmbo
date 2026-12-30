"""
People's sessions with OAuth-authenticated MCP servers.
"""

import time
from collections.abc import Awaitable, Callable

from app.attempt import attempt
from app.mcp.cache_logic import ToolListing
from app.mcp.client_logic import MCPAuthorizationError
from app.mcp.client_service import list_all_tools
from app.mcp.config_service import get_oauth_server, get_oauth_server_index
from app.mcp.oauth_sessions import oauth_sessions
from app.mcp.oauth_tools_logic import (
    Session,
    access_to_server,
    ended,
    expired_servers,
    new_session,
    reauthorization_required_error,
    refreshed,
)
from app.mcp.sign_in_service import SignIn


def expire_old_oauth_sessions(user_id: str) -> None:
    """
    Remove expired OAuth sessions for a user.

    Args:
        user_id (str): The user ID.
    """
    sessions = oauth_sessions.of(user_id)
    for server_name in expired_servers(sessions, int(time.time())):
        oauth_sessions.clear(user_id, server_name)


async def list_session_tools(
    *, user_id: str, server_index: int, token: str
) -> ToolListing:
    """
    List the tools a server gives a person.

    Args:
        user_id (str): User ID.
        server_index (int): Server index.
        token (str): The token of the person's session.

    Returns:
        ToolListing: The tools and how long they stay fresh.
    """
    access = access_to_server(
        get_oauth_server(server_index), user_id=user_id, token=token
    )
    return await list_all_tools(access.url, access.headers, access.partition)


async def start_session(
    *, sign_in: SignIn, user_id: str, server_index: int, token: str, expires_at: int
) -> None:
    """
    Start a person's session with a server, once its tools are there.

    Only a session that can be used is kept, so none is ever to be taken back.

    Args:
        sign_in (SignIn): The sign-in that gave the token. Cancelled in the
            meantime, it starts no session.
        user_id (str): User ID.
        server_index (int): Server index.
        token (str): OAuth token.
        expires_at (int): The Unix timestamp the session expires at.
    """
    listing = await list_session_tools(
        user_id=user_id, server_index=server_index, token=token
    )
    if sign_in.cancelled:
        return
    session = new_session(
        listing,
        token=token,
        expires_at=expires_at,
        server_index=server_index,
        now=time.monotonic(),
    )
    oauth_sessions.put(user_id, get_oauth_server(server_index)["name"], session)


async def refresh_session_tools(
    *, user_id: str, server_name: str, session: Session
) -> None:
    """
    Fetch again the tools of a person's session with a server.

    A session whose tools cannot be listed keeps the ones it had, and is due
    again at the next check: a call that the server refuses is what ends it.

    Args:
        user_id (str): User ID.
        server_name (str): Server name.
        session (Session): The session.
    """
    if oauth_sessions.find(user_id, server_name) is not session:
        # The person signed out, or in again, since the session was picked.
        return
    server_index = get_oauth_server_index(server_name)
    if server_index is None:
        return
    listing = await attempt(
        lambda: list_session_tools(
            user_id=user_id, server_index=server_index, token=session["token"]
        ),
        failure="Failed to refresh MCP tools from %s",
        about=[server_name],
    )
    session.update(
        refreshed(session, listing, server_index=server_index, now=time.monotonic())
    )


async def call_with_session[T](
    user_id: str, server_name: str, call: Callable[[str], Awaitable[T]]
) -> T:
    """
    Call a server with the token of a person's session.

    A session whose token the server refused, likely expired or revoked, has
    expired with it. Any other failure leaves it.

    Args:
        user_id (str): User ID.
        server_name (str): Server name.
        call (Callable[[str], Awaitable[T]]): Makes the call with the token.

    Returns:
        T: What the call gives.

    Raises:
        UserFacingError: If there is no session, as it can expire between
            listing the tools and calling one, or the server refused its
            token. It tells the person to sign in again.
    """
    session = oauth_sessions.find(user_id, server_name)
    if session is None:
        raise reauthorization_required_error(server_name)
    try:
        return await call(session["token"])
    except MCPAuthorizationError as err:
        # The person may have signed in again meanwhile, which is a session of
        # its own, so what ends is this one, wherever it is.
        session.update(ended(session))
        raise reauthorization_required_error(server_name) from err
