"""
Logic functions for AgentCore Identity integration.
"""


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


def poll_outcome(
    token: str | None, *, cancelled: bool
) -> str | OAuthPollingCancelled | None:
    """
    Decide how waiting for a token ends, if it does.

    Args:
        token (str | None): The token, once the person has authorized.
        cancelled (bool): Whether the sign-in was cancelled.

    Returns:
        str | OAuthPollingCancelled | None: The token, or what to raise
            instead; None to go on waiting. A cancelled sign-in gives no
            token, even one that has arrived.
    """
    if cancelled:
        return OAuthPollingCancelled("The sign-in was cancelled")
    return token


def out_of_time(*, cancelled: bool) -> OAuthPollingCancelled | OAuthPollingTimedOut:
    """
    Decide what to raise when the time to authorize is over.

    Args:
        cancelled (bool): Whether the sign-in was cancelled.

    Returns:
        OAuthPollingCancelled | OAuthPollingTimedOut: The error. A cancelled
            sign-in is not one the person was late for.
    """
    if cancelled:
        return OAuthPollingCancelled("The sign-in was cancelled")
    return OAuthPollingTimedOut("The authorization timed out")


def return_urls(callback_url: str) -> list[str]:
    """
    List the URLs a sign-in may return to.

    Args:
        callback_url (str): The configured URL, empty when there is none.

    Returns:
        list[str]: The URLs.
    """
    return [callback_url] if callback_url else []
