"""
Logic functions for building home tab blocks.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo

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
    McpConfig,
    SharedServer,
)
from app.mcp.oauth_tools_logic import (
    OAUTH_URL_FETCHING,
    OAUTH_URL_PROCESSING,
    Session,
)
from app.mcp.sign_in_logic import SignInPrompt

# Shown on the Home tab when what was asked for there failed.
SYSTEM_ERROR_TEXT = "A system error occurred. Please contact your administrator."
ENABLE_MCP_OAUTH_ACTION_PREFIX = "enable_mcp_oauth_"
DISABLE_MCP_OAUTH_ACTION_PREFIX = "disable_mcp_oauth_"
CANCEL_MCP_OAUTH_ACTION_PREFIX = "cancel_mcp_oauth_"


def read_user_id(body: Mapping[str, object]) -> str | None:
    """
    Read who opened the Home tab, or pressed a button of it.

    Args:
        body (Mapping[str, object]): What Slack sent. An event names the
            user by their ID, a press by an object that holds it.

    Returns:
        str | None: The user ID; None when nobody is named.
    """
    user = body.get("user")
    user_id = user.get("id") if isinstance(user, Mapping) else user
    return user_id if isinstance(user_id, str) and user_id else None


def read_action_id(body: dict) -> str:
    """
    Read which button of the Home tab was pressed.

    Args:
        body (dict): The body of Slack's request.

    Returns:
        str: The button's action ID; empty when the body tells of none.
    """
    actions = body.get("actions")
    if not isinstance(actions, list) or not actions:
        return ""
    action_id = actions[0].get("action_id") if isinstance(actions[0], dict) else None
    return action_id if isinstance(action_id, str) else ""


def extract_server_index_from_action_id(
    action_id: str, action_prefix: str
) -> int | ValueError:
    """
    Extract server index from action ID.

    Args:
        action_id (str): Action ID from Slack button.
        action_prefix (str): Action prefix to remove (e.g., "enable_mcp_oauth_", "disable_mcp_oauth_").

    Returns:
        int | ValueError: Server index; or the error, returned rather than
            raised, when the action ID holds none.
    """
    try:
        return int(action_id.replace(action_prefix, ""))
    except ValueError as error:
        return error


def extract_enable_server_index(action_id: str) -> int | ValueError:
    """
    Extract server index from enable OAuth action ID.

    Args:
        action_id (str): Action ID from Slack button.

    Returns:
        int | ValueError: Server index; or the error, returned rather than
            raised, when the action ID holds none.
    """
    return extract_server_index_from_action_id(
        action_id, ENABLE_MCP_OAUTH_ACTION_PREFIX
    )


def extract_disable_server_index(action_id: str) -> int | ValueError:
    """
    Extract server index from disable OAuth action ID.

    Args:
        action_id (str): Action ID from Slack button.

    Returns:
        int | ValueError: Server index; or the error, returned rather than
            raised, when the action ID holds none.
    """
    return extract_server_index_from_action_id(
        action_id, DISABLE_MCP_OAUTH_ACTION_PREFIX
    )


def extract_cancel_server_index(action_id: str) -> int | ValueError:
    """
    Extract server index from cancel OAuth action ID.

    Args:
        action_id (str): Action ID from Slack button.

    Returns:
        int | ValueError: Server index; or the error, returned rather than
            raised, when the action ID holds none.
    """
    return extract_server_index_from_action_id(
        action_id, CANCEL_MCP_OAUTH_ACTION_PREFIX
    )


def read_time_zone(user: object) -> str | None:
    """
    Read the time zone of a Slack user.

    Args:
        user (object): The user, as users.info gives it; None when Slack
            could not be asked.

    Returns:
        str | None: The time zone's name; None when it is not known, as for a
            user who has none, for whom Slack gives null.
    """
    name = user.get("tz") if isinstance(user, Mapping) else None
    return name if isinstance(name, str) and name else None


def format_timestamp(timestamp: int, user_tz: tzinfo) -> str:
    """
    Format timestamp to readable time.

    Args:
        timestamp (int): Unix timestamp to format.
        user_tz (tzinfo): The person's time zone.

    Returns:
        str: Formatted time string.
    """
    try:
        return datetime.fromtimestamp(timestamp, tz=user_tz).strftime("%H:%M:%S")
    except ValueError, TypeError, OSError, OverflowError:
        return ""


def format_server_display(
    server_name: str,
    is_enabled: bool,
    expires_at: int | None = None,
    user_tz: tzinfo = UTC,
) -> str:
    """
    Format server name for display in Home tab.

    Args:
        server_name (str): The server name.
        is_enabled (bool): Whether the server is enabled/authenticated.
        expires_at (Optional[int]): Unix timestamp when the session expires.
        user_tz (tzinfo): The person's time zone.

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


@dataclass(frozen=True)
class PerUserServer:
    """A server a person signs in to, and how things are between them."""

    # Its place among the servers of its kind.
    index: int
    name: str
    # What a sign-in under way shows.
    sign_in: SignInPrompt | None
    session: Session | None


def build_home_tab_blocks(
    mcp_config: McpConfig,
    user_sign_ins: Mapping[str, SignInPrompt],
    user_oauth_sessions: Mapping[str, Session],
    user_tz: tzinfo,
    error_message: str | None = None,
) -> list[Block]:
    """
    Build home tab blocks from configuration and user data.

    Args:
        mcp_config (McpConfig): MCP configuration.
        user_sign_ins (Mapping[str, SignInPrompt]): What the user's sign-ins under way show, indexed by server name.
        user_oauth_sessions (Mapping[str, Session]): User OAuth sessions indexed by server name.
        user_tz (tzinfo): The person's time zone.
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

    shared_servers = [*mcp_config["no_auth_servers"], *mcp_config["bearer_servers"]]
    blocks.extend(build_shared_servers_section(shared_servers))

    mcp_servers = [
        PerUserServer(
            index=index,
            name=server["name"],
            sign_in=user_sign_ins.get(server["name"]),
            session=user_oauth_sessions.get(server["name"]),
        )
        for index, server in enumerate(mcp_config["oauth_servers"])
    ]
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
            user_tz=UTC,  # timezone doesn't matter since no expiry
        )
        blocks.append(SectionBlock(text=MarkdownTextObject(text=server_display)))

    return blocks


def build_oauth_servers_section(
    mcp_servers: Sequence[PerUserServer], user_tz: tzinfo
) -> list[Block]:
    """
    Build section for per-user MCP servers (user_federation).

    Args:
        mcp_servers (Sequence[PerUserServer]): The servers.
        user_tz (tzinfo): The person's time zone.

    Returns:
        List[Block]: Block Kit blocks for auth servers.
    """
    blocks: list[Block] = []

    blocks.append(HeaderBlock(text=PlainTextObject(text="👤 Per-User MCP Servers")))

    for data in mcp_servers:
        index = data.index
        sign_in = data.sign_in
        has_valid_session = data.session is not None
        server_display = format_server_display(
            server_name=data.name,
            is_enabled=has_valid_session,
            expires_at=None if data.session is None else data.session["expires_at"],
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
    mcp_config: McpConfig,
    user_sign_ins: Mapping[str, SignInPrompt],
    user_oauth_sessions: Mapping[str, Session],
    user_tz: tzinfo,
    error_message: str | None = None,
) -> View:
    """
    Build complete home tab view with all blocks.

    Args:
        mcp_config (McpConfig): MCP configuration.
        user_sign_ins (Mapping[str, SignInPrompt]): What the user's sign-ins under way show, indexed by server name.
        user_oauth_sessions (Mapping[str, Session]): User OAuth sessions indexed by server name.
        user_tz (tzinfo): The person's time zone.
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


def error_to_show(done: Exception | None) -> str | None:
    """
    Say what the Home tab tells of what a person asked for on it.

    Args:
        done (Exception | None): What it failed with, if it failed.

    Returns:
        str | None: The error to show, or None when there is none.
    """
    return None if done is None else SYSTEM_ERROR_TEXT
