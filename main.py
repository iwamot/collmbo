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
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext
from importlib import import_module

import boto3
import litellm
from cobito import (
    QueuedRequest,
    poll_queue,
    queue_region,
)
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.app.async_app import AsyncApp
from slack_bolt.authorization import AuthorizeResult
from slack_bolt.context.ack.async_ack import AsyncAck
from slack_sdk.http_retry.builtin_async_handlers import AsyncRateLimitErrorRetryHandler
from slack_sdk.web.async_client import AsyncWebClient

from app.attempt import attempt
from app.background import in_background
from app.bolt_listeners import (
    answer_elicitation,
    answer_queued_request,
    handle_app_home_opened,
    handle_cancel_mcp_oauth_action,
    handle_disable_mcp_oauth_action,
    handle_enable_mcp_oauth_action,
    respond_to_new_post,
)
from app.bolt_logic import Bot, read_bot
from app.bolt_middlewares import before_authorize
from app.elicitation_logic import BUTTON_ACTIONS, FIELD_ACTION_ID
from app.env import ENV
from app.env_logic import require_env
from app.mcp.shared_tools_service import mcp_tools_kept_fresh
from app.mcp.sign_in_service import sign_ins_cancelled_at_exit

logger = logging.getLogger(__name__)


def set_up_logging() -> None:
    """Have the logs written at the levels configured."""
    logging.basicConfig(
        level=ENV.deps_log_level,
        format="%(asctime)s %(levelname)s:%(name)s:%(message)s",
    )
    # cobito holds Collmbo's Slack side, so it logs at Collmbo's own level.
    for name in ("app", "cobito", "__main__"):
        logging.getLogger(name).setLevel(ENV.log_level)


def set_up_llm_callback() -> None:
    """Have LiteLLM call the operator's handler, if one is configured."""
    if ENV.llm_callback_module_name is not None:
        litellm.callbacks = [
            import_module(ENV.llm_callback_module_name).CallbackHandler()
        ]


async def main() -> None:
    """
    Main entry point for Collmbo, the Slack chatbot application.

    The replies in flight are cancelled only once this returns, as Bolt runs
    the listeners as untracked tasks. Each then tells its thread by itself.

    Returns:
        None
    """
    slack_bot_token = require_env(os.environ, "SLACK_BOT_TOKEN")
    if isinstance(slack_bot_token, ValueError):
        raise slack_bot_token
    slack_app_token = require_env(os.environ, "SLACK_APP_TOKEN")
    if isinstance(slack_app_token, ValueError):
        raise slack_app_token
    set_up_logging()
    set_up_llm_callback()

    # Given only the token, Bolt asks Slack whose it is when the first event
    # arrives, and drops the event when that fails. So Collmbo asks before it
    # connects, where a failure ends the start, and Bolt is given the answer.
    async def authorize() -> AuthorizeResult:
        return authorized

    app = create_bolt_app(slack_bot_token, authorize)
    identity = await app.client.auth_test()
    authorized = AuthorizeResult.from_auth_test_response(
        auth_test_response=identity,
        bot_token=slack_bot_token,
        bot_scopes=identity.headers.get("x-oauth-scopes"),
    )

    bot = read_bot(authorized)
    if isinstance(bot, ValueError):
        raise bot

    async with (
        mcp_tools_kept_fresh(),
        connected_to_slack(app, slack_app_token),
        queued_requests_answered(app.client, bot, team_id=authorized.team_id),
    ):
        with sign_ins_cancelled_at_exit():
            await shutdown_signal()
            logger.info("Received a shutdown signal, shutting down...")


async def shutdown_signal() -> None:
    """Wait for the signal to stop."""
    stop = asyncio.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(signum, stop.set)
    await stop.wait()


@asynccontextmanager
async def connected_to_slack(
    app: AsyncApp, slack_app_token: str
) -> AsyncGenerator[None]:
    """
    Take what Slack sends while the body runs.

    Args:
        app (AsyncApp): Handles it.
        slack_app_token (str): The app-level token.
    """
    connection = AsyncSocketModeHandler(app, slack_app_token)
    try:
        await connection.connect_async()
        yield
    finally:
        await attempt(
            connection.close_async,
            failure="Failed to disconnect from Slack",
            level=logging.DEBUG,
        )


def queued_requests_answered(
    client: AsyncWebClient, bot: Bot, *, team_id: str | None
) -> AbstractAsyncContextManager[None]:
    """
    Answer the requests that arrive on SQS_QUEUE_URL's queue, if one is set,
    while the body runs.

    A queued request comes with none of the context a Slack event carries, so
    who Collmbo is has to be given.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        bot (Bot): Collmbo.
        team_id (str | None): The workspace's team ID.

    Returns:
        AbstractAsyncContextManager[None]: Has them answered.
    """
    queue_url = ENV.sqs_queue_url
    if queue_url is None:
        return nullcontext()

    async def answer(request: QueuedRequest, thread_ts: str) -> None:
        await answer_queued_request(
            client=client,
            request=request,
            thread_ts=thread_ts,
            team_id=team_id,
            bot=bot,
        )

    region = queue_region(queue_url)
    if isinstance(region, ValueError):
        raise region
    sqs = boto3.client("sqs", region_name=region)
    logger.info("Answering the requests on %s", queue_url)
    return in_background(
        poll_queue(sqs, queue_url, client, answer), name="queued-requests"
    )


async def just_ack(ack: AsyncAck) -> None:
    """
    Tell Slack that a request arrived.

    Args:
        ack (AsyncAck): The acknowledgment function provided by Slack Bolt.
    """
    await ack()


def create_bolt_app(
    slack_bot_token: str, authorize: Callable[[], Awaitable[AuthorizeResult]]
) -> AsyncApp:
    """
    Create and configure a Slack Bolt app instance.

    Args:
        slack_bot_token (str): The Slack bot token for authentication.
        authorize (Callable[[], Awaitable[AuthorizeResult]]): Tells Bolt whose
            the bot token is, for each event.

    Returns:
        AsyncApp: The configured Slack Bolt app instance.
    """
    app = AsyncApp(
        token=slack_bot_token,
        before_authorize=before_authorize,
        authorize=authorize,
        process_before_response=True,
    )
    app.client.retry_handlers.append(AsyncRateLimitErrorRetryHandler(max_retry_count=2))
    app.event("message")(ack=just_ack, lazy=[respond_to_new_post])
    app.event("app_home_opened")(ack=just_ack, lazy=[handle_app_home_opened])
    for action, listener in {
        r"enable_mcp_oauth_\d+": handle_enable_mcp_oauth_action,
        r"disable_mcp_oauth_\d+": handle_disable_mcp_oauth_action,
        r"cancel_mcp_oauth_\d+": handle_cancel_mcp_oauth_action,
    }.items():
        app.action(re.compile(action))(ack=just_ack, lazy=[listener])

    # A form's fields send actions as they change; only the buttons answer.
    app.action(FIELD_ACTION_ID)(just_ack)
    for action_id in BUTTON_ACTIONS:
        app.action(action_id)(ack=just_ack, lazy=[answer_elicitation])

    return app


if __name__ == "__main__":
    asyncio.run(main())
