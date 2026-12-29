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


def create_sign_in_key(user_id: str, server_name: str) -> str:
    """Create a unique key for tracking sign-ins by user and server."""
    return f"{user_id}:{server_name}"
