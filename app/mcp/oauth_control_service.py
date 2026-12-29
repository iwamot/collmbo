"""
Service functions for MCP servers with OAuth authentication.
"""

import logging
import time
from collections.abc import Awaitable, Callable

from slack_sdk.web.async_client import AsyncWebClient

from app.mcp.agentcore_service import (
    SignIn,
    cancel_sign_in,
    end_sign_in,
    initiate_oauth_flow_with_callback,
    start_sign_in,
)
from app.mcp.config_service import (
    get_agentcore_region,
    get_auth_session_duration_minutes,
    get_oauth_callback_url,
    get_oauth_server,
    get_workload_name,
)
from app.mcp.oauth_tools_logic import OAUTH_URL_PROCESSING
from app.mcp.oauth_tools_service import (
    clear_user_oauth_session,
    fetch_mcp_oauth_tools,
    set_user_oauth_session,
)

logger = logging.getLogger(__name__)

user_oauth_urls: dict[str, dict[str, str]] = {}
user_oauth_verification_codes: dict[str, dict[str, str]] = {}


def create_auth_url_callback(
    sign_in: SignIn,
    client: AsyncWebClient,
    user_id: str,
    server_name: str,
    on_update: Callable[[AsyncWebClient, str], Awaitable[None]],
):
    """
    Create callback function for handling auth URL.

    Args:
        sign_in (SignIn): The sign-in the URL is for.
        user_id (str): User ID.
        server_name (str): Server name.
        client: Slack WebClient instance.
        on_update: UI update callback function.

    Returns:
        Callable: Auth URL callback function.
    """

    async def on_auth_url_callback(auth_url: str, oauth_verification_code: str):
        # A cancelled sign-in shows nothing more
        if not sign_in.cancelled:
            set_user_oauth_url(
                user_id=user_id,
                server_name=server_name,
                auth_url=auth_url,
            )
            set_user_oauth_oauth_verification_code(
                user_id=user_id,
                server_name=server_name,
                oauth_verification_code=oauth_verification_code,
            )
            await on_update(client, user_id)

    return on_auth_url_callback


def create_token_callback(
    client: AsyncWebClient,
    user_id: str,
    server_name: str,
    server_url: str,
    on_update: Callable[[AsyncWebClient, str], Awaitable[None]],
):
    """
    Create callback function for handling OAuth token.

    Args:
        user_id (str): User ID.
        server_name (str): Server name.
        server_url (str): Server URL.
        client: Slack WebClient instance.
        on_update: UI update callback function.

    Returns:
        Callable: Token callback function.
    """

    async def on_token_callback(token: str):
        duration_minutes = get_auth_session_duration_minutes()
        expires_at = int(time.time()) + (duration_minutes * 60)

        set_user_oauth_session(
            user_id=user_id,
            server_name=server_name,
            token=token,
            expires_at=expires_at,
        )

        clear_user_oauth_url(user_id, server_name)
        clear_user_oauth_oauth_verification_code(user_id, server_name)
        await on_update(client, user_id)

        try:
            await fetch_mcp_oauth_tools(
                user_id=user_id,
                server_name=server_name,
                server_url=server_url,
                token=token,
            )
        except Exception:
            # A session whose tools cannot be listed returns to disabled.
            clear_user_oauth_session(user_id, server_name)
            raise
        # The session holds its tools from here: showing them failing does
        # not end it.
        await on_update(client, user_id)

    return on_token_callback


def create_timeout_callback(
    client: AsyncWebClient,
    user_id: str,
    server_name: str,
    on_update: Callable[[AsyncWebClient, str], Awaitable[None]],
):
    """
    Create callback function for handling OAuth timeout.

    Args:
        client: Slack WebClient instance.
        user_id (str): User ID.
        server_name (str): Server name.
        on_update: UI update callback function.

    Returns:
        Callable: Timeout callback function.
    """

    async def on_timeout_callback():
        clear_user_oauth_url(user_id, server_name)
        clear_user_oauth_oauth_verification_code(user_id, server_name)
        await on_update(client, user_id)

    return on_timeout_callback


async def enable_user_oauth_session(
    client: AsyncWebClient,
    user_id: str,
    server_index: int,
    on_update: Callable[[AsyncWebClient, str], Awaitable[None]],
) -> None:
    """
    Enable OAuth session for a user and server.

    Args:
        client: Slack WebClient instance.
        user_id (str): User ID.
        server_index (int): Server index.
        on_update: Callback function to update UI.
    """
    server = get_oauth_server(server_index)
    server_name = server["name"]

    # Under way before "Please wait..." shows, as it can be cancelled from then.
    sign_in = start_sign_in(user_id, server_name)
    set_user_oauth_url_as_processing(user_id, server_name)
    try:
        await on_update(client, user_id)

        on_auth_url_callback = create_auth_url_callback(
            sign_in=sign_in,
            client=client,
            user_id=user_id,
            server_name=server_name,
            on_update=on_update,
        )
        on_token_callback = create_token_callback(
            client=client,
            user_id=user_id,
            server_name=server_name,
            server_url=server["url"],
            on_update=on_update,
        )
        on_timeout_callback = create_timeout_callback(
            client=client,
            user_id=user_id,
            server_name=server_name,
            on_update=on_update,
        )

        provider_name = server.get("agentcore_provider")
        if not provider_name:
            raise ValueError(f"Invalid AgentCore provider for server: {server_name}")

        await initiate_oauth_flow_with_callback(
            sign_in=sign_in,
            region=get_agentcore_region(),
            workload_name=get_workload_name(),
            user_id=user_id,
            provider_name=provider_name,
            scopes=server.get("scopes", []),
            callback_url=get_oauth_callback_url(),
            on_auth_url_callback=on_auth_url_callback,
            on_token_callback=on_token_callback,
            on_timeout_callback=on_timeout_callback,
        )
    except Exception:
        if sign_in.cancelled:
            # The cancel cleared what was shown; what shows now may be of the
            # next sign-in.
            logger.info("A cancelled sign-in failed", exc_info=True)
            return
        end_sign_in(sign_in)
        # Nothing waits for the person to sign in any more: the Home tab
        # offers Enable again, with the error.
        clear_user_oauth_url(user_id, server_name)
        clear_user_oauth_oauth_verification_code(user_id, server_name)
        raise


async def disable_user_oauth_session(
    client: AsyncWebClient,
    user_id: str,
    server_index: int,
    on_update: Callable[[AsyncWebClient, str], Awaitable[None]],
) -> None:
    """
    Disable OAuth session for a user and server.

    Args:
        client: Slack WebClient instance.
        user_id (str): User ID.
        server_index (int): Server index.
        on_update: Callback function to update UI.
    """
    server = get_oauth_server(server_index)
    clear_user_oauth_session(user_id, server["name"])
    clear_user_oauth_url(user_id, server["name"])
    clear_user_oauth_oauth_verification_code(user_id, server["name"])
    await on_update(client, user_id)


async def cancel_user_oauth_polling(
    client: AsyncWebClient,
    user_id: str,
    server_index: int,
    on_update: Callable[[AsyncWebClient, str], Awaitable[None]],
) -> None:
    """
    Cancel the sign-in under way for a user and server.

    Args:
        client: Slack WebClient instance.
        user_id (str): User ID.
        server_index (int): Server index.
        on_update: Callback function to update UI.
    """
    server = get_oauth_server(server_index)
    server_name = server["name"]

    cancel_sign_in(user_id, server_name)

    # Clear the OAuth URL and oauth_verification_code to reset the UI state
    clear_user_oauth_url(user_id, server_name)
    clear_user_oauth_oauth_verification_code(user_id, server_name)

    # Update the UI
    await on_update(client, user_id)


def set_user_oauth_url(user_id: str, server_name: str, auth_url: str) -> None:
    """
    Set OAuth authorization URL for a user and server.

    Args:
        user_id (str): User ID.
        server_name (str): Server name.
        auth_url (str): Authorization URL.
    """
    if user_id not in user_oauth_urls:
        user_oauth_urls[user_id] = {}
    user_oauth_urls[user_id][server_name] = auth_url


def set_user_oauth_url_as_processing(user_id: str, server_name: str) -> None:
    """
    Set OAuth URL as processing state for a user and server.

    Args:
        user_id (str): User ID.
        server_name (str): Server name.
    """
    set_user_oauth_url(user_id, server_name, OAUTH_URL_PROCESSING)


def clear_user_oauth_url(user_id: str, server_name: str) -> None:
    """
    Clear OAuth authorization URL for a user and server.

    Args:
        user_id (str): User ID.
        server_name (str): Server name.
    """
    if user_id in user_oauth_urls:
        user_oauth_urls[user_id].pop(server_name, None)


def get_user_oauth_urls(user_id: str) -> dict[str, str]:
    """
    Get OAuth URLs for a specific user.

    Args:
        user_id (str): User ID.

    Returns:
        dict[str, str]: OAuth URLs indexed by server name for the user.
    """
    return user_oauth_urls.get(user_id, {})


def set_user_oauth_oauth_verification_code(
    user_id: str, server_name: str, oauth_verification_code: str
) -> None:
    """
    Set OAuth oauth_verification_code for a user and server.

    Args:
        user_id (str): User ID.
        server_name (str): Server name.
        oauth_verification_code (str): Random oauth_verification_code used in AgentCore user ID.
    """
    if user_id not in user_oauth_verification_codes:
        user_oauth_verification_codes[user_id] = {}
    user_oauth_verification_codes[user_id][server_name] = oauth_verification_code


def clear_user_oauth_oauth_verification_code(user_id: str, server_name: str) -> None:
    """
    Clear OAuth oauth_verification_code for a user and server.

    Args:
        user_id (str): User ID.
        server_name (str): Server name.
    """
    if user_id in user_oauth_verification_codes:
        user_oauth_verification_codes[user_id].pop(server_name, None)


def get_user_oauth_verification_codes(user_id: str) -> dict[str, str]:
    """
    Get OAuth verification codes for a specific user.

    Args:
        user_id (str): User ID.

    Returns:
        dict[str, str]: OAuth verification codes indexed by server name for the user.
    """
    return user_oauth_verification_codes.get(user_id, {})
