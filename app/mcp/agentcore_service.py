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
    create_sign_in_key,
    split_agentcore_user_id,
)

logger = logging.getLogger(__name__)

# OAuth token polling timeout in seconds
OAUTH_POLLING_TIMEOUT_SECONDS = 300
OAUTH_POLLING_INTERVAL_SECONDS = 5

# The sign-ins under way, by the person and the server.
active_sign_ins: dict[str, SignIn] = {}


class OAuthPollingCancelled(Exception):
    """The authorization was cancelled before its token arrived."""


class OAuthPollingTimedOut(Exception):
    """The person did not authorize in time."""


class SignIn:
    """
    One sign-in of a person to a server, from the press of Enable on.

    It is under way until it ends or is cancelled, and one that was cancelled
    stays so, however far it had got. Each step asks the sign-in it belongs
    to, not whether the person has one under way: they may have cancelled it
    and started another since.
    """

    def __init__(self, key: str) -> None:
        """
        Args:
            key (str): What `create_sign_in_key` gives for the person and
                the server.
        """
        self.key = key
        self._cancelled = asyncio.Event()

    @property
    def cancelled(self) -> bool:
        """Whether the sign-in was cancelled."""
        return self._cancelled.is_set()

    def cancel(self) -> None:
        """Cancel the sign-in."""
        self._cancelled.set()

    async def cancelled_within(self, seconds: float) -> bool:
        """
        Wait for the sign-in to be cancelled.

        Args:
            seconds (float): How long to wait at most.

        Returns:
            bool: True as soon as it is cancelled, False if the time ran out.
        """
        try:
            async with asyncio.timeout(seconds):
                await self._cancelled.wait()
        except TimeoutError:
            return False
        return True


class CancellableTokenPoller(TokenPoller):
    """
    Polls for a token until it arrives, the time runs out, or its sign-in is
    cancelled.

    A cancel takes effect at once, not at the next poll, so a new
    authorization started right after it never runs beside this one.
    """

    def __init__(self, func: Callable[[], str | None], sign_in: SignIn) -> None:
        """
        Args:
            func (Callable[[], str | None]): Asks for the token once; None
                while the person has not authorized yet.
            sign_in (SignIn): The sign-in the token is for.
        """
        self.polling_func = func
        self.sign_in = sign_in

    async def poll_for_token(self) -> str:
        """
        Poll for the token.

        Returns:
            str: The token.

        Raises:
            OAuthPollingCancelled: If the sign-in was cancelled.
            OAuthPollingTimedOut: If no token arrived in
                OAUTH_POLLING_TIMEOUT_SECONDS.
        """
        try:
            async with asyncio.timeout(OAUTH_POLLING_TIMEOUT_SECONDS):
                while True:
                    if await self.sign_in.cancelled_within(
                        OAUTH_POLLING_INTERVAL_SECONDS
                    ):
                        raise OAuthPollingCancelled
                    # The AgentCore Identity client is boto3, which blocks.
                    token = await asyncio.to_thread(self.polling_func)
                    if self.sign_in.cancelled:
                        raise OAuthPollingCancelled
                    if token is not None:
                        logger.info("Token is ready")
                        return token
        except TimeoutError as error:
            if self.sign_in.cancelled:
                raise OAuthPollingCancelled from error
            logger.info(
                "Authorization timed out after %d seconds",
                OAUTH_POLLING_TIMEOUT_SECONDS,
            )
            # Named apart from a call that timed out, such as showing the
            # sign-in link, which is a failure and not the person's delay.
            raise OAuthPollingTimedOut from error


def start_sign_in(user_id: str, server_name: str) -> SignIn:
    """
    Start a person's sign-in to a server, in place of one still under way.

    Args:
        user_id (str): User ID.
        server_name (str): Server name.

    Returns:
        SignIn: The sign-in, under way until `end_sign_in`.
    """
    cancel_sign_in(user_id, server_name)
    sign_in = SignIn(create_sign_in_key(user_id, server_name))
    active_sign_ins[sign_in.key] = sign_in
    return sign_in


def cancel_sign_in(user_id: str, server_name: str) -> None:
    """
    Cancel a person's sign-in to a server, if one is under way.

    Args:
        user_id (str): User ID.
        server_name (str): Server name.
    """
    sign_in = active_sign_ins.pop(create_sign_in_key(user_id, server_name), None)
    if sign_in is not None:
        sign_in.cancel()


def cancel_all_sign_ins() -> None:
    """Cancel every sign-in under way."""
    for sign_in in active_sign_ins.values():
        sign_in.cancel()
    active_sign_ins.clear()


def end_sign_in(sign_in: SignIn) -> None:
    """
    End a sign-in, which nothing cancels any more.

    One that was cancelled can end after the person has started another,
    which stays under way.

    Args:
        sign_in (SignIn): The sign-in that ended.
    """
    if active_sign_ins.get(sign_in.key) is sign_in:
        del active_sign_ins[sign_in.key]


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
    sign_in: SignIn,
    region: str,
    workload_name: str,
    user_id: str,
    provider_name: str,
    scopes: list[str],
    callback_url: str,
    on_auth_url_callback: Callable[[str, str], Awaitable[None]],
    on_token_callback: Callable[[str], Awaitable[None]],
    on_timeout_callback: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """
    Initiate OAuth flow using callbacks for auth URL and token.

    The sign-in has ended by the time the token is handed over or this
    returns. Once it is cancelled, no callback is called.

    Args:
        sign_in (SignIn): The sign-in, under way.
        region (str): AWS region.
        workload_name (str): Workload name for AgentCore.
        user_id (str): User ID.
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
    try:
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
        if sign_in.cancelled:
            return

        # The prefix binds the session, and the code is what the person types
        agentcore_user_id_without_last8, oauth_verification_code = (
            split_agentcore_user_id(agentcore_user_id)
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
            sign_in=sign_in,
        )

        async def on_auth_url(auth_url: str) -> None:
            await on_auth_url_callback(auth_url, oauth_verification_code)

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
        end_sign_in(sign_in)

    if token:
        await on_token_callback(token)
