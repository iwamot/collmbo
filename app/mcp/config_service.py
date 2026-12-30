"""
What the MCP configuration says.
"""

from functools import cache
from pathlib import Path

import yaml

from app.mcp.config_logic import (
    BearerServer,
    SharedServer,
    get_bearer_servers_from_config,
    get_no_auth_servers_from_config,
    get_oauth_server_from_config,
    get_oauth_server_index_from_config,
    normalize_mcp_config,
)

CONFIG_FILE_PATH = "config/mcp.yml"


@cache
def read_mcp_config() -> dict | None:
    """
    Read the configuration file, once for the whole process.

    Returns:
        dict | None: What it says; None when there is none or it is empty.
    """
    path = Path(CONFIG_FILE_PATH)
    if not path.exists():
        return None
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def get_mcp_config() -> dict:
    """
    Get the MCP configuration.

    Returns:
        dict: The configuration, with default values.
    """
    return normalize_mcp_config(read_mcp_config())


def get_no_auth_servers() -> list[SharedServer]:
    """
    Get no-auth MCP servers from configuration.

    Returns:
        list[SharedServer]: List of no-auth server configurations.
    """
    config = get_mcp_config()
    return get_no_auth_servers_from_config(config)


def get_bearer_servers() -> list[BearerServer]:
    """
    Get bearer MCP servers from configuration.

    Returns:
        list[BearerServer]: List of bearer server configurations.
    """
    config = get_mcp_config()
    return get_bearer_servers_from_config(config)


def get_oauth_server(server_index: int) -> dict:
    """
    Get OAuth server configuration by index.

    Args:
        server_index (int): Server index.

    Returns:
        dict: Server configuration, or empty dict if index out of range.
    """
    config = get_mcp_config()
    return get_oauth_server_from_config(config, server_index)


def get_oauth_server_index(server_name: str) -> int | None:
    """
    Get OAuth server index by name.

    Args:
        server_name (str): Server name.

    Returns:
        Optional[int]: Server index, or None if not found.
    """
    config = get_mcp_config()
    return get_oauth_server_index_from_config(config, server_name)


def get_workload_name() -> str:
    """
    Get workload name from configuration.

    Returns:
        str: Workload name.
    """
    config = get_mcp_config()
    return config["workload_name"]


def get_agentcore_region() -> str:
    """
    Get AgentCore region from global configuration.

    Returns:
        str: AgentCore region for OAuth MCP servers.
    """
    config = get_mcp_config()
    return config["agentcore_region"]


def get_auth_session_duration_minutes() -> int:
    """
    Get auth session duration in minutes from configuration.

    Returns:
        int: Auth session duration in minutes.
    """
    config = get_mcp_config()
    return config["auth_session_duration_minutes"]


def get_oauth_callback_url() -> str:
    """
    Get OAuth callback URL from configuration.

    Returns:
        str: OAuth callback URL for AgentCore Identity.
    """
    config = get_mcp_config()
    return config["oauth_callback_url"]
