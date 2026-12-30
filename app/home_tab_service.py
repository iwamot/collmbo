"""
What the Home tab shows, and what is done on it.
"""

import logging
from collections.abc import Awaitable, Callable
from datetime import tzinfo

from cobito import find_time_zone
from slack_sdk.models.views import View
from slack_sdk.web.async_client import AsyncWebClient

from app.attempt import attempt
from app.home_tab_logic import build_home_tab_view, error_to_show, read_time_zone
from app.mcp.config_service import get_mcp_config
from app.mcp.oauth_session_service import expire_old_oauth_sessions
from app.mcp.oauth_sessions import oauth_sessions
from app.mcp.sign_in_service import sign_in_prompts

logger = logging.getLogger(__name__)


async def get_user_timezone(client: AsyncWebClient, user_id: str) -> tzinfo:
    """
    Get user's timezone from Slack API.

    Args:
        client (AsyncWebClient): Slack WebClient instance.
        user_id (str): User ID.

    Returns:
        tzinfo: The person's time zone (UTC if unavailable).
    """
    try:
        user = (await client.users_info(user=user_id)).get("user")
    except Exception:
        logger.debug("Failed to get user timezone", exc_info=True)
        user = None
    return find_time_zone(read_time_zone(user))


async def publish_home_tab(client: AsyncWebClient, user_id: str, view: View) -> None:
    """
    Show a person their Home tab.

    An update that fails is made once more, and only a second failure is
    raised.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        user_id (str): User ID.
        view (View): What the tab shows.
    """
    try:
        await client.views_publish(user_id=user_id, view=view)
    except Exception:
        logger.warning("Failed to update the Home tab; trying again", exc_info=True)
        await client.views_publish(user_id=user_id, view=view)


async def show_home_tab(
    client: AsyncWebClient, user_id: str, error_message: str | None = None
) -> None:
    """
    Show a person's Home tab as things are now.

    Args:
        client (AsyncWebClient): Slack WebClient instance.
        user_id (str): User ID.
        error_message (str | None): What went wrong, if anything did.
    """
    user_tz = await get_user_timezone(client, user_id)
    expire_old_oauth_sessions(user_id)
    view = build_home_tab_view(
        mcp_config=get_mcp_config(),
        user_sign_ins=sign_in_prompts(user_id),
        user_oauth_sessions=oauth_sessions.of(user_id),
        user_tz=user_tz,
        error_message=error_message,
    )
    await publish_home_tab(client, user_id, view)


async def act_on_home_tab(
    client: AsyncWebClient, user_id: str, action: Callable[[], Awaitable[None]]
) -> None:
    """
    Do what a person asked for on the Home tab, and show how things are after.

    An action that fails is told on the tab, above what the person can do
    next. A tab that cannot be updated is not an action that failed.

    Args:
        client (AsyncWebClient): Slack WebClient instance.
        user_id (str): User ID.
        action (Callable[[], Awaitable[None]]): Does it.
    """
    done = await attempt(
        action,
        failure="Failed to do what was asked for on the Home tab",
        level=logging.ERROR,
    )
    await show_home_tab(client, user_id, error_to_show(done))
