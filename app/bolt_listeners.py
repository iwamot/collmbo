"""
This module contains the logic for responding to new Slack posts.
"""

import logging

from litellm.exceptions import ContextWindowExceededError, Timeout
from slack_bolt.context.async_context import AsyncBoltContext
from slack_sdk.web.async_client import AsyncWebClient

from app.bolt_logic import (
    determine_thread_ts_to_reply,
    extract_user_id_from_context,
    has_read_files_scope,
    is_post_from_bot,
    is_post_in_dm,
    is_post_mentioned,
)
from app.env import (
    IMAGE_INPUT_ENABLED,
    LLM_TIMEOUT_SECONDS,
    PDF_INPUT_ENABLED,
    PROMPT_CACHING_ENABLED,
    PROMPT_CACHING_TTL,
    REDACT_CREDIT_CARD_PATTERN,
    REDACT_EMAIL_PATTERN,
    REDACT_PHONE_PATTERN,
    REDACT_SSN_PATTERN,
    REDACT_USER_DEFINED_PATTERN,
    REDACTION_ENABLED,
    SLACK_STREAM_BUFFER_SIZE,
    SYSTEM_PROMPT_TEMPLATE,
)
from app.home_tab_logic import (
    extract_cancel_server_index,
    extract_disable_server_index,
    extract_enable_server_index,
)
from app.home_tab_service import update_home_tab
from app.litellm_service import stream_reply_events
from app.mcp.oauth_control_service import (
    cancel_user_oauth_polling,
    disable_user_oauth_session,
    enable_user_oauth_session,
)
from app.mcp.oauth_tools_service import expire_old_oauth_sessions
from app.message_logic import (
    build_assistant_message,
    build_reply_from_post,
    build_reply_text,
    build_system_message,
    build_user_message,
    filter_replies_after_last_marker,
    is_reply_from_bot,
    maybe_set_cache_points,
)
from app.slack_image_service import build_image_url_items_from_slack_files
from app.slack_pdf_service import build_pdf_file_items_from_slack_files
from app.slack_reaction_service import WaitingReaction
from app.slack_reply_service import render_reply_to_slack
from app.slack_stream_service import RotatingChatStream
from app.translation_service import translate

logger = logging.getLogger(__name__)

TIMEOUT_ERROR_MESSAGE = (
    f":warning: Apologies! It seems that the AI didn't respond within the "
    f"{LLM_TIMEOUT_SECONDS}-second timeframe. Please try your request again later. "
    "If you wish to extend the timeout limit, you may consider deploying this app with "
    "customized settings on your infrastructure. :bow:"
)
CONTEXT_WINDOW_EXCEEDED_ERROR_MESSAGE = (
    ":warning: The conversation has grown too long for the AI to process. "
    "To continue, only your upcoming messages will be used and previous ones will be ignored."
)

REDACT_PATTERNS = [
    (REDACT_EMAIL_PATTERN, "[EMAIL]"),
    (REDACT_CREDIT_CARD_PATTERN, "[CREDIT CARD]"),
    (REDACT_PHONE_PATTERN, "[PHONE]"),
    (REDACT_SSN_PATTERN, "[SSN]"),
    (REDACT_USER_DEFINED_PATTERN, "[REDACTED]"),
]
MAX_PDF_SLOTS = 5


async def respond_to_new_post(
    context: AsyncBoltContext,
    payload: dict,
    client: AsyncWebClient,
) -> None:
    """
    Responds to a new Slack post.

    This function filters irrelevant posts, marks the post with a waiting
    reaction, builds the conversation history, and streams a response from a
    language model into the post's thread.

    Args:
        context (AsyncBoltContext): The Bolt context object.
        payload (dict): The payload of the incoming Slack post.
        client (AsyncWebClient): The Slack AsyncWebClient instance.

    Returns:
        None
    """
    if context.channel_id is None:
        raise ValueError("context.channel_id cannot be None")
    user_id = extract_user_id_from_context(context)
    if user_id is None:
        raise ValueError("User ID could not be determined from context")

    if is_post_from_bot(payload):
        return

    reply_thread_ts = determine_thread_ts_to_reply(payload)
    waiting = None
    try:
        if not (
            is_post_mentioned(context.bot_user_id, payload)
            or is_post_in_dm(payload)
            or await has_parent_post_mentioned(context, payload, client)
        ):
            return
        waiting = WaitingReaction(
            client, channel_id=context.channel_id, message_ts=payload["ts"]
        )
        await waiting.add()
        messages = await build_messages(
            client=client,
            context=context,
            payload=payload,
            channel_id=context.channel_id,
            user_id=user_id,
        )
        await render_reply_to_slack(
            streamer=RotatingChatStream(
                client,
                channel=context.channel_id,
                thread_ts=reply_thread_ts,
                recipient_team_id=context.team_id,
                recipient_user_id=user_id,
                buffer_size=SLACK_STREAM_BUFFER_SIZE,
            ),
            events=stream_reply_events(
                channel=context.channel_id,
                user_id=user_id,
                messages=messages,
            ),
        )
    except Timeout, TimeoutError:
        await handle_timeout_error(
            client=client,
            channel_id=context.channel_id,
            locale=context.get("locale"),
            thread_ts=reply_thread_ts,
        )
    except ContextWindowExceededError as e:
        await handle_context_window_exceeded_error(
            client=client,
            channel_id=context.channel_id,
            e=e,
            thread_ts=reply_thread_ts,
        )
    except Exception as e:
        logger.exception("Failed to reply")
        await handle_exception(
            client=client,
            channel_id=context.channel_id,
            e=e,
            thread_ts=reply_thread_ts,
        )
    finally:
        if waiting is not None:
            await waiting.clear()


async def has_parent_post_mentioned(
    context: AsyncBoltContext,
    payload: dict,
    client: AsyncWebClient,
) -> bool:
    """
    Checks whether the Slack post should be ignored based on certain conditions.

    Args:
        context (AsyncBoltContext): The Bolt context object.
        payload (dict): The payload of the incoming Slack post.
        client (AsyncWebClient): The Slack AsyncWebClient instance.

    Returns:
        bool: True if the post should be ignored, False otherwise.
    """
    parent_post = await find_parent_post(
        client=client,
        channel_id=context.channel_id,
        thread_ts=payload.get("thread_ts"),
    )
    return is_post_mentioned(context.bot_user_id, parent_post)


async def find_parent_post(
    client: AsyncWebClient, channel_id: str | None, thread_ts: str | None
) -> dict | None:
    """
    Finds the parent post of a thread in Slack.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        channel_id (Optional[str]): The ID of the channel containing the thread.
        thread_ts (Optional[str]): The timestamp of the thread.

    Returns:
        Optional[dict]: The parent post if found, None otherwise.
    """
    if channel_id is None or thread_ts is None:
        return None
    response = await client.conversations_history(
        channel=channel_id,
        latest=thread_ts,
        limit=1,
        inclusive=True,
    )
    posts: list[dict] = response.get("messages", [])
    return posts[0] if posts else None


async def build_messages(
    *,
    client: AsyncWebClient,
    context: AsyncBoltContext,
    payload: dict,
    channel_id: str,
    user_id: str,
) -> list[dict]:
    """
    Builds the conversation history for the Slack post.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        context (AsyncBoltContext): The Bolt context object.
        payload (dict): The payload of the incoming Slack post.
        channel_id (str): The ID of the channel where the post was made.
        user_id (str): The ID of the user who made the post.

    Returns:
        list[dict]: A list of messages representing the conversation history.
    """
    system_message = build_system_message(
        system_prompt_template=SYSTEM_PROMPT_TEMPLATE,
        bot_user_id=context.bot_user_id,
        prompt_caching_enabled=PROMPT_CACHING_ENABLED,
        prompt_caching_ttl=PROMPT_CACHING_TTL,
    )
    replies = await get_replies(
        client=client,
        payload=payload,
        channel_id=channel_id,
        user_id=user_id,
    )
    filtered_replies = filter_replies_after_last_marker(
        replies=replies,
        bot_user_id=context.bot_user_id,
        marker_text=CONTEXT_WINDOW_EXCEEDED_ERROR_MESSAGE,
    )
    messages = [system_message] + await convert_replies_to_messages(
        filtered_replies, context
    )
    maybe_set_cache_points(
        messages=messages,
        prompt_caching_enabled=PROMPT_CACHING_ENABLED,
        prompt_caching_ttl=PROMPT_CACHING_TTL,
    )
    return messages


async def get_replies(
    *,
    client: AsyncWebClient,
    payload: dict,
    channel_id: str,
    user_id: str,
) -> list[dict]:
    """
    Retrieves replies to be used as conversation history based on the context of the incoming Slack
    post.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        payload (dict): The payload of the incoming Slack post.
        channel_id (str): The ID of the channel where the post was made.
        user_id (str): The ID of the user who made the post.

    Returns:
        list[dict]: A list of replies based on the post context.
    """
    thread_ts = payload.get("thread_ts")
    if thread_ts is not None:
        return await get_thread_replies(client, channel_id, thread_ts)
    # A post outside a thread, in a channel or a DM, starts a new conversation
    return [build_reply_from_post(payload, user_id)]


async def get_thread_replies(
    client: AsyncWebClient, channel_id: str, thread_ts: str
) -> list[dict]:
    """
    Retrieves all replies to a Slack thread.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        channel_id (str): The ID of the channel containing the thread.
        thread_ts (str): The timestamp of the parent post.

    Returns:
        list[dict]: A list of replies in the thread.
    """
    response = await client.conversations_replies(
        channel=channel_id,
        ts=thread_ts,
        limit=1000,
    )
    return response.get("messages", [])


async def convert_replies_to_messages(
    replies: list[dict],
    context: AsyncBoltContext,
) -> list[dict]:
    """
    Converts Slack replies to a list of messages for the language model.

    Args:
        replies (list[dict]): The list of replies to convert.
        context (AsyncBoltContext): The Bolt context object.

    Returns:
        list[dict]: A list of messages representing the conversation history.
    """

    # Ignore trailing bot replies (including a loading reply)
    while replies and is_reply_from_bot(replies[-1], context.bot_user_id):
        replies.pop()

    messages: list[dict] = []
    used_pdf_slots = 0

    # Process replies in reverse order to prioritize recent PDFs and avoid unnecessary downloads
    for reply in reversed(replies):
        text = build_reply_text(
            reply,
            context.bot_user_id,
            redact_patterns=REDACT_PATTERNS,
            redaction_enabled=REDACTION_ENABLED,
        )

        if is_reply_from_bot(reply, context.bot_user_id):
            messages.append(build_assistant_message(text))
            continue

        content = [{"type": "text", "text": text}]
        if (
            reply.get("bot_id") is None
            and IMAGE_INPUT_ENABLED
            and has_read_files_scope(context.authorize_result)
        ):
            if context.bot_token is None:
                raise ValueError("context.bot_token cannot be None")
            content += await build_image_url_items_from_slack_files(
                bot_token=context.bot_token,
                files=reply.get("files"),
            )

        # Only process PDFs if we haven't reached the limit
        if (
            used_pdf_slots < MAX_PDF_SLOTS
            and reply.get("bot_id") is None
            and PDF_INPUT_ENABLED
            and has_read_files_scope(context.authorize_result)
        ):
            if context.bot_token is None:
                raise ValueError("context.bot_token cannot be None")
            pdf_file_items = await build_pdf_file_items_from_slack_files(
                bot_token=context.bot_token,
                files=reply.get("files"),
                pdf_slots=MAX_PDF_SLOTS,
                used_pdf_slots=used_pdf_slots,
            )

            # Count and add PDFs
            # Note: Prepend PDFs to avoid Bedrock Converse API error
            # (cache control cannot immediately follow document type)
            used_pdf_slots += len(pdf_file_items)
            content = pdf_file_items + content

        messages.append(build_user_message(content))

    # Reverse the messages to restore chronological order
    messages.reverse()
    return messages


async def handle_timeout_error(
    *,
    client: AsyncWebClient,
    channel_id: str,
    locale: str | None,
    thread_ts: str | None = None,
):
    """
    Handles timeout errors by posting an error message as a separate reply.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        channel_id (str): The ID of the channel where the post was made.
        locale (Optional[str]): The locale for translation.
        thread_ts (Optional[str]): The thread timestamp to reply to.

    Returns:
        None
    """
    text = await translate(locale, TIMEOUT_ERROR_MESSAGE)
    await client.chat_postMessage(
        channel=channel_id,
        thread_ts=thread_ts,
        text=text,
    )


async def handle_context_window_exceeded_error(
    *,
    client: AsyncWebClient,
    channel_id: str,
    e: ContextWindowExceededError,
    thread_ts: str | None = None,
):
    """
    Handles context window exceeded errors by posting an error message as a separate reply.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        channel_id (str): The ID of the channel where the post was made.
        e (ContextWindowExceededError): The exception that occurred.
        thread_ts (Optional[str]): The thread timestamp to reply to.

    Returns:
        None
    """
    text = CONTEXT_WINDOW_EXCEEDED_ERROR_MESSAGE + "\n\n" + f"Error: {e}"
    await client.chat_postMessage(
        channel=channel_id,
        thread_ts=thread_ts,
        text=text,
    )


async def handle_exception(
    *,
    client: AsyncWebClient,
    channel_id: str,
    e: Exception,
    thread_ts: str | None = None,
):
    """
    Handles exceptions by posting an error message as a separate reply.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        channel_id (str): The ID of the channel where the post was made.
        e (Exception): The exception that occurred.
        thread_ts (Optional[str]): The thread timestamp to reply to.

    Returns:
        None
    """
    text = f":warning: Failed to reply: {e}"
    await client.chat_postMessage(
        channel=channel_id,
        thread_ts=thread_ts,
        text=text,
    )


async def handle_app_home_opened(client: AsyncWebClient, event: dict) -> None:
    """
    Handle app_home_opened event to display MCP server information.
    Also cleans up expired OAuth sessions.

    Args:
        client (AsyncWebClient): Slack AsyncWebClient instance.
        event (dict): The app_home_opened event payload.

    Returns:
        None
    """
    user_id = event["user"]
    expire_old_oauth_sessions(user_id)
    try:
        await update_home_tab(client=client, user_id=user_id)
    except Exception:
        logger.exception("Failed to update home tab")
        await update_home_tab(
            client=client,
            user_id=user_id,
            error_message="A system error occurred. Please contact your administrator.",
        )


async def handle_enable_mcp_oauth_action(body: dict, client: AsyncWebClient) -> None:
    """
    Handle enable MCP OAuth action from Slack button.

    Args:
        body (dict): Slack event body.
        client: Slack AsyncWebClient instance.

    Returns:
        None
    """
    try:
        server_index = extract_enable_server_index(body["actions"][0]["action_id"])
        await enable_user_oauth_session(
            client=client,
            user_id=body["user"]["id"],
            server_index=server_index,
            on_update=update_home_tab,
        )
    except Exception:
        logger.exception("Failed to handle enable auth action")
        await update_home_tab(
            client=client,
            user_id=body["user"]["id"],
            error_message="A system error occurred. Please contact your administrator.",
        )


async def handle_disable_mcp_oauth_action(
    body: dict,
    client: AsyncWebClient,
) -> None:
    """
    Handle disable authentication action from home tab.

    Args:
        body (dict): Action payload from Slack.
        client (AsyncWebClient): Slack AsyncWebClient instance.

    Returns:
        None
    """
    try:
        server_index = extract_disable_server_index(body["actions"][0]["action_id"])
        await disable_user_oauth_session(
            client=client,
            user_id=body["user"]["id"],
            server_index=server_index,
            on_update=update_home_tab,
        )
    except Exception:
        logger.exception("Failed to handle disable auth action")
        await update_home_tab(
            client=client,
            user_id=body["user"]["id"],
            error_message="A system error occurred. Please contact your administrator.",
        )


async def handle_cancel_mcp_oauth_action(
    body: dict,
    client: AsyncWebClient,
) -> None:
    """
    Handle cancel OAuth polling action from home tab.

    Args:
        body (dict): Action payload from Slack.
        client (AsyncWebClient): Slack AsyncWebClient instance.

    Returns:
        None
    """
    try:
        server_index = extract_cancel_server_index(body["actions"][0]["action_id"])
        await cancel_user_oauth_polling(
            client=client,
            user_id=body["user"]["id"],
            server_index=server_index,
            on_update=update_home_tab,
        )
    except Exception:
        logger.exception("Failed to handle cancel auth action")
        await update_home_tab(
            client=client,
            user_id=body["user"]["id"],
            error_message="A system error occurred. Please contact your administrator.",
        )
