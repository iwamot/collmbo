"""
This module is the entry point for Collmbo, the Slack chatbot.

It initializes the Slack Bolt app, sets up signal handlers for graceful shutdown,
and runs the Socket Mode handler on an asyncio event loop.
"""

import asyncio
import contextlib
import logging
import os
import re
import signal
from collections.abc import Awaitable, Callable
from importlib import import_module

import boto3
import litellm
from cobito import (
    QueuedRequest,
    close_open_streams,
    poll_queue,
    queue_region,
    scopes_from_header,
)
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.app.async_app import AsyncApp
from slack_bolt.authorization import AuthorizeResult
from slack_bolt.context.ack.async_ack import AsyncAck
from slack_sdk.http_retry.builtin_async_handlers import AsyncRateLimitErrorRetryHandler
from slack_sdk.web.async_client import AsyncWebClient
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from app.attempt import attempt
from app.bolt_listeners import (
    answer_elicitation,
    answer_queued_request,
    handle_app_home_opened,
    handle_cancel_mcp_oauth_action,
    handle_disable_mcp_oauth_action,
    handle_enable_mcp_oauth_action,
    respond_to_new_post,
)
from app.bolt_middlewares import before_authorize
from app.elicitation_logic import BUTTON_ACTIONS, FIELD_ACTION_ID
from app.env import ENV
from app.env_logic import require_env
from app.mcp.shared_tools_service import start_shared_mcp_tools_refresh_loop
from app.mcp.sign_in_service import cancel_all_sign_ins

logger = logging.getLogger(__name__)


async def main() -> None:
    """
    Main entry point for Collmbo, the Slack chatbot application.

    Returns:
        None
    """
    env = os.environ
    slack_bot_token = require_env(env, "SLACK_BOT_TOKEN")
    slack_app_token = require_env(env, "SLACK_APP_TOKEN")
    logging.basicConfig(
        level=ENV.deps_log_level,
        format="%(asctime)s %(levelname)s:%(name)s:%(message)s",
    )
    # cobito holds Collmbo's Slack side, so it logs at Collmbo's own level.
    for name in ("app", "cobito", "__main__"):
        logging.getLogger(name).setLevel(ENV.log_level)
    if ENV.llm_callback_module_name is not None:
        litellm.callbacks = [
            import_module(ENV.llm_callback_module_name).CallbackHandler()
        ]

    # Given only the token, Bolt asks Slack whose it is when the first event
    # arrives, and drops the event when that fails. So Collmbo asks before it
    # connects, where a failure ends the start, and Bolt is given the answer.
    async def authorize() -> AuthorizeResult:
        return AuthorizeResult.from_auth_test_response(
            auth_test_response=identity,
            bot_token=slack_bot_token,
            bot_scopes=identity.headers.get("x-oauth-scopes"),
        )

    app = create_bolt_app(slack_bot_token, authorize)
    identity = await app.client.auth_test()

    refresh = await start_shared_mcp_tools_refresh_loop()

    connection = AsyncSocketModeHandler(app, slack_app_token)
    await connection.connect_async()
    polling = await start_polling(
        app.client, slack_bot_token, identity, ENV.sqs_queue_url
    )

    stop = asyncio.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(signum, stop.set)
    await stop.wait()
    logger.info("Received a shutdown signal, shutting down...")
    await shut_down(connection, polling=polling, refresh=refresh)


async def shut_down(
    connection: AsyncSocketModeHandler,
    *,
    polling: asyncio.Task[None] | None,
    refresh: asyncio.Task[None],
) -> None:
    """
    Stop what runs in the background, and finish what shows in Slack.

    Args:
        connection (AsyncSocketModeHandler): The connection to Slack.
        polling (asyncio.Task[None] | None): The polling of the queue, if any.
        refresh (asyncio.Task[None]): The refresh loop of the MCP tools.
    """
    if polling is not None:
        polling.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await polling
    cancel_all_sign_ins()
    refresh.cancel()
    await attempt(
        connection.close_async,
        failure="Failed to disconnect from Slack",
        level=logging.DEBUG,
    )
    # Bolt runs the listeners as untracked tasks, so the replies in flight are
    # cancelled only once this ends. Cancelling leaves their messages open, so
    # they are closed here.
    await close_open_streams()


async def start_polling(
    client: AsyncWebClient,
    slack_bot_token: str,
    identity: AsyncSlackResponse,
    queue_url: str | None,
) -> asyncio.Task[None] | None:
    """
    Start answering the requests that arrive on SQS_QUEUE_URL's queue.

    Nothing starts when the queue is not set. A queued request comes with
    none of the context a Slack event carries, so the workspace, Collmbo's own
    user ID and the bot token's scopes come from what Slack said of the token.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        slack_bot_token (str): The bot token, for downloading files.
        identity (AsyncSlackResponse): Slack's answer to auth.test.
        queue_url (str | None): The queue's URL, if one is set.

    Returns:
        asyncio.Task[None] | None: The polling, to cancel on shutdown; None
            when there is no queue.
    """
    if not queue_url:
        return None
    sqs = boto3.client("sqs", region_name=queue_region(queue_url))
    team_id = identity["team_id"]
    bot_user_id = identity["user_id"]
    bot_scopes = scopes_from_header(identity.headers.get("x-oauth-scopes", ""))

    async def answer(request: QueuedRequest, thread_ts: str) -> None:
        await answer_queued_request(
            client=client,
            request=request,
            thread_ts=thread_ts,
            team_id=team_id,
            bot_user_id=bot_user_id,
            bot_token=slack_bot_token,
            bot_scopes=bot_scopes,
        )

    logger.info("Answering the requests on %s", queue_url)
    return asyncio.create_task(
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
