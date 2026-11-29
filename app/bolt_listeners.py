"""
This module contains the logic for responding to new Slack posts.
"""

import logging
from collections.abc import AsyncIterator, Collection, Mapping

from litellm.exceptions import ContextWindowExceededError, Timeout
from slack_bolt.context.async_context import AsyncBoltContext
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient

from app.bolt_logic import (
    determine_thread_ts_to_reply,
    extract_user_id_from_context,
    is_post_from_bot,
    is_post_in_dm,
    is_post_mentioned,
)
from app.env import (
    FILE_INPUT_MODALITIES,
    LLM_TIMEOUT_SECONDS,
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
from app.litellm_logic import ReplyEvent
from app.litellm_service import stream_reply_events
from app.mcp.oauth_control_service import (
    cancel_user_oauth_polling,
    disable_user_oauth_session,
    enable_user_oauth_session,
)
from app.mcp.oauth_tools_service import expire_old_oauth_sessions
from app.message_logic import (
    build_reply_from_post,
    build_reply_messages,
    build_system_message,
    collect_user_ids,
    maybe_set_cache_points,
    pick_display_name,
)
from app.payload_logic import MAX_PAYLOAD_BYTES, compact_to_payload_budget
from app.resend_logic import (
    apply_history_cut,
    drop_older_turns,
    history_cut_metadata,
)
from app.slack_file_logic import FileBlock, FileToFetch, select_files_for_replies
from app.slack_file_service import fetch_file_blocks
from app.slack_reaction_service import WaitingReaction
from app.slack_reply_service import render_reply_to_slack
from app.slack_stream_logic import note_after_reply
from app.slack_stream_service import RotatingChatStream
from app.translation_service import translate

logger = logging.getLogger(__name__)

TIMEOUT_ERROR_MESSAGE = (
    f":warning: Apologies! It seems that the AI didn't respond within the "
    f"{LLM_TIMEOUT_SECONDS}-second timeframe. Please try your request again later. "
    "If you wish to extend the timeout limit, you may consider deploying this app with "
    "customized settings on your infrastructure. :bow:"
)
# Appended to a reply that a shutdown cut off, so it says the answer is
# unfinished as well as why.
SHUTDOWN_TEXT = (
    ":warning: The app is shutting down. This reply is incomplete — please try again."
)
# Reached only when even the newest turn alone is too long: older turns are
# dropped before it comes to this.
CONTEXT_WINDOW_EXCEEDED_ERROR_MESSAGE = (
    ":warning: This message is too long for the AI to process. "
    "Please shorten it and try again."
)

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
    streamer = None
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
        replies, file_blocks, display_names = await gather_conversation(
            client=client,
            context=context,
            payload=payload,
            channel_id=context.channel_id,
            user_id=user_id,
        )
        streamer = RotatingChatStream(
            client,
            channel=context.channel_id,
            thread_ts=reply_thread_ts,
            recipient_team_id=context.team_id,
            recipient_user_id=user_id,
            buffer_size=SLACK_STREAM_BUFFER_SIZE,
        )
        # The agent part is treated as if it ran elsewhere, as Welt treats
        # its agent: a failure before anything of the reply streamed is
        # resent, once as it was, then without the oldest turns (see
        # `resend_logic`). One after it started is not, since tools may
        # already have run, and neither is the model going quiet past its
        # timeout, which no overflow causes.
        sent = replies
        resent_unchanged = False
        dropping_tries = 0
        while True:
            arrival = _Arrival()
            events = arrival.watch(
                stream_reply_events(
                    channel=context.channel_id,
                    user_id=user_id,
                    messages=conversation_messages(
                        sent,
                        bot_user_id=context.bot_user_id,
                        file_blocks=file_blocks,
                        display_names=display_names,
                    ),
                )
            )
            try:
                await render_reply_to_slack(
                    streamer=streamer,
                    events=events,
                    metadata=(
                        history_cut_metadata(sent[0]["ts"]) if dropping_tries else None
                    ),
                )
                break
            except Timeout, TimeoutError:
                raise
            except Exception:
                if arrival.arrived:
                    raise
                if resent_unchanged:
                    dropping_tries += 1
                    shorter = drop_older_turns(
                        replies, bot_user_id=context.bot_user_id, attempt=dropping_tries
                    )
                    if shorter is None:
                        raise
                else:
                    shorter = sent
                    resent_unchanged = True
                logger.warning(
                    "The reply failed before anything streamed; resending %d of %d "
                    "replies",
                    len(shorter),
                    len(replies),
                    exc_info=True,
                )
                sent = shorter
    except Timeout, TimeoutError:
        await handle_timeout_error(
            client=client,
            channel_id=context.channel_id,
            locale=context.get("locale"),
            thread_ts=reply_thread_ts,
            streamer=streamer,
        )
    except ContextWindowExceededError as e:
        await handle_context_window_exceeded_error(
            client=client,
            channel_id=context.channel_id,
            e=e,
            thread_ts=reply_thread_ts,
            streamer=streamer,
        )
    except Exception as e:
        logger.exception("Failed to reply")
        await handle_exception(
            client=client,
            channel_id=context.channel_id,
            e=e,
            thread_ts=reply_thread_ts,
            streamer=streamer,
        )
    finally:
        if waiting is not None:
            await waiting.clear()


class _Arrival:
    """Notes whether the reply's event stream has delivered anything yet."""

    def __init__(self) -> None:
        self.arrived = False

    async def watch(
        self, events: AsyncIterator[ReplyEvent]
    ) -> AsyncIterator[ReplyEvent]:
        """
        Pass the events through, noting the first one.

        Args:
            events (AsyncIterator[ReplyEvent]): The reply's event stream.

        Yields:
            ReplyEvent: The same events.
        """
        async for event in events:
            self.arrived = True
            yield event


# Parent-mention decisions, keyed by (channel, thread_ts): without this,
# every reply in every thread the bot can see would cost a
# conversations_history call. A parent edited after the first check can leave
# a stale entry; accepted, since edits to thread parents are rare and the
# cache only spans this process. Oldest entries fall out first.
_PARENT_MENTION_CACHE_MAX_SIZE = 1000
_parent_mention_cache: dict[tuple[str, str], bool] = {}


async def has_parent_post_mentioned(
    context: AsyncBoltContext,
    payload: dict,
    client: AsyncWebClient,
) -> bool:
    """
    Check whether the parent post of the thread mentions the bot.

    Args:
        context (AsyncBoltContext): The Bolt context object.
        payload (dict): The payload of the incoming Slack post.
        client (AsyncWebClient): The Slack Web API client.

    Returns:
        bool: True if the parent post mentions the bot, False otherwise.
    """
    thread_ts = payload.get("thread_ts")
    if context.channel_id is None or not isinstance(thread_ts, str):
        return False
    key = (context.channel_id, thread_ts)
    cached = _parent_mention_cache.get(key)
    if cached is not None:
        return cached
    parent_post = await find_parent_post(
        client=client,
        channel_id=context.channel_id,
        thread_ts=thread_ts,
    )
    mentioned = is_post_mentioned(context.bot_user_id, parent_post)
    if len(_parent_mention_cache) >= _PARENT_MENTION_CACHE_MAX_SIZE:
        del _parent_mention_cache[next(iter(_parent_mention_cache))]
    _parent_mention_cache[key] = mentioned
    return mentioned


async def find_parent_post(
    *,
    client: AsyncWebClient,
    channel_id: str,
    thread_ts: str,
) -> dict | None:
    """
    Find the parent post of a thread in Slack.

    Args:
        client (AsyncWebClient): The Slack Web API client.
        channel_id (str): The ID of the channel with the thread.
        thread_ts (str): The timestamp of the thread.

    Returns:
        dict | None: The parent post if found, None otherwise.
    """
    response = await client.conversations_history(
        channel=channel_id,
        latest=thread_ts,
        limit=1,
        inclusive=True,
    )
    posts: list[dict] = response.get("messages", [])
    return posts[0] if posts else None


async def gather_conversation(
    *,
    client: AsyncWebClient,
    context: AsyncBoltContext,
    payload: dict,
    channel_id: str,
    user_id: str,
) -> tuple[list[dict], dict[str, FileBlock], dict[str, str]]:
    """
    Read what the conversation is made of: the replies, their files, the names.

    The thread is read from where the conversation was last cut (see
    `resend_logic`), its eligible files are kept within the payload budget,
    and only the files that survive it are downloaded.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        context (AsyncBoltContext): The Bolt context object.
        payload (dict): The payload of the incoming Slack post.
        channel_id (str): The ID of the channel where the post was made.
        user_id (str): The ID of the user who made the post.

    Returns:
        tuple[list[dict], dict[str, FileBlock], dict[str, str]]: The replies
            to send, the downloaded files by Slack file ID, and the names by
            Slack ID.
    """
    replies = apply_history_cut(
        await get_replies(
            client=client,
            payload=payload,
            channel_id=channel_id,
            user_id=user_id,
        ),
        bot_user_id=context.bot_user_id,
    )
    selections = select_files_for_replies(
        context, replies, allowed_modalities=FILE_INPUT_MODALITIES
    )
    # Names are read before the thread is trimmed, so what the budget counts
    # is the text the request will carry.
    display_names = await fetch_display_names(
        client, collect_user_ids(replies, context.bot_user_id)
    )
    kept_replies, selections = compact_to_payload_budget(
        replies,
        selections,
        bot_user_id=context.bot_user_id,
        redact_patterns=REDACT_PATTERNS,
        redaction_enabled=REDACTION_ENABLED,
        display_names=display_names,
        max_payload_bytes=MAX_PAYLOAD_BYTES,
    )
    file_blocks = await fetch_file_blocks_for_selections(context, selections)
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
        # Where the conversation was last cut is recorded in the bot's
        # replies' metadata (see `resend_logic`).
        include_all_metadata=True,
    )
    return response.get("messages", [])


# Display names by Slack ID, kept for the life of the process: a name changed
# later is picked up on restart. Whether users.info can be read at all is
# remembered too, so an install without users:read does not pay a failed
# call per speaker on every reply.
_display_names: dict[str, str] = {}
_names_readable = True


async def fetch_display_names(
    client: AsyncWebClient, user_ids: Collection[str]
) -> dict[str, str]:
    """
    Look up what a thread's people and apps are called.

    A thread shows names, not IDs, so the conversation the model is given
    says the same. Whoever cannot be looked up is left out, and their ID
    travels as it was: a name is worth a call, never a failed reply.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        user_ids (Collection[str]): The Slack IDs the conversation mentions.

    Returns:
        dict[str, str]: Names by Slack ID, for those that have one.
    """
    global _names_readable
    for user_id in [uid for uid in user_ids if uid not in _display_names]:
        if not _names_readable:
            break
        try:
            user = (await client.users_info(user=user_id))["user"]
        except SlackApiError as error:
            # Without users:read there is nothing to come back for; asking
            # again every turn would only spend a round trip per speaker.
            _names_readable = error.response.get("error") != "missing_scope"
            logger.debug("Failed to look up %s", user_id, exc_info=True)
            continue
        except Exception:
            logger.debug("Failed to look up %s", user_id, exc_info=True)
            continue
        name = pick_display_name(user)
        if name is not None:
            _display_names[user_id] = name
    return {uid: _display_names[uid] for uid in user_ids if uid in _display_names}


async def fetch_file_blocks_for_selections(
    context: AsyncBoltContext, selections: list[FileToFetch]
) -> dict[str, FileBlock]:
    """
    Download the selected files.

    Args:
        context (AsyncBoltContext): The Bolt context object.
        selections (list[FileToFetch]): The files that survived the trim.

    Returns:
        dict[str, FileBlock]: Content items keyed by Slack file ID.
    """
    if not selections:
        return {}
    if context.bot_token is None:
        raise ValueError("context.bot_token cannot be None")
    return await fetch_file_blocks(selections, bot_token=context.bot_token)


async def report_reply_failure(
    *,
    client: AsyncWebClient,
    channel_id: str,
    thread_ts: str,
    streamer: RotatingChatStream | None,
    text: str,
) -> None:
    """
    Report a failed reply in its thread.

    If the streaming reply is already visible, the note finalizes that message
    so no half-open reply is left behind; otherwise it is posted as a new
    reply.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        channel_id (str): The ID of the channel where the post was made.
        thread_ts (str): The thread timestamp to reply to.
        streamer (RotatingChatStream | None): The reply's stream, if created.
        text (str): The note to leave.

    Returns:
        None
    """
    if streamer is not None and streamer.ts is not None:
        try:
            await streamer.stop(markdown_text=note_after_reply(text))
            return
        except Exception:
            logger.debug("Failed to stop the stream", exc_info=True)
    await client.chat_postMessage(
        channel=channel_id,
        thread_ts=thread_ts,
        text=text,
    )


async def handle_timeout_error(
    *,
    client: AsyncWebClient,
    channel_id: str,
    locale: str | None,
    thread_ts: str,
    streamer: RotatingChatStream | None,
) -> None:
    """
    Handles timeout errors by reporting them in the reply's thread.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        channel_id (str): The ID of the channel where the post was made.
        locale (Optional[str]): The locale for translation.
        thread_ts (str): The thread timestamp to reply to.
        streamer (RotatingChatStream | None): The reply's stream, if created.

    Returns:
        None
    """
    text = await translate(locale, TIMEOUT_ERROR_MESSAGE)
    await report_reply_failure(
        client=client,
        channel_id=channel_id,
        thread_ts=thread_ts,
        streamer=streamer,
        text=text,
    )


async def handle_context_window_exceeded_error(
    *,
    client: AsyncWebClient,
    channel_id: str,
    e: ContextWindowExceededError,
    thread_ts: str,
    streamer: RotatingChatStream | None,
) -> None:
    """
    Handles context window exceeded errors by reporting them in the reply's thread.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        channel_id (str): The ID of the channel where the post was made.
        e (ContextWindowExceededError): The exception that occurred.
        thread_ts (str): The thread timestamp to reply to.
        streamer (RotatingChatStream | None): The reply's stream, if created.

    Returns:
        None
    """
    text = CONTEXT_WINDOW_EXCEEDED_ERROR_MESSAGE + "\n\n" + f"Error: {e}"
    await report_reply_failure(
        client=client,
        channel_id=channel_id,
        thread_ts=thread_ts,
        streamer=streamer,
        text=text,
    )


async def handle_exception(
    *,
    client: AsyncWebClient,
    channel_id: str,
    e: Exception,
    thread_ts: str,
    streamer: RotatingChatStream | None,
) -> None:
    """
    Handles exceptions by reporting them in the reply's thread.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        channel_id (str): The ID of the channel where the post was made.
        e (Exception): The exception that occurred.
        thread_ts (str): The thread timestamp to reply to.
        streamer (RotatingChatStream | None): The reply's stream, if created.

    Returns:
        None
    """
    text = f":warning: Failed to reply: {e}"
    await report_reply_failure(
        client=client,
        channel_id=channel_id,
        thread_ts=thread_ts,
        streamer=streamer,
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
