"""
This module is the entry point for Collmbo, the Slack chatbot.

It initializes the Slack Bolt app, sets up signal handlers for graceful shutdown,
and runs the Socket Mode handler on an asyncio event loop.
"""

import asyncio
import logging
import os
import re
import signal
import warnings

from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.app.async_app import AsyncApp
from slack_bolt.context.ack.async_ack import AsyncAck

from app.bolt_listeners import (
    SHUTDOWN_TEXT,
    handle_app_home_opened,
    handle_cancel_mcp_oauth_action,
    handle_disable_mcp_oauth_action,
    handle_enable_mcp_oauth_action,
    respond_to_new_post,
)
from app.bolt_logic import append_rate_limit_retry_handler
from app.bolt_middlewares import before_authorize, set_locale
from app.env import SLACK_APP_LOG_LEVEL, USE_SLACK_LOCALE
from app.mcp.agentcore_service import shutdown_all_oauth_pollers
from app.mcp.shared_tools_service import start_shared_mcp_tools_refresh_loop
from app.slack_stream_service import close_open_streams

logger = logging.getLogger(__name__)


async def main() -> None:
    """
    Main entry point for Collmbo, the Slack chatbot application.

    Args:
        slack_bot_token (str): The Slack bot token for authentication.
        slack_app_token (str): The Slack app token for Socket Mode.

    Returns:
        None
    """
    logging.basicConfig(level=SLACK_APP_LOG_LEVEL)

    # Suppress litellm's PydanticSerializationUnexpectedValue warnings
    # https://github.com/BerriAI/litellm/issues/17631
    warnings.filterwarnings("ignore", message="Pydantic serializer warnings")

    app = create_bolt_app(os.environ["SLACK_BOT_TOKEN"], USE_SLACK_LOCALE)
    append_rate_limit_retry_handler(app.client.retry_handlers, 2)

    refresh = await start_shared_mcp_tools_refresh_loop()

    slack_handler = AsyncSocketModeHandler(app, os.environ["SLACK_APP_TOKEN"])
    await slack_handler.connect_async()
    await wait_for_shutdown_signal()
    shutdown_all_oauth_pollers()
    refresh.cancel()
    try:
        await slack_handler.close_async()
    except Exception:
        logger.debug("Failed to close slack handler", exc_info=True)
    # Bolt runs the listeners as untracked tasks, so the replies in flight are
    # cancelled when the loop closes and never reach their own cleanup. Their
    # messages are closed here instead, while there is still a loop.
    await close_open_streams(markdown_text=SHUTDOWN_TEXT)


def create_bolt_app(slack_bot_token: str, use_slack_locale: bool) -> AsyncApp:
    """
    Create and configure a Slack Bolt app instance.

    Args:
        slack_bot_token (str): The Slack bot token for authentication.
        use_slack_locale (bool): Whether to use Slack's locale preference.

    Returns:
        AsyncApp: The configured Slack Bolt app instance.
    """
    app = AsyncApp(
        token=slack_bot_token,
        before_authorize=before_authorize,
        process_before_response=True,
    )
    app.event("message")(ack=just_ack, lazy=[respond_to_new_post])
    app.event("app_home_opened")(ack=just_ack, lazy=[handle_app_home_opened])

    app.action(re.compile(r"enable_mcp_oauth_\d+"))(
        ack=just_ack, lazy=[handle_enable_mcp_oauth_action]
    )
    app.action(re.compile(r"disable_mcp_oauth_\d+"))(
        ack=just_ack, lazy=[handle_disable_mcp_oauth_action]
    )
    app.action(re.compile(r"cancel_mcp_oauth_\d+"))(
        ack=just_ack, lazy=[handle_cancel_mcp_oauth_action]
    )

    if use_slack_locale:
        app.middleware(set_locale)
    return app


async def just_ack(ack: AsyncAck) -> None:
    """
    A simple acknowledgment function that does nothing.

    This is used as a placeholder for the ack parameter in Slack Bolt events.

    Args:
        ack (AsyncAck): The acknowledgment function provided by Slack Bolt.

    Returns:
        None
    """
    await ack()


async def wait_for_shutdown_signal() -> None:
    """
    Wait until the process is asked to stop (SIGTERM or SIGINT).

    Returns:
        None
    """
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    await stop.wait()
    logger.info("Received a shutdown signal, shutting down...")


if __name__ == "__main__":
    asyncio.run(main())
