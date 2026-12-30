"""
What the MCP configuration says.
"""

import logging
from functools import cache
from pathlib import Path

import yaml

from app.mcp.config_logic import (
    McpConfig,
    OAuthServer,
    oauth_server_at,
    oauth_server_place,
    read_config,
)

CONFIG_FILE_PATH = "config/mcp.yml"

logger = logging.getLogger(__name__)


def read_config_file() -> object:
    """
    Read the configuration file.

    Returns:
        object: What it says; None when there is none or it is empty.
    """
    path = Path(CONFIG_FILE_PATH)
    if not path.exists():
        return None
    return yaml.safe_load(path.read_text(encoding="utf-8"))


@cache
def get_mcp_config() -> McpConfig:
    """
    Get the MCP configuration, read once for the whole process.

    Returns:
        McpConfig: The configuration. What of it cannot be used is logged.
    """
    config = read_config(read_config_file())
    for problem in config["problems"]:
        logger.warning("%s: %s", CONFIG_FILE_PATH, problem)
    return config


def get_oauth_server(server_index: int) -> OAuthServer:
    """
    Get an OAuth server by its place.

    Args:
        server_index (int): Server index.

    Returns:
        OAuthServer: The server.

    Raises:
        ValueError: If there is none there, as when a button is pressed that
            was shown before the configuration changed.
    """
    server = oauth_server_at(get_mcp_config()["oauth_servers"], server_index)
    if isinstance(server, ValueError):
        raise server
    return server


def get_oauth_server_index(server_name: str) -> int | None:
    """
    Get the place of an OAuth server by its name.

    Args:
        server_name (str): Server name.

    Returns:
        int | None: Server index, or None if not found.
    """
    return oauth_server_place(get_mcp_config()["oauth_servers"], server_name)
