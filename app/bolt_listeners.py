"""
This module contains the logic for responding to new Slack posts.
"""

import logging
from collections.abc import Awaitable, Callable, Collection, Mapping

from cobito import (
    REPLY_FAILURE_TEXT,
    TIMEOUT_TEXT,
    Arrival,
    DisplayNames,
    FileCache,
    FileToFetch,
    ParentMentions,
    QueuedRequest,
    RotatingChatStream,
    WaitingReaction,
    add_request,
    apply_history_cut,
    collect_user_ids,
    compact_to_payload_budget,
    determine_thread_ts_to_reply,
    fetch_files,
    get_replies,
    is_addressed_to_bot,
    is_post_from_bot,
    report_reply_failure,
    select_files,
    send_with_resend,
)
from litellm.exceptions import Timeout
from slack_bolt.context.async_context import AsyncBoltContext
from slack_sdk.web.async_client import AsyncWebClient

from app.bolt_logic import (
    extract_user_id_from_context,
)
from app.env import (
    FILE_INPUT_MODALITIES,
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
from app.file_cache_service import open_file_cache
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
    FILE_BLOCK_OVERHEAD_BYTES,
    FileBlock,
    build_file_block,
    build_reply_messages,
    build_system_message,
    maybe_set_cache_points,
    redaction,
)
from app.slack_reply_service import render_reply_to_slack
from app.tools_logic import UserFacingError

logger = logging.getLogger(__name__)

# What the bot has looked up about its threads, kept for the life of the
# process: the names of the people and apps they mention, and whether each
# thread's parent post mentions the bot.
_names = DisplayNames()
_parent_mentions = ParentMentions()

# The message metadata event Collmbo records where a conversation was cut.
HISTORY_EVENT_TYPE = "collmbo_history"

REDACT_PATTERNS = [
    (REDACT_EMAIL_PATTERN, "[EMAIL]"),
    (REDACT_CREDIT_CARD_PATTERN, "[CREDIT CARD]"),
    (REDACT_PHONE_PATTERN, "[PHONE]"),
    (REDACT_SSN_PATTERN, "[SSN]"),
    (REDACT_USER_DEFINED_PATTERN, "[REDACTED]"),
]


async def respond_to_new_post(
    context: AsyncBoltContext,
    payload: dict,
    client: AsyncWebClient,
) -> None:
    """
    Responds to a new Slack post.

    This function filters irrelevant posts, then streams a response from a
    language model into the post's thread (see `answer_in_thread`).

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

    channel_id = context.channel_id
    reply_thread_ts = determine_thread_ts_to_reply(payload)
    try:
        addressed = await is_addressed_to_bot(
            client,
            payload,
            channel_id=channel_id,
            bot_user_id=context.bot_user_id,
            parent_mentions=_parent_mentions,
        )
    except Exception:
        logger.exception("Failed to reply")
        await report_reply_failure(
            client, channel_id=channel_id, thread_ts=reply_thread_ts, streamer=None
        )
        return
    if not addressed:
        return

    async def read_replies() -> list[dict]:
        return await get_replies(
            client, payload, channel_id=channel_id, user_id=user_id
        )

    await answer_in_thread(
        client=client,
        channel_id=channel_id,
        team_id=context.team_id,
        bot_user_id=context.bot_user_id,
        bot_token=context.bot_token,
        bot_scopes=(
            context.authorize_result.bot_scopes
            if context.authorize_result is not None
            else None
        ),
        user_id=user_id,
        recipient_user_id=user_id,
        reply_thread_ts=reply_thread_ts,
        waiting_ts=payload["ts"],
        read_replies=read_replies,
    )


async def answer_queued_request(
    *,
    client: AsyncWebClient,
    request: QueuedRequest,
    thread_ts: str,
    team_id: str | None,
    bot_user_id: str,
    bot_token: str,
    bot_scopes: Collection[str] | None,
) -> None:
    """
    Answer a request that reached Collmbo from outside Slack.

    cobito has posted the opening of the answer; this streams the reply into
    its thread. The conversation is the thread as it stands, with the prompt
    after it as a message from nobody in particular (`cobito.add_request`).
    What the thread keeps is the opening.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        request (QueuedRequest): The request.
        thread_ts (str): The thread the opening went into.
        team_id (str | None): The workspace's team ID.
        bot_user_id (str): Collmbo's own user ID.
        bot_token (str): The bot token, for downloading files.
        bot_scopes (Collection[str] | None): The bot token's scopes.

    Returns:
        None
    """

    async def read_replies() -> list[dict]:
        replies = await get_replies(
            client,
            {"thread_ts": thread_ts},
            channel_id=request.channel,
            user_id=bot_user_id,
        )
        return add_request(replies, request, bot_user_id=bot_user_id)

    await answer_in_thread(
        client=client,
        channel_id=request.channel,
        team_id=team_id,
        bot_user_id=bot_user_id,
        bot_token=bot_token,
        bot_scopes=bot_scopes,
        # Nobody Slack verified asked, so no one's own tools are offered.
        user_id=None,
        # The stream shows live to its recipient only. A request is nobody's,
        # so that is Collmbo itself, and the reply appears once it is done.
        recipient_user_id=bot_user_id,
        reply_thread_ts=thread_ts,
        waiting_ts=thread_ts,
        read_replies=read_replies,
    )


async def answer_in_thread(
    *,
    client: AsyncWebClient,
    channel_id: str,
    team_id: str | None,
    bot_user_id: str | None,
    bot_token: str | None,
    bot_scopes: Collection[str] | None,
    user_id: str | None,
    recipient_user_id: str,
    reply_thread_ts: str,
    waiting_ts: str,
    read_replies: Callable[[], Awaitable[list[dict]]],
) -> None:
    """
    Stream a language model's reply to a conversation into a Slack thread.

    Marks the post being worked on, reads the conversation, and streams the
    reply, resending a conversation the model failed on before it replied.
    A failure is reported in the thread.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        channel_id (str): The channel to reply in.
        team_id (str | None): The workspace's team ID.
        bot_user_id (str | None): Collmbo's own user ID.
        bot_token (str | None): The bot token, for downloading files.
        bot_scopes (Collection[str] | None): The bot token's scopes.
        user_id (str | None): The Slack user the reply is for, whose own
            tools are offered in a DM; None for nobody.
        recipient_user_id (str): Who the reply streams live for.
        reply_thread_ts (str): The thread to reply in.
        waiting_ts (str): The post to mark while the reply is worked on.
        read_replies (Callable[[], Awaitable[list[dict]]]): Reads the
            conversation, as Slack replies in chronological order.

    Returns:
        None
    """
    waiting = None
    streamer = None
    file_cache = open_file_cache(team_id)
    try:
        waiting = WaitingReaction(client, channel_id=channel_id, message_ts=waiting_ts)
        await waiting.add()
        replies, file_blocks, display_names = await gather_conversation(
            client=client,
            file_cache=file_cache,
            replies=await read_replies(),
            bot_user_id=bot_user_id,
            bot_token=bot_token,
            bot_scopes=bot_scopes,
        )
        streamer = RotatingChatStream(
            client,
            channel=channel_id,
            thread_ts=reply_thread_ts,
            recipient_team_id=team_id,
            recipient_user_id=recipient_user_id,
            buffer_size=SLACK_STREAM_BUFFER_SIZE,
        )
        # The model part is treated as if it ran elsewhere, as Welt treats
        # its agent: a failure before anything of the reply streamed is
        # resent, once as it was, then without the oldest turns (see
        # `cobito.send_with_resend`). One after it started is not, since tools
        # may already have run, and neither is the model going quiet past its
        # timeout, which no overflow causes.

        async def send(
            sent: list[dict], metadata: dict | None, arrival: Arrival
        ) -> None:
            events = arrival.watch(
                stream_reply_events(
                    channel=channel_id,
                    user_id=user_id,
                    messages=conversation_messages(
                        sent,
                        bot_user_id=bot_user_id,
                        file_blocks=file_blocks,
                        display_names=display_names,
                    ),
                )
            )
            await render_reply_to_slack(
                streamer=streamer, events=events, metadata=metadata
            )

        await send_with_resend(
            replies,
            send,
            bot_user_id=bot_user_id,
            event_type=HISTORY_EVENT_TYPE,
            resendable=lambda error: not isinstance(error, (Timeout, TimeoutError)),
        )
    except Timeout, TimeoutError:
        logger.warning("The model went quiet", exc_info=True)
        await report_reply_failure(
            client,
            channel_id=channel_id,
            thread_ts=reply_thread_ts,
            streamer=streamer,
            text=TIMEOUT_TEXT,
        )
    except Exception as e:
        logger.exception("Failed to reply")
        await report_reply_failure(
            client,
            channel_id=channel_id,
            thread_ts=reply_thread_ts,
            streamer=streamer,
            # An error meant for the user says what they can do about it;
            # any other stays in the log.
            text=str(e) if isinstance(e, UserFacingError) else REPLY_FAILURE_TEXT,
        )
    finally:
        if waiting is not None:
            await waiting.clear()
        if file_cache is not None:
            await file_cache.settle()


async def gather_conversation(
    *,
    client: AsyncWebClient,
    file_cache: FileCache | None,
    replies: list[dict],
    bot_user_id: str | None,
    bot_token: str | None,
    bot_scopes: Collection[str] | None,
) -> tuple[list[dict], dict[str, FileBlock], dict[str, str]]:
    """
    Read what the conversation is made of: the replies, their files, the names.

    The thread is read from where the conversation was last cut (see
    `cobito.apply_history_cut`), its eligible files are kept within the
    payload budget, and only the files that survive it are downloaded.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        file_cache (FileCache | None): The copies of files to look in before
            downloading them.
        replies (list[dict]): The thread's replies, in chronological order.
        bot_user_id (str | None): Collmbo's own user ID.
        bot_token (str | None): The bot token, for downloading files.
        bot_scopes (Collection[str] | None): The bot token's scopes.

    Returns:
        tuple[list[dict], dict[str, FileBlock], dict[str, str]]: The replies
            to send, the downloaded files by Slack file ID, and the names by
            Slack ID.
    """
    replies = apply_history_cut(
        replies,
        bot_user_id=bot_user_id,
        event_type=HISTORY_EVENT_TYPE,
    )
    selections = select_files(
        replies,
        bot_user_id=bot_user_id,
        bot_scopes=bot_scopes,
        allowed_modalities=FILE_INPUT_MODALITIES,
    )
    # Names are read before the thread is trimmed, so what the budget counts
    # is the text the request will carry.
    display_names = await _names.fetch(
        client, collect_user_ids(replies, bot_user_id=bot_user_id)
    )
    kept_replies, selections = compact_to_payload_budget(
        replies,
        selections,
        bot_user_id=bot_user_id,
        display_names=display_names,
        file_overhead_bytes=FILE_BLOCK_OVERHEAD_BYTES,
        rewrite=redaction(REDACT_PATTERNS, enabled=REDACTION_ENABLED),
    )
    file_blocks = await fetch_file_blocks_for_selections(
        bot_token, selections, file_cache
    )
    return kept_replies, file_blocks, display_names


def conversation_messages(
    replies: list[dict],
    *,
    bot_user_id: str | None,
    file_blocks: Mapping[str, FileBlock],
    display_names: Mapping[str, str],
) -> list[dict]:
    """
    Build the messages the model is given for these replies.

    Args:
        replies (list[dict]): The replies to send, in chronological order.
        bot_user_id (str | None): The bot's user ID.
        file_blocks (Mapping[str, FileBlock]): Downloaded files by Slack file ID.
        display_names (Mapping[str, str]): Names by Slack ID.

    Returns:
        list[dict]: The system message followed by the conversation.
    """
    system_message = build_system_message(
        system_prompt_template=SYSTEM_PROMPT_TEMPLATE,
        bot_user_id=bot_user_id,
        prompt_caching_enabled=PROMPT_CACHING_ENABLED,
        prompt_caching_ttl=PROMPT_CACHING_TTL,
    )
    messages = [system_message] + build_reply_messages(
        replies,
        bot_user_id,
        file_blocks_by_id=file_blocks,
        redact_patterns=REDACT_PATTERNS,
        redaction_enabled=REDACTION_ENABLED,
        display_names=display_names,
    )
    maybe_set_cache_points(
        messages=messages,
        prompt_caching_enabled=PROMPT_CACHING_ENABLED,
        prompt_caching_ttl=PROMPT_CACHING_TTL,
    )
    return messages


async def fetch_file_blocks_for_selections(
    bot_token: str | None,
    selections: list[FileToFetch],
    file_cache: FileCache | None,
) -> dict[str, FileBlock]:
    """
    Download the selected files.

    Args:
        bot_token (str | None): The bot token, for downloading files.
        selections (list[FileToFetch]): The files that survived the trim.
        file_cache (FileCache | None): The copies of files to look in before
            downloading them.

    Returns:
        dict[str, FileBlock]: Content items keyed by Slack file ID.
    """
    if not selections:
        return {}
    if bot_token is None:
        raise ValueError("bot_token cannot be None")
    return await fetch_files(
        selections, bot_token=bot_token, build=build_file_block, cache=file_cache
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
