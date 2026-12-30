"""
Logic functions for AgentCore Identity integration.
"""

from collections.abc import Mapping


def create_agentcore_user_id(slack_user_id: str, random_suffix: str) -> str:
    """
    Generate user ID for AgentCore Identity with random suffix.

    Args:
        slack_user_id (str): The Slack user ID.
        random_suffix (str): Random suffix to ensure uniqueness and avoid caching.

    Returns:
        str: User ID for AgentCore in format: {slack_user_id}_{random_suffix}.
    """
    return f"{slack_user_id}_{random_suffix}"


def split_agentcore_user_id(agentcore_user_id: str) -> tuple[str, str]:
    """
    Split an AgentCore user ID into the state that travels through the
    browser and the verification code shown in Slack.

    The callback app joins the two back into the user ID, so the code never
    travels with the state.

    Args:
        agentcore_user_id (str): A user ID from create_agentcore_user_id.

    Returns:
        tuple[str, str]: The ID without its last 8 characters, and those 8
            characters as the verification code.
    """
    return agentcore_user_id[:-8], agentcore_user_id[-8:]


def says_workload_exists(error: Exception) -> bool:
    """
    Tell whether creating a workload identity failed because there is one.

    Args:
        error (Exception): What AgentCore Identity's client raised.

    Returns:
        bool: True if a workload identity of the name exists.
    """
    return "already exists" in str(error)


class OAuthPollingCancelled(Exception):
    """The authorization was cancelled before its token arrived."""


class OAuthPollingTimedOut(Exception):
    """
    The person did not authorize in time.

    Named apart from a call that timed out, such as showing the sign-in link,
    which is a failure and not the person's delay.
    """


def return_urls(callback_url: str) -> list[str]:
    """
    List the URLs a sign-in may return to.

    Args:
        callback_url (str): The configured URL, empty when there is none.

    Returns:
        list[str]: The URLs.
    """
    return [callback_url] if callback_url else []


def read_workload_token(response: object) -> str | ValueError:
    """
    Read the token a workload identity acts for a person with.

    Args:
        response (object): What GetWorkloadAccessTokenForUserId answered.

    Returns:
        str | ValueError: The token; or the error, returned rather than
            raised, when the answer holds none.
    """
    token = _text_of(response, "workloadAccessToken")
    if token is None:
        return ValueError("AgentCore Identity gave no workload access token")
    return token


def read_access_token(response: object) -> str | None:
    """
    Read the token a person's sign-in gives.

    Args:
        response (object): What GetResourceOauth2Token answered.

    Returns:
        str | None: The token; None while the person has not authorized yet.
    """
    return _text_of(response, "accessToken")


def _text_of(response: object, key: str) -> str | None:
    """Read a text of an answer; None when it holds none."""
    text = response.get(key) if isinstance(response, Mapping) else None
    return text if isinstance(text, str) and text else None


def token_request(
    *,
    provider_name: str,
    scopes: list[str],
    identity_token: str,
    state: str,
    callback_url: str,
) -> dict:
    """
    Build the request that asks AgentCore Identity for a person's token.

    Args:
        provider_name (str): OAuth provider name.
        scopes (list[str]): OAuth scopes.
        identity_token (str): The person's workload identity token.
        state (str): The state that travels through the browser.
        callback_url (str): The configured URL, empty when there is none.

    Returns:
        dict: The arguments of GetResourceOauth2Token, which takes no empty
            URL.
    """
    request = {
        "resourceCredentialProviderName": provider_name,
        "scopes": scopes,
        "oauth2Flow": "USER_FEDERATION",
        "workloadIdentityToken": identity_token,
        "customState": state,
    }
    if callback_url:
        request["resourceOauth2ReturnUrl"] = callback_url
    return request


def did_not_sign_in(error: Exception, *, cancelled: bool) -> bool:
    """
    Tell whether a sign-in ended because the person did not sign in.

    A person who cancels or does not sign in in time is no failure, and
    neither is what fails once they have cancelled.

    Args:
        error (Exception): What the sign-in ended with.
        cancelled (bool): Whether the person had cancelled it.

    Returns:
        bool: True if it is no failure.
    """
    return cancelled or isinstance(error, OAuthPollingCancelled | OAuthPollingTimedOut)
