"""
Logic functions for OAuth session management.
"""

from app.mcp.tools_logic import (
    AUTH_TYPE_ABBREVIATIONS,
    MCP_TOOL_NAME_SEPARATOR,
)


def is_session_not_expired(session: dict | None, timestamp: int) -> bool:
    """
    Check if authentication session has not expired.

    Args:
        session (Optional[dict]): Session data.
        timestamp (int): Unix timestamp to compare against expiration.

    Returns:
        bool: True if session exists and has not expired, False otherwise.
    """
    if not session or "expires_at" not in session:
        return False
    return timestamp < session["expires_at"]


def create_bearer_auth_headers(
    token: str,
    additional_headers: dict[str, str] | None = None,
) -> dict[str, str]:
    """
    Create authorization headers for Bearer token authentication.

    Args:
        token (str): OAuth access token.
        additional_headers (Optional[dict[str, str]]): Additional headers from server config.

    Returns:
        dict[str, str]: HTTP headers with Bearer authorization and additional headers.
    """
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    # Add additional headers if provided
    if additional_headers:
        headers.update(additional_headers)

    return headers


def parse_mcp_tool_name(tool_name: str) -> tuple[str, str, int]:
    """
    Parse a classic MCP tool name to extract its components.

    Args:
        tool_name (str): Classic tool name in format
        "{auth_abbrev}_{server_index}_{spec_name}".

    Only a name `build_mcp_tool_name` makes is read: the server index is
    written as it does, in ASCII digits with no sign, padding, or leading
    zero, so no two names read as the same tool.

    Returns:
        tuple[str, str, int]: Original spec name, auth type, and server index.
        Returns ("", "", -1) if tool name format is invalid.
    """
    parts = tool_name.split(MCP_TOOL_NAME_SEPARATOR)
    if len(parts) < 3:
        return "", "", -1
    abbreviation_to_auth_type = {v: k for k, v in AUTH_TYPE_ABBREVIATIONS.items()}
    auth_type = abbreviation_to_auth_type.get(parts[0])
    index = parts[1]
    if auth_type is None or not (index.isascii() and index.isdigit()):
        return "", "", -1
    if index != str(int(index)):
        return "", "", -1
    # Everything after the server index is the original spec name.
    return MCP_TOOL_NAME_SEPARATOR.join(parts[2:]), auth_type, int(index)
