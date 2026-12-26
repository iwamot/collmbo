"""
AgentCore service functions for OAuth authentication.
"""

import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable

from bedrock_agentcore.services.identity import IdentityClient, TokenPoller

from app.mcp.agentcore_logic import (
    create_agentcore_user_id,
    split_agentcore_user_id,
)

logger = logging.getLogger(__name__)

# OAuth token polling timeout in seconds
OAUTH_POLLING_TIMEOUT_SECONDS = 300
OAUTH_POLLING_INTERVAL_SECONDS = 5

active_oauth_pollers: dict[str, CancellableTokenPoller] = {}


def create_poller_key(user_id: str, server_name: str) -> str:
    """Create a unique key for tracking pollers by user and server."""
    return f"{user_id}:{server_name}"


class OAuthPollingCancelled(Exception):
    """The authorization was cancelled before its token arrived."""


class OAuthPollingTimedOut(Exception):
    """The person did not authorize in time."""


class CancellableTokenPoller(TokenPoller):
    """
    Polls for a token until it arrives, the time runs out, or it is cancelled.

    A cancel takes effect at once, not at the next poll, so a new
    authorization started right after it never runs beside this one.
    """

    def __init__(self, func: Callable[[], str | None]) -> None:
        """
        Args:
            func (Callable[[], str | None]): Asks for the token once; None
                while the person has not authorized yet.
        """
        self.polling_func = func
        self._cancelled = asyncio.Event()

    @property
    def cancelled(self) -> bool:
        """Whether the polling was cancelled."""
        return self._cancelled.is_set()

    def cancel(self) -> None:
        """Cancel the token polling."""
        self._cancelled.set()

    async def poll_for_token(self) -> str:
        """
        Poll for the token.

        Returns:
            str: The token.

        Raises:
            OAuthPollingCancelled: If the polling was cancelled.
            OAuthPollingTimedOut: If no token arrived in
                OAUTH_POLLING_TIMEOUT_SECONDS.
        """
        try:
            async with asyncio.timeout(OAUTH_POLLING_TIMEOUT_SECONDS):
                while True:
                    if await self._cancelled_within(OAUTH_POLLING_INTERVAL_SECONDS):
                        raise OAuthPollingCancelled
                    # The AgentCore Identity client is boto3, which blocks.
                    token = await asyncio.to_thread(self.polling_func)
                    if token is not None:
                        logger.info("Token is ready")
                        return token
        except TimeoutError as error:
            logger.info(
                "Authorization timed out after %d seconds",
                OAUTH_POLLING_TIMEOUT_SECONDS,
            )
            # Named apart from a call that timed out, such as showing the
            # sign-in link, which is a failure and not the person's delay.
            raise OAuthPollingTimedOut from error

    async def _cancelled_within(self, seconds: float) -> bool:
        try:
            async with asyncio.timeout(seconds):
                await self._cancelled.wait()
        except TimeoutError:
            return False
        return True


def shutdown_all_oauth_pollers() -> None:
    """Cancel all active OAuth token pollers."""
    for poller in active_oauth_pollers.values():
        try:
            poller.cancel()
        except Exception:
            logger.debug("Failed to cancel OAuth poller", exc_info=True)
    active_oauth_pollers.clear()


def cancel_oauth_polling(user_id: str, server_name: str) -> bool:
    """
    Cancel the OAuth polling for a specific user and server.

    Args:
        user_id (str): User ID.
        server_name (str): Server name.

    Returns:
        bool: True if a poller was cancelled, False otherwise.
    """
    key = create_poller_key(user_id, server_name)
    if key in active_oauth_pollers:
        active_oauth_pollers[key].cancel()
        del active_oauth_pollers[key]
        return True
    return False


def get_oauth_polling_status(user_id: str, server_name: str) -> bool:
    """
    Check if OAuth polling is active (not cancelled) for a specific user and server.

    Args:
        user_id (str): User ID.
        server_name (str): Server name.

    Returns:
        bool: True if polling is active and not cancelled, False otherwise.
    """
    key = create_poller_key(user_id, server_name)
    if key in active_oauth_pollers:
        return not active_oauth_pollers[key].cancelled
    return False


def create_workload_identity_token(
    client: IdentityClient,
    workload_name: str,
    agentcore_user_id: str,
    callback_urls: list[str],
) -> str:
    """
    Get workload identity token from AgentCore.

    Args:
        client (IdentityClient): AgentCore Identity client.
        workload_name (str): Workload name for AgentCore.
        agentcore_user_id (str): Salted user identifier for AgentCore.
        callback_urls (list[str]): List of allowed OAuth callback URLs.

    Returns:
        str: Workload identity token.

    Raises:
        Exception: If token creation fails.
    """
    try:
        workload_identity = client.create_workload_identity(
            name=workload_name,
            allowed_resource_oauth_2_return_urls=callback_urls,
        )
        workload_identity_name = workload_identity["name"]
    except Exception as e:
        if "already exists" in str(e):
            workload_identity_name = workload_name
            # Update existing workload with callback URLs
            if callback_urls:
                client.update_workload_identity(
                    name=workload_name,
                    allowed_resource_oauth_2_return_urls=callback_urls,
                )
        else:
            raise
    token_response = client.get_workload_access_token(
        workload_identity_name,
        user_id=agentcore_user_id,
    )
    return token_response["workloadAccessToken"]


async def initiate_oauth_flow_with_callback(
    region: str,
    workload_name: str,
    user_id: str,
    server_name: str,
    provider_name: str,
    scopes: list[str],
    callback_url: str,
    on_auth_url_callback: Callable[[str, str], Awaitable[None]],
    on_token_callback: Callable[[str], Awaitable[None]],
    on_timeout_callback: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """
    Initiate OAuth flow using callbacks for auth URL and token.

    Args:
        region (str): AWS region.
        workload_name (str): Workload name for AgentCore.
        user_id (str): User ID.
        server_name (str): MCP server name.
        provider_name (str): OAuth provider name.
        scopes (list[str]): OAuth scopes.
        callback_url (str): OAuth callback URL for AgentCore Identity.
        on_auth_url_callback: Callback function to handle auth URL display (receives auth_url and oauth_verification_code).
        on_token_callback: Callback function to handle token receipt.

    Returns:
        None: Results are delivered via callbacks.

    Raises:
        Exception: If the flow initiation fails.
    """
    # Generate a new random suffix each time to avoid AgentCore token caching
    random_suffix = secrets.token_hex()
    agentcore_user_id = create_agentcore_user_id(user_id, random_suffix)
    client = IdentityClient(region=region)

    # Create or update workload identity with callback URL
    callback_urls = [callback_url] if callback_url else []
    identity_token = await asyncio.to_thread(
        create_workload_identity_token,
        client=client,
        workload_name=workload_name,
        agentcore_user_id=agentcore_user_id,
        callback_urls=callback_urls,
    )

    # The prefix binds the session, and the code is what the person types
    agentcore_user_id_without_last8, oauth_verification_code = split_agentcore_user_id(
        agentcore_user_id
    )

    # Create cancellable token poller with custom_state for session binding
    poller = CancellableTokenPoller(
        func=lambda: client.dp_client.get_resource_oauth2_token(
            resourceCredentialProviderName=provider_name,
            scopes=scopes,
            oauth2Flow="USER_FEDERATION",
            workloadIdentityToken=identity_token,
            customState=agentcore_user_id_without_last8,
            resourceOauth2ReturnUrl=callback_url,
        ).get("accessToken", None),
    )
    key = create_poller_key(user_id, server_name)
    active_oauth_pollers[key] = poller

    async def on_auth_url(auth_url: str) -> None:
        await on_auth_url_callback(auth_url, oauth_verification_code)

    try:
        token = await client.get_token(
            provider_name=provider_name,
            scopes=scopes,
            agent_identity_token=identity_token,
            on_auth_url=on_auth_url,
            auth_flow="USER_FEDERATION",
            callback_url=callback_url,
            custom_state=agentcore_user_id_without_last8,
            token_poller=poller,
        )
    except OAuthPollingCancelled:
        return
    except OAuthPollingTimedOut:
        # The person did not sign in: what was shown for them is cleared.
        if on_timeout_callback:
            await on_timeout_callback()
        return
    finally:
        forget_oauth_poller(key, poller)

    if token:
        await on_token_callback(token)


def forget_oauth_poller(key: str, poller: CancellableTokenPoller) -> None:
    """
    Remove a finished poller from the active ones, if it is still listed.

    A poller cancelled for a new authorization under the same key is
    replaced by the new one, which stays listed when the old one finishes.

    Args:
        key (str): The key the poller was listed under.
        poller (CancellableTokenPoller): The poller that finished.
    """
    if active_oauth_pollers.get(key) is poller:
        del active_oauth_pollers[key]
