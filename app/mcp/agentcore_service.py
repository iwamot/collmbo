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
    OAuthPollingCancelled,
    create_agentcore_user_id,
    out_of_time,
    poll_outcome,
    return_urls,
    says_workload_exists,
    split_agentcore_user_id,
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
                outcome = None
                while outcome is None:
                    await self.sign_in.wait_for_cancel(OAUTH_POLLING_INTERVAL_SECONDS)
                    outcome = poll_outcome(None, cancelled=self.sign_in.cancelled)
                    if outcome is None:
                        token = await self.polling_func()
                        outcome = poll_outcome(token, cancelled=self.sign_in.cancelled)
        except TimeoutError:
            outcome = out_of_time(cancelled=self.sign_in.cancelled)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


async def create_workload_identity_token(
    client: IdentityClient,
    workload_name: str,
    agentcore_user_id: str,
    callback_urls: list[str],
) -> str:
    """
    Get workload identity token from AgentCore.

    A token is given only for a workload that allows the callback URLs.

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
        created = await asyncio.to_thread(
            client.create_workload_identity,
            name=workload_name,
            allowed_resource_oauth_2_return_urls=callback_urls,
        )
        workload_identity_name = created["name"]
    except Exception as e:
        if says_workload_exists(e):
            workload_identity_name = workload_name
            # Update existing workload with callback URLs
            if callback_urls:
                await asyncio.to_thread(
                    client.update_workload_identity,
                    name=workload_name,
                    allowed_resource_oauth_2_return_urls=callback_urls,
                )
        else:
            raise
    response = await asyncio.to_thread(
        client.get_workload_access_token,
        workload_identity_name,
        user_id=agentcore_user_id,
    )
    return response["workloadAccessToken"]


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

    # Create or update workload identity with callback URL
    callback_urls = return_urls(callback_url)
    identity_token = await create_workload_identity_token(
        client=client,
        workload_name=workload_name,
        agentcore_user_id=agentcore_user_id,
        callback_urls=callback_urls,
    )
    if sign_in.cancelled:
        raise OAuthPollingCancelled("The sign-in was cancelled")

    # The prefix binds the session, and the code is what the person types
    agentcore_user_id_without_last8, oauth_verification_code = split_agentcore_user_id(
        agentcore_user_id
    )

    async def ask_for_token() -> str | None:
        response = await asyncio.to_thread(
            client.dp_client.get_resource_oauth2_token,
            resourceCredentialProviderName=provider_name,
            scopes=scopes,
            oauth2Flow="USER_FEDERATION",
            workloadIdentityToken=identity_token,
            customState=agentcore_user_id_without_last8,
            resourceOauth2ReturnUrl=callback_url,
        )
        return response.get("accessToken")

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
