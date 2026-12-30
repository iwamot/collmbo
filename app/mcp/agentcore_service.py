"""
Getting a token from AgentCore Identity.

Its client is boto3, which blocks, so each request is sent from a thread.
"""

import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from bedrock_agentcore.services.identity import IdentityClient, TokenPoller

from app.mcp.agentcore_logic import (
    OAuthPollingTimedOut,
    create_agentcore_user_id,
    read_access_token,
    read_workload_token,
    return_urls,
    says_workload_exists,
    split_agentcore_user_id,
    token_request,
)
from app.mcp.sign_in_service import SignIn

logger = logging.getLogger(__name__)

# OAuth token polling timeout in seconds
OAUTH_POLLING_TIMEOUT_SECONDS = 300
OAUTH_POLLING_INTERVAL_SECONDS = 5


@dataclass
class CancellableTokenPoller(TokenPoller):
    """
    Polls for a token until it arrives, the time runs out, or its sign-in is
    cancelled.

    A cancel takes effect at once, not at the next poll, so a new
    authorization started right after it never runs beside this one.
    """

    # Asks for the token once; None while the person has not authorized yet.
    polling_func: Callable[[], Awaitable[str | None]]
    # The sign-in the token is for.
    sign_in: SignIn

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
                while (token := await self._poll_once()) is None:
                    pass
                return token
        except TimeoutError as error:
            self.sign_in.raise_if_cancelled()
            raise OAuthPollingTimedOut("The authorization timed out") from error

    async def _poll_once(self) -> str | None:
        """Wait a while and ask for the token, unless the sign-in is cancelled."""
        await self.sign_in.wait_for_cancel(OAUTH_POLLING_INTERVAL_SECONDS)
        self.sign_in.raise_if_cancelled()
        token = await self.polling_func()
        self.sign_in.raise_if_cancelled()
        return token


async def set_up_workload(
    client: IdentityClient, workload_name: str, callback_urls: list[str]
) -> None:
    """
    Have a workload identity that allows the callback URLs.

    Args:
        client (IdentityClient): AgentCore Identity client.
        workload_name (str): Workload name for AgentCore.
        callback_urls (list[str]): List of allowed OAuth callback URLs.
    """
    try:
        await asyncio.to_thread(
            client.create_workload_identity,
            name=workload_name,
            allowed_resource_oauth_2_return_urls=callback_urls,
        )
    except Exception as error:
        if not says_workload_exists(error):
            raise
        if callback_urls:
            await asyncio.to_thread(
                client.update_workload_identity,
                name=workload_name,
                allowed_resource_oauth_2_return_urls=callback_urls,
            )


async def get_workload_token(
    client: IdentityClient, workload_name: str, agentcore_user_id: str
) -> str:
    """
    Get the token a workload identity acts for a person with.

    Args:
        client (IdentityClient): AgentCore Identity client.
        workload_name (str): Workload name for AgentCore.
        agentcore_user_id (str): Salted user identifier for AgentCore.

    Returns:
        str: Workload identity token.

    Raises:
        ValueError: If AgentCore Identity gave none.
    """
    response = await asyncio.to_thread(
        client.get_workload_access_token, workload_name, user_id=agentcore_user_id
    )
    token = read_workload_token(response)
    if isinstance(token, ValueError):
        raise token
    return token


async def get_sign_in_token(
    *,
    sign_in: SignIn,
    region: str,
    workload_name: str,
    user_id: str,
    provider_name: str,
    scopes: list[str],
    callback_url: str,
    on_auth_url: Callable[[str, str], Awaitable[None]],
) -> str:
    """
    Get the token a person's sign-in gives.

    Args:
        sign_in (SignIn): The sign-in, under way.
        region (str): AWS region.
        workload_name (str): Workload name for AgentCore.
        user_id (str): User ID.
        provider_name (str): OAuth provider name.
        scopes (list[str]): OAuth scopes.
        callback_url (str): OAuth callback URL for AgentCore Identity.
        on_auth_url: Shows the person the link to sign in with, and its code.

    Returns:
        str: The token.

    Raises:
        OAuthPollingCancelled: If the sign-in was cancelled.
        OAuthPollingTimedOut: If the person did not sign in in time.
    """
    # Generate a new random suffix each time to avoid AgentCore token caching
    random_suffix = secrets.token_hex()
    agentcore_user_id = create_agentcore_user_id(user_id, random_suffix)
    client = IdentityClient(region=region)

    # A token is given only for a workload that allows the callback URL.
    await set_up_workload(client, workload_name, return_urls(callback_url))
    identity_token = await get_workload_token(client, workload_name, agentcore_user_id)
    sign_in.raise_if_cancelled()

    # The prefix binds the session, and the code is what the person types
    agentcore_user_id_without_last8, oauth_verification_code = split_agentcore_user_id(
        agentcore_user_id
    )
    request = token_request(
        provider_name=provider_name,
        scopes=scopes,
        identity_token=identity_token,
        state=agentcore_user_id_without_last8,
        callback_url=callback_url,
    )

    async def ask_for_token() -> str | None:
        response = await asyncio.to_thread(
            client.dp_client.get_resource_oauth2_token, **request
        )
        return read_access_token(response)

    # The client awaits only what is itself an async function, so not a lambda.
    async def show_link(auth_url: str) -> None:
        await on_auth_url(auth_url, oauth_verification_code)

    token = await client.get_token(
        provider_name=provider_name,
        scopes=scopes,
        agent_identity_token=identity_token,
        on_auth_url=show_link,
        auth_flow="USER_FEDERATION",
        callback_url=callback_url,
        custom_state=agentcore_user_id_without_last8,
        token_poller=CancellableTokenPoller(
            polling_func=ask_for_token, sign_in=sign_in
        ),
    )
    logger.info("Token is ready")
    return token
