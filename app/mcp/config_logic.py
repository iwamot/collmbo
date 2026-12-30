"""
This module provides pure logic functions for MCP configuration.
"""

from collections.abc import Mapping
from typing import TypedDict

DEFAULT_AUTH_SESSION_DURATION_MINUTES = 30
DEFAULT_WORKLOAD_NAME = "Collmbo"
DEFAULT_AGENTCORE_REGION = "us-west-2"


class SharedServer(TypedDict):
    """An MCP server Collmbo calls on behalf of every user."""

    name: str
    url: str
    # Whether the files in the server's tool results go to the thread.
    upload_files: bool


class BearerServer(SharedServer):
    """A shared MCP server that takes a token Collmbo holds."""

    # The environment variable that holds the token.
    token_env: str


def uploads_files(server: dict) -> bool:
    """
    Tell whether the files in a server's tool results go to the thread.

    Args:
        server (dict): The server, as configured.

    Returns:
        bool: True only when `upload_files` is true itself.
    """
    return server.get("upload_files") is True


def agentcore_provider(server: dict) -> str:
    """
    Read the AgentCore Identity provider a server's sign-in goes through.

    Args:
        server (dict): The server, as configured.

    Returns:
        str: The provider's name.

    Raises:
        ValueError: If the server names none.
    """
    provider = server.get("agentcore_provider")
    if not provider:
        raise ValueError(f"Invalid AgentCore provider for server: {server['name']}")
    return provider


def get_oauth_servers_from_config(mcp_config: dict) -> list[dict]:
    """
    Extract servers requiring authentication from configuration.

    Args:
        mcp_config (dict): MCP configuration dictionary.

    Returns:
        list[dict]: List of servers requiring authentication.
    """
    oauth_servers = []
    for server in mcp_config.get("servers", []):
        if server.get("auth_type") == "user_federation":
            oauth_servers.append(server)
    return oauth_servers


def get_oauth_server_from_config(mcp_config: dict, server_index: int) -> dict:
    """
    Get OAuth server configuration by index from config.

    Args:
        mcp_config (dict): MCP configuration dictionary.
        server_index (int): Server index.

    Returns:
        dict: Server configuration, or empty dict if index out of range.
    """
    oauth_servers = get_oauth_servers_from_config(mcp_config)
    if 0 <= server_index < len(oauth_servers):
        return oauth_servers[server_index]
    return {}


def get_oauth_server_index_from_config(
    mcp_config: dict,
    server_name: str,
) -> int | None:
    """
    Get OAuth server index by name from config.

    Args:
        mcp_config (dict): MCP configuration dictionary.
        server_name (str): Server name.

    Returns:
        Optional[int]: Server index, or None if not found.
    """
    oauth_servers = get_oauth_servers_from_config(mcp_config)
    for i, server in enumerate(oauth_servers):
        if server.get("name") == server_name:
            return i
    return None


def get_no_auth_servers_from_config(
    mcp_config: dict,
) -> list[SharedServer]:
    """
    Get servers with auth_type="none" from configuration.

    Args:
        mcp_config (dict): MCP configuration dictionary.

    Returns:
        list[SharedServer]: List of no-auth servers with 'name',
        'url' and 'upload_files' keys.
    """
    servers: list[SharedServer] = []
    for server in mcp_config.get("servers", []):
        if server.get("auth_type") == "none":
            servers.append(
                {
                    "name": server["name"],
                    "url": server["url"],
                    "upload_files": uploads_files(server),
                }
            )
    return servers


def get_bearer_servers_from_config(
    mcp_config: dict,
) -> list[BearerServer]:
    """
    Get servers with auth_type="bearer" from configuration.

    Bearer servers authenticate with a static token that Collmbo holds. The
    token itself is never stored in the config file: each server names the
    environment variable that holds it via "token_env".

    Args:
        mcp_config (dict): MCP configuration dictionary.

    Returns:
        list[BearerServer]: List of bearer servers with 'name',
        'url', 'token_env' and 'upload_files' keys.
    """
    servers: list[BearerServer] = []
    for server in mcp_config.get("servers", []):
        if server.get("auth_type") == "bearer":
            servers.append(
                {
                    "name": server["name"],
                    "url": server["url"],
                    "token_env": server.get("token_env", ""),
                    "upload_files": uploads_files(server),
                }
            )
    return servers


def build_bearer_headers(
    server: BearerServer, env: Mapping[str, str]
) -> dict[str, str] | None:
    """
    Build the Authorization header for a bearer MCP server.

    Args:
        server (BearerServer): Bearer server with a 'token_env' key naming the
            environment variable that holds the token.
        env (Mapping[str, str]): Environment mapping to resolve the token from.

    Returns:
        Optional[dict[str, str]]: A header dict with a bearer Authorization
        header, or None when the token cannot be resolved (missing 'token_env'
        or the named variable is unset/empty).
    """
    token_env = server.get("token_env")
    if not token_env:
        return None
    token = env.get(token_env)
    if not token:
        return None
    return {"Authorization": f"Bearer {token}"}


def normalize_mcp_config(raw_mcp_config: dict | None) -> dict:
    """
    Normalize MCP configuration data with default values.

    A key written without a value (`servers:`), which YAML reads as null,
    means the same as a key left out, whether of the file or of a server.

    Args:
        raw_mcp_config (Optional[dict]): Raw configuration data from YAML, or None.

    Returns:
        dict: Normalized configuration with required keys and default values.
            Every key it has, and every key of its servers, has a value.
    """
    config = _with_values(raw_mcp_config or {})
    return {
        "servers": [_with_values(server) for server in config.get("servers", [])],
        "auth_session_duration_minutes": config.get(
            "auth_session_duration_minutes", DEFAULT_AUTH_SESSION_DURATION_MINUTES
        ),
        "workload_name": config.get("workload_name", DEFAULT_WORKLOAD_NAME),
        "agentcore_region": config.get("agentcore_region", DEFAULT_AGENTCORE_REGION),
        "oauth_callback_url": config.get("oauth_callback_url", ""),
    }


def _with_values(keys: dict) -> dict:
    return {key: value for key, value in keys.items() if value is not None}
