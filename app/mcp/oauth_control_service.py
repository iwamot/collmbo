"""
What a person does about their sign-in to an MCP server.
"""

import time
from collections.abc import Awaitable, Callable

from app.attempt import attempt
from app.mcp.agentcore_service import get_sign_in_token
from app.mcp.config_logic import agentcore_provider
from app.mcp.config_service import (
    get_agentcore_region,
    get_auth_session_duration_minutes,
    get_oauth_callback_url,
    get_oauth_server,
    get_workload_name,
)
from app.mcp.oauth_session_service import start_session
from app.mcp.oauth_sessions import oauth_sessions
from app.mcp.oauth_tools_logic import OAUTH_URL_FETCHING, session_expiry
from app.mcp.sign_in_logic import SignInPrompt
from app.mcp.sign_in_service import (
    SignIn,
    cancel_sign_in,
    not_signing_in_allowed,
    sign_in_under_way,
)


async def ask_to_sign_in(
    sign_in: SignIn,
    *,
    user_id: str,
    server: dict,
    on_update: Callable[[], Awaitable[None]],
) -> str:
    """
    Have a person sign in to a server.

    Args:
        sign_in (SignIn): The sign-in, which shows the link and the code.
        user_id (str): User ID.
        server (dict): The server as configured.
        on_update: Shows the person how far the sign-in has got.

    Returns:
        str: The token the person's session is to hold.
    """

    async def on_auth_url(auth_url: str, oauth_verification_code: str) -> None:
        sign_in.show(SignInPrompt(auth_url, oauth_verification_code))
        await on_update()

    return await get_sign_in_token(
        sign_in=sign_in,
        region=get_agentcore_region(),
        workload_name=get_workload_name(),
        user_id=user_id,
        provider_name=agentcore_provider(server),
        scopes=server.get("scopes", []),
        callback_url=get_oauth_callback_url(),
        on_auth_url=on_auth_url,
    )


async def enable_user_oauth_session(
    user_id: str,
    server_index: int,
    on_update: Callable[[], Awaitable[None]],
) -> None:
    """
    Enable OAuth session for a user and server.

    Args:
        user_id (str): User ID.
        server_index (int): Server index.
        on_update: Shows the person how far the sign-in has got.
    """
    server = get_oauth_server(server_index)
    with (
        sign_in_under_way(user_id, server["name"]) as sign_in,
        not_signing_in_allowed(sign_in, server["name"]),
    ):
        await on_update()
        token = await ask_to_sign_in(
            sign_in, user_id=user_id, server=server, on_update=on_update
        )
        expires_at = session_expiry(
            timestamp=time.time(),
            duration_minutes=get_auth_session_duration_minutes(),
        )
        sign_in.show(SignInPrompt(OAUTH_URL_FETCHING))
        # The person has signed in, whether or not the progress shows.
        await attempt(on_update, failure="Failed to show that tools are being fetched")
        await start_session(
            sign_in=sign_in,
            user_id=user_id,
            server_index=server_index,
            token=token,
            expires_at=expires_at,
        )


async def disable_user_oauth_session(user_id: str, server_index: int) -> None:
    """
    Disable OAuth session for a user and server.

    Args:
        user_id (str): User ID.
        server_index (int): Server index.
    """
    server_name = get_oauth_server(server_index)["name"]
    cancel_sign_in(user_id, server_name)
    oauth_sessions.clear(user_id, server_name)


async def cancel_user_oauth_polling(user_id: str, server_index: int) -> None:
    """
    Cancel the sign-in under way for a user and server.

    Args:
        user_id (str): User ID.
        server_index (int): Server index.
    """
    server_name = get_oauth_server(server_index)["name"]
    cancel_sign_in(user_id, server_name)
