"""
Logic functions for building home tab blocks.
"""

from collections.abc import Sequence
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from slack_sdk.models.blocks import (
    ActionsBlock,
    Block,
    ButtonElement,
    HeaderBlock,
    SectionBlock,
)
from slack_sdk.models.blocks.basic_components import MarkdownTextObject, PlainTextObject
from slack_sdk.models.views import View

from app.mcp.config_logic import (
    SharedServer,
    get_bearer_servers_from_config,
    get_no_auth_servers_from_config,
    get_oauth_servers_from_config,
)
from app.mcp.oauth_tools_logic import OAUTH_URL_FETCHING, OAUTH_URL_PROCESSING
from app.mcp.sign_in_logic import SignInPrompt

# Shown on the Home tab when what was asked for there failed.
SYSTEM_ERROR_TEXT = "A system error occurred. Please contact your administrator."
ENABLE_MCP_OAUTH_ACTION_PREFIX = "enable_mcp_oauth_"
DISABLE_MCP_OAUTH_ACTION_PREFIX = "disable_mcp_oauth_"
CANCEL_MCP_OAUTH_ACTION_PREFIX = "cancel_mcp_oauth_"


def extract_server_index_from_action_id(action_id: str, action_prefix: str) -> int:
    """
    Extract server index from action ID.

    Args:
        action_id (str): Action ID from Slack button.
        action_prefix (str): Action prefix to remove (e.g., "enable_mcp_oauth_", "disable_mcp_oauth_").

    Returns:
        int: Server index.
    """
    return int(action_id.replace(action_prefix, ""))


def extract_enable_server_index(action_id: str) -> int:
    """
    Extract server index from enable OAuth action ID.

    Args:
        action_id (str): Action ID from Slack button.

    Returns:
        int: Server index.
    """
    return extract_server_index_from_action_id(
        action_id, ENABLE_MCP_OAUTH_ACTION_PREFIX
    )


def extract_disable_server_index(action_id: str) -> int:
    """
    Extract server index from disable OAuth action ID.

    Args:
        action_id (str): Action ID from Slack button.

    Returns:
        int: Server index.
    """
    return extract_server_index_from_action_id(
        action_id, DISABLE_MCP_OAUTH_ACTION_PREFIX
    )


def extract_cancel_server_index(action_id: str) -> int:
    """
    Extract server index from cancel OAuth action ID.

    Args:
        action_id (str): Action ID from Slack button.

    Returns:
        int: Server index.
    """
    return extract_server_index_from_action_id(
        action_id, CANCEL_MCP_OAUTH_ACTION_PREFIX
    )


def read_time_zone(user: dict | None) -> str:
    """
    Read the time zone of a Slack user.

    Args:
        user (dict | None): The user, as users.info gives it; None when Slack
            could not be asked.

    Returns:
        str: The time zone's name; UTC when it is not known, as for a user who
            has none, for whom Slack gives null.
    """
    return (user or {}).get("tz") or "UTC"


def format_timestamp(timestamp: int, user_tz: str) -> str:
    """
    Format timestamp to readable time.

    Args:
        timestamp (int): Unix timestamp to format.
        user_tz (str): User's timezone string.

    Returns:
        str: Formatted time string.
    """
    try:
        dt = datetime.fromtimestamp(timestamp, tz=UTC)
        try:
            user_timezone = ZoneInfo(user_tz)
        except ZoneInfoNotFoundError, AttributeError:
            user_timezone = UTC
        dt = dt.astimezone(user_timezone)
        return dt.strftime("%H:%M:%S")
    except ValueError, TypeError, OSError:
        return ""


def format_server_display(
    server_name: str,
    is_enabled: bool,
    expires_at: int | None = None,
    user_tz: str = "UTC",
) -> str:
    """
    Format server name for display in Home tab.

    Args:
        server_name (str): The server name.
        is_enabled (bool): Whether the server is enabled/authenticated.
        expires_at (Optional[int]): Unix timestamp when the session expires.
        user_tz (str): User's timezone string.

    Returns:
        str: Formatted server display string with bold if enabled and expiry time if available.
    """
    if not is_enabled:
        return server_name

    # Enabled servers are shown in bold
    if expires_at:
        expiry_time = format_timestamp(expires_at, user_tz)
        return f"*{server_name}* (expires at {expiry_time})"
    return f"*{server_name}*"


def build_home_tab_blocks(
    mcp_config: dict,
    user_sign_ins: dict[str, SignInPrompt],
    user_oauth_sessions: dict[str, dict],
    user_tz: str,
    error_message: str | None = None,
) -> list[Block]:
    """
    Build home tab blocks from configuration and user data.

    Args:
        mcp_config (dict): MCP configuration.
        user_sign_ins (dict): What the user's sign-ins under way show, indexed by server name.
        user_oauth_sessions (dict): User OAuth sessions indexed by server name.
        user_tz (str): User's timezone string.
        error_message (str, optional): Error message to display above the rest.

    Returns:
        List[Block]: List of Block Kit blocks.
    """
    blocks: list[Block] = []

    if error_message:
        blocks.append(
            SectionBlock(
                text=MarkdownTextObject(text=f":warning: *Error:* {error_message}")
            )
        )

    no_auth_servers = get_no_auth_servers_from_config(mcp_config)
    bearer_servers = get_bearer_servers_from_config(mcp_config)
    blocks.extend(build_shared_servers_section(no_auth_servers + bearer_servers))

    mcp_servers = []
    oauth_servers = get_oauth_servers_from_config(mcp_config)

    for index, server in enumerate(oauth_servers):
        server_name = server["name"]
        sign_in = user_sign_ins.get(server_name)
        session_data = user_oauth_sessions.get(server_name)
        has_valid_session = server_name in user_oauth_sessions

        mcp_servers.append(
            {
                "index": index,
                "server": server,
                "sign_in": sign_in,
                "session_data": session_data,
                "has_valid_session": has_valid_session,
            }
        )

    if mcp_servers:
        blocks.extend(build_oauth_servers_section(mcp_servers, user_tz))

    return blocks


def build_shared_servers_section(
    mcp_servers: Sequence[SharedServer],
) -> list[Block]:
    """
    Build section for shared MCP servers (none and bearer).

    These servers are authenticated by Collmbo itself (or need no auth), so
    they are available to every user without a per-user sign-in.

    Args:
        mcp_servers (Sequence[SharedServer]): List of shared MCP server info.

    Returns:
        List[Block]: Block Kit blocks for shared servers.
    """
    blocks: list[Block] = []

    blocks.append(HeaderBlock(text=PlainTextObject(text="👥 Shared MCP Servers")))

    if not mcp_servers:
        blocks.append(
            SectionBlock(text=MarkdownTextObject(text="No servers configured."))
        )
        return blocks

    for server in mcp_servers:
        # Shared servers are always active, so they're always enabled
        server_display = format_server_display(
            server_name=server["name"],
            is_enabled=True,
            expires_at=None,
            user_tz="UTC",  # timezone doesn't matter since no expiry
        )
        blocks.append(SectionBlock(text=MarkdownTextObject(text=server_display)))

    return blocks


def build_oauth_servers_section(mcp_servers: list[dict], user_tz: str) -> list[Block]:
    """
    Build section for per-user MCP servers (user_federation).

    Args:
        mcp_servers (List[dict]): List of server data with authentication status.
        user_tz (str): User's timezone string.

    Returns:
        List[Block]: Block Kit blocks for auth servers.
    """
    blocks: list[Block] = []

    blocks.append(HeaderBlock(text=PlainTextObject(text="👤 Per-User MCP Servers")))

    for data in mcp_servers:
        index = data["index"]
        server = data["server"]
        sign_in = data["sign_in"]
        session_data = data["session_data"]
        has_valid_session = data["has_valid_session"]

        server_name = server["name"]

        # Use format_server_display for consistent formatting
        expires_at = session_data.get("expires_at") if session_data else None
        server_display = format_server_display(
            server_name=server_name,
            is_enabled=has_valid_session,
            expires_at=expires_at,
            user_tz=user_tz,
        )

        blocks.append(SectionBlock(text=MarkdownTextObject(text=server_display)))

        if has_valid_session:
            blocks.append(
                ActionsBlock(
                    elements=[
                        ButtonElement(
                            text=PlainTextObject(text="Disable"),
                            action_id=f"{DISABLE_MCP_OAUTH_ACTION_PREFIX}{index}",
                        )
                    ]
                )
            )
        elif sign_in is None:
            blocks.append(
                ActionsBlock(
                    elements=[
                        ButtonElement(
                            text=PlainTextObject(text="Enable"),
                            action_id=f"{ENABLE_MCP_OAUTH_ACTION_PREFIX}{index}",
                            style="primary",
                        )
                    ]
                )
            )
        elif sign_in.url == OAUTH_URL_FETCHING:
            blocks.append(
                SectionBlock(text=MarkdownTextObject(text="⏳ Fetching tools..."))
            )
        elif sign_in.url == OAUTH_URL_PROCESSING:
            blocks.append(
                SectionBlock(text=MarkdownTextObject(text="⏳ Please wait..."))
            )
            blocks.append(
                ActionsBlock(
                    elements=[
                        ButtonElement(
                            text=PlainTextObject(text="Cancel"),
                            action_id=f"{CANCEL_MCP_OAUTH_ACTION_PREFIX}{index}",
                        )
                    ]
                )
            )
        else:
            auth_text = (
                f"🔗 <{sign_in.url}|Click to authorize> / Code: `{sign_in.code}`"
            )
            blocks.append(SectionBlock(text=MarkdownTextObject(text=auth_text)))
            blocks.append(
                ActionsBlock(
                    elements=[
                        ButtonElement(
                            text=PlainTextObject(text="Cancel"),
                            action_id=f"{CANCEL_MCP_OAUTH_ACTION_PREFIX}{index}",
                        )
                    ]
                )
            )

    return blocks


def build_home_tab_view(
    mcp_config: dict,
    user_sign_ins: dict[str, SignInPrompt],
    user_oauth_sessions: dict[str, dict],
    user_tz: str,
    error_message: str | None = None,
) -> View:
    """
    Build complete home tab view with all blocks.

    Args:
        mcp_config (dict): MCP configuration.
        user_sign_ins (dict): What the user's sign-ins under way show, indexed by server name.
        user_oauth_sessions (dict): User OAuth sessions indexed by server name.
        user_tz (str): User's timezone string.
        error_message (str, optional): Error message to display.

    Returns:
        View: Complete home tab view.
    """
    blocks = build_home_tab_blocks(
        mcp_config,
        user_sign_ins,
        user_oauth_sessions,
        user_tz,
        error_message,
    )
    return View(type="home", blocks=blocks)
