"""
This module contains the logic for responding to new Slack posts.
"""

from collections.abc import Awaitable, Callable, Collection

from cobito import (
    Arrival,
    DisplayNames,
    FileCache,
    QueuedRequest,
    RotatingChatStream,
    add_request,
    apply_history_cut,
    collect_user_ids,
    compact_to_payload_budget,
    determine_thread_ts_to_reply,
    get_replies,
    is_post_from_bot,
    select_files,
    send_with_resend,
)
from slack_bolt.context.async_context import AsyncBoltContext
from slack_sdk.web.async_client import AsyncWebClient

from app.bolt_logic import (
    extract_bot_scopes_from_context,
    extract_user_id_from_context,
    is_asked_directly,
)
from app.conversation_service import fetch_file_blocks_for_selections, is_for_bot
from app.elicitation_logic import (
    Paused,
    PausedCall,
    Resumed,
)
from app.elicitation_service import (
    Answer,
    ask,
    only_press,
    take_answer,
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
from app.home_tab_logic import (
    extract_cancel_server_index,
    extract_disable_server_index,
    extract_enable_server_index,
)
from app.home_tab_service import act_on_home_tab, show_home_tab
from app.litellm_logic import is_resendable
from app.litellm_service import stream_reply_events
from app.mcp.oauth_control_service import (
    cancel_user_oauth_polling,
    disable_user_oauth_session,
    enable_user_oauth_session,
)
from app.mcp.oauth_session_service import expire_old_oauth_sessions
from app.message_logic import (
    FILE_BLOCK_OVERHEAD_BYTES,
    FileBlock,
    build_conversation_messages,
    redaction,
)
from app.paused_run_logic import (
    build_paused_run,
    conversation_of,
    request_of,
    resume,
    ts_of,
)
from app.paused_run_service import pause_run
from app.reply_service import (
    ReplyUnderWay,
    failure_told,
    marked_as_waiting,
    reply_under_way,
    show_reply,
    stop_told,
)
from app.s3_service import open_file_cache

# The names of the people and apps that threads mention, each looked up once
# and kept for the life of the process.
_names = DisplayNames()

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
    addressed = await is_for_bot(
        client, payload, channel_id=channel_id, bot_user_id=context.bot_user_id
    )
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
        bot_scopes=extract_bot_scopes_from_context(context),
        user_id=user_id,
        recipient_user_id=user_id,
        reply_thread_ts=reply_thread_ts,
        waiting_ts=payload["ts"],
        read_replies=read_replies,
        asked=is_asked_directly(payload, bot_user_id=context.bot_user_id),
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
        asked=True,
        request=request,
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
    asked: bool,
    request: QueuedRequest | None = None,
    turn: list[dict] | None = None,
    resumed: Resumed | None = None,
) -> None:
    """
    Stream a language model's reply to a conversation into a Slack thread.

    Marks the post being worked on, reads the conversation, and streams the
    reply, resending a conversation the model failed on before it replied.
    A failure is reported in the thread. A reply that stops for someone's
    answer is kept in the message that asks, which the answer resumes.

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
        asked (bool): Whether someone asked the bot itself, and so is told
            when the model writes nothing.
        request (QueuedRequest | None): The request from outside Slack the
            reply answers, if any, kept with a paused reply to read the
            conversation the same way again.
        turn (list[dict] | None): The messages of a paused reply so far,
            after the conversation.
        resumed (Resumed | None): The answer a paused reply goes on with.

    Returns:
        None
    """
    async with reply_under_way(
        client,
        channel_id=channel_id,
        thread_ts=reply_thread_ts,
        waiting_ts=waiting_ts,
    ) as reply:
        read = await read_replies()
        # Where a paused reply's conversation ends.
        until_ts = ts_of(read[-1], waiting_ts=waiting_ts)
        replies, file_blocks, display_names = await gather_conversation(
            client=client,
            file_cache=open_file_cache(team_id),
            replies=read,
            bot_user_id=bot_user_id,
            bot_token=bot_token,
            bot_scopes=bot_scopes,
        )
        reply.streamer = streamer = RotatingChatStream(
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
            async def pause(call: PausedCall, turn_so_far: list[dict]) -> Paused | None:
                return await pause_run(
                    call,
                    build_paused_run(
                        call,
                        channel=channel_id,
                        thread_ts=reply_thread_ts,
                        user_id=user_id,
                        # The reply goes on with what this try sent, not
                        # with what was left out for the model to take it.
                        from_ts=ts_of(sent[0], waiting_ts=waiting_ts),
                        until_ts=until_ts,
                        request=request,
                        turn=turn_so_far,
                    ),
                )

            messages = build_conversation_messages(
                sent,
                bot_user_id=bot_user_id,
                file_blocks=file_blocks,
                display_names=display_names,
                system_prompt_template=SYSTEM_PROMPT_TEMPLATE,
                redact_patterns=REDACT_PATTERNS,
                redaction_enabled=REDACTION_ENABLED,
                prompt_caching_enabled=PROMPT_CACHING_ENABLED,
                prompt_caching_ttl=PROMPT_CACHING_TTL,
            )
            turn_start = len(messages)
            messages.extend(turn or [])
            events = stream_reply_events(
                channel=channel_id,
                user_id=user_id,
                messages=messages,
                pause=pause,
                asked=asked,
                resumed=resumed,
                turn_start=turn_start,
            )
            for question in await show_reply(
                streamer, events, arrival=arrival, metadata=metadata
            ):
                await ask(
                    client,
                    question,
                    channel_id=channel_id,
                    thread_ts=reply_thread_ts,
                )

        await send_with_resend(
            replies,
            send,
            bot_user_id=bot_user_id,
            event_type=HISTORY_EVENT_TYPE,
            resendable=is_resendable,
        )


async def answer_elicitation(
    context: AsyncBoltContext,
    body: dict,
    client: AsyncWebClient,
) -> None:
    """
    Answer what an MCP server asked with the button someone pressed, and go
    on with the reply that waited for it.

    A form not filled in as asked shows what to fix and waits for the next
    press. Otherwise the message records the answer and who gave it, and its
    buttons go, so it is answered once. The message is marked while the
    press is handled, and a failure is reported in the thread as a reply's
    is.

    Args:
        context (AsyncBoltContext): The Bolt context object.
        body (dict): The block_actions payload.
        client (AsyncWebClient): The Slack AsyncWebClient instance.

    Returns:
        None
    """
    channel_id = body["container"]["channel_id"]
    message_ts = body["container"]["message_ts"]
    with only_press(message_ts) as only:
        if not only:
            return
        thread_ts = body["message"]["thread_ts"]
        nothing_shown = ReplyUnderWay()
        # Marking the message right away shows the press was taken; the
        # resumed reply finds it marked and leaves the mark to this.
        async with (
            marked_as_waiting(client, channel_id=channel_id, message_ts=message_ts),
            failure_told(
                client, nothing_shown, channel_id=channel_id, thread_ts=thread_ts
            ),
        ):
            # Only while the answer is taken, as the resumed reply tells its
            # thread of the app stopping itself.
            async with stop_told(
                client, nothing_shown, channel_id=channel_id, thread_ts=thread_ts
            ):
                answer = await take_answer(client, body)
            if answer is not None:
                await go_on_with_reply(context, body, client, answer)


async def go_on_with_reply(
    context: AsyncBoltContext, body: dict, client: AsyncWebClient, answer: Answer
) -> None:
    """
    Go on with the reply that waited for an answer.

    Args:
        context (AsyncBoltContext): The Bolt context object.
        body (dict): The block_actions payload.
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        answer (Answer): The paused reply, and what it was answered.
    """
    run = answer.run
    presser = body["user"]["id"]
    bot_user_id = context.bot_user_id

    async def read_replies() -> list[dict]:
        replies = await get_replies(
            client,
            {"thread_ts": run["thread_ts"]},
            channel_id=run["channel"],
            user_id=presser,
        )
        return conversation_of(run, replies, bot_user_id=bot_user_id)

    await answer_in_thread(
        client=client,
        channel_id=run["channel"],
        team_id=context.team_id,
        bot_user_id=bot_user_id,
        bot_token=context.bot_token,
        bot_scopes=extract_bot_scopes_from_context(context),
        # The reply goes on as the one who asked: their own tools stay theirs.
        user_id=run["user_id"],
        recipient_user_id=presser,
        reply_thread_ts=run["thread_ts"],
        waiting_ts=body["container"]["message_ts"],
        read_replies=read_replies,
        # Whoever pressed the button waits for what comes of it.
        asked=True,
        request=request_of(run),
        turn=run["turn"],
        resumed=resume(run, answer.responses),
    )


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
    await show_home_tab(client, user_id)


async def handle_enable_mcp_oauth_action(body: dict, client: AsyncWebClient) -> None:
    """
    Handle enable MCP OAuth action from Slack button.

    Args:
        body (dict): Slack event body.
        client: Slack AsyncWebClient instance.

    Returns:
        None
    """
    user_id = body["user"]["id"]
    await act_on_home_tab(
        client,
        user_id,
        lambda: enable_user_oauth_session(
            user_id,
            extract_enable_server_index(body["actions"][0]["action_id"]),
            on_update=lambda: show_home_tab(client, user_id),
        ),
    )


async def handle_disable_mcp_oauth_action(body: dict, client: AsyncWebClient) -> None:
    """
    Handle disable authentication action from home tab.

    Args:
        body (dict): Action payload from Slack.
        client (AsyncWebClient): Slack AsyncWebClient instance.

    Returns:
        None
    """
    user_id = body["user"]["id"]
    await act_on_home_tab(
        client,
        user_id,
        lambda: disable_user_oauth_session(
            user_id, extract_disable_server_index(body["actions"][0]["action_id"])
        ),
    )


async def handle_cancel_mcp_oauth_action(body: dict, client: AsyncWebClient) -> None:
    """
    Handle cancel OAuth polling action from home tab.

    Args:
        body (dict): Action payload from Slack.
        client (AsyncWebClient): Slack AsyncWebClient instance.

    Returns:
        None
    """
    user_id = body["user"]["id"]
    await act_on_home_tab(
        client,
        user_id,
        lambda: cancel_user_oauth_polling(
            user_id, extract_cancel_server_index(body["actions"][0]["action_id"])
        ),
    )
