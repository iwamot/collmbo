"""
This module contains the logic for responding to new Slack posts.
"""

import asyncio
import itertools
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from contextlib import aclosing
from dataclasses import asdict
from typing import cast

from cobito import (
    REPLY_FAILURE_TEXT,
    TIMEOUT_TEXT,
    Arrival,
    DisplayNames,
    FileCache,
    FileToFetch,
    ParentMentions,
    QueuedRequest,
    ReplyEvent,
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
from slack_bolt.context.async_context import AsyncBoltContext
from slack_sdk.web.async_client import AsyncWebClient

from app.bolt_logic import (
    extract_bot_scopes_from_context,
    extract_user_id_from_context,
    is_asked_directly,
)
from app.elicitation_logic import (
    BUTTON_ACTIONS,
    Paused,
    PausedCall,
    Problems,
    Question,
    Resumed,
    answered_blocks,
    awaits_answer,
    needs_time_zone,
    pause_before_showing_again,
    question_text,
    read_answers,
    read_paused_metadata,
    read_questions,
    replies_between,
    show_problems,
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
from app.litellm_logic import is_model_timeout, without_thinking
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
    build_conversation_messages,
    build_file_block,
    redaction,
)
from app.paused_run_service import keep_paused_run, load_paused_run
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
        # Only a post that neither mentions the bot nor is in a DM gets
        # here, so it may well be in a thread among people, where a note
        # would be noise. In the bot's own thread, a person can mention the
        # bot to be answered.
        logger.exception(
            "Could not tell whether a post is meant for the bot, so it is "
            "left unanswered (channel: %s, thread: %s)",
            channel_id,
            reply_thread_ts,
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
    waiting = None
    streamer = None
    file_cache = None
    try:
        file_cache = open_file_cache(team_id)
        waiting = WaitingReaction(client, channel_id=channel_id, message_ts=waiting_ts)
        await waiting.add()
        read = await read_replies()
        # Where a paused reply's conversation ends. A post outside a thread
        # is read as a reply of its own without a ts; it is the waiting post.
        until_ts = read[-1].get("ts", waiting_ts)
        replies, file_blocks, display_names = await gather_conversation(
            client=client,
            file_cache=file_cache,
            replies=read,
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
            async def pause(call: PausedCall, turn_so_far: list[dict]) -> Paused | None:
                metadata = await keep_paused_run(
                    {
                        "channel": channel_id,
                        "thread_ts": reply_thread_ts,
                        "user_id": user_id,
                        # The reply goes on with what this try sent, not
                        # with what was left out for the model to take it.
                        "from_ts": sent[0].get("ts", waiting_ts),
                        "until_ts": until_ts,
                        "request": None if request is None else asdict(request),
                        "turn": without_thinking(turn_so_far),
                        "tool_calls": list(call.tool_calls),
                        "server": call.server_name,
                        "result": call.result,
                    }
                )
                if metadata is None:
                    return None
                return Paused(
                    blocks=call.blocks,
                    text=question_text(call.server_name, call.questions),
                    metadata=metadata,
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
            paused: list[Paused] = []
            # A failed Slack call stops the reading here, so the reply is
            # closed here too, and the model's stream with it.
            async with aclosing(
                stream_reply_events(
                    channel=channel_id,
                    user_id=user_id,
                    messages=messages,
                    pause=pause,
                    asked=asked,
                    resumed=resumed,
                    turn_start=turn_start,
                )
            ) as reply:
                await render_reply_to_slack(
                    streamer=streamer,
                    events=arrival.watch(_set_aside_pause(reply, paused)),
                    metadata=metadata,
                )
            for question in paused:
                await client.chat_postMessage(
                    channel=channel_id,
                    thread_ts=reply_thread_ts,
                    text=question.text,
                    blocks=question.blocks,
                    metadata=question.metadata,
                )

        await send_with_resend(
            replies,
            send,
            bot_user_id=bot_user_id,
            event_type=HISTORY_EVENT_TYPE,
            resendable=lambda error: not is_model_timeout(error),
        )
    except Exception as e:
        if is_model_timeout(e):
            logger.warning("The model went quiet", exc_info=True)
            text = TIMEOUT_TEXT
        else:
            logger.exception("Failed to reply")
            # An error meant for the user says what they can do about it;
            # any other stays in the log.
            text = str(e) if isinstance(e, UserFacingError) else REPLY_FAILURE_TEXT
        await report_reply_failure(
            client,
            channel_id=channel_id,
            thread_ts=reply_thread_ts,
            streamer=streamer,
            text=text,
        )
    finally:
        if waiting is not None:
            await waiting.clear()
        if file_cache is not None:
            await file_cache.settle()


async def _set_aside_pause(
    events: AsyncIterator[ReplyEvent | Paused], paused: list[Paused]
) -> AsyncIterator[ReplyEvent]:
    # The pause is not part of the reply: its question is posted once the
    # reply is done.
    async for event in events:
        if isinstance(event, Paused):
            paused.append(event)
        else:
            yield event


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
    if message_ts in _answering:
        return
    _answering.add(message_ts)
    # Marking the message right away shows the press was taken; the resumed
    # reply finds it marked and leaves the mark to this.
    waiting = WaitingReaction(client, channel_id=channel_id, message_ts=message_ts)
    try:
        await waiting.add()
        await _answer_elicitation(
            context=context,
            body=body,
            client=client,
            channel_id=channel_id,
            message_ts=message_ts,
        )
    except Exception:
        logger.exception("Failed to answer a question")
        await report_reply_failure(
            client,
            channel_id=channel_id,
            thread_ts=body["message"]["thread_ts"],
            streamer=None,
        )
    finally:
        await waiting.clear()
        _answering.discard(message_ts)


# The asking messages whose press is being handled, so that two presses at
# once do not both answer.
_answering: set[str] = set()


async def _answer_elicitation(
    *,
    context: AsyncBoltContext,
    body: dict,
    client: AsyncWebClient,
    channel_id: str,
    message_ts: str,
) -> None:
    presser = body["user"]["id"]
    action = BUTTON_ACTIONS[body["actions"][0]["action_id"]]
    response = await client.conversations_replies(
        channel=channel_id,
        ts=message_ts,
        latest=message_ts,
        inclusive=True,
        limit=1,
        include_all_metadata=True,
    )
    message = next(
        (m for m in response.get("messages", []) if m.get("ts") == message_ts), None
    )
    payload = read_paused_metadata(message)
    if message is None or payload is None:
        logger.warning("Pressed a question that keeps no paused reply")
        return
    if not awaits_answer(message["blocks"]):
        logger.info("Pressed a question that was answered already")
        return
    run = await load_paused_run(payload)
    # Only questions that could be read were asked and kept.
    questions = cast("list[Question]", read_questions(run["result"]["inputRequests"]))
    time_zone = None
    if action == "accept" and needs_time_zone(questions):
        time_zone = (await client.users_info(user=presser))["user"].get("tz")
    responses = read_answers(
        questions, action, state=body.get("state"), time_zone=time_zone
    )
    if isinstance(responses, Problems):
        await client.chat_update(
            channel=channel_id,
            ts=message_ts,
            text=message.get("text", ""),
            blocks=show_problems(message["blocks"], questions, responses),
        )
        return
    await _show_answer(
        client,
        channel_id=channel_id,
        message_ts=message_ts,
        text=message.get("text", ""),
        blocks=answered_blocks(
            message["blocks"], questions, responses, action=action, user_id=presser
        ),
    )
    request = None if run.get("request") is None else QueuedRequest(**run["request"])
    bot_user_id = context.bot_user_id

    async def read_replies() -> list[dict]:
        replies = await get_replies(
            client,
            {"thread_ts": run["thread_ts"]},
            channel_id=run["channel"],
            user_id=presser,
        )
        # A reply paused by a version that did not keep "from_ts" has none.
        kept = replies_between(
            replies, from_ts=run.get("from_ts"), until_ts=run["until_ts"]
        )
        if request is None:
            return kept
        return add_request(kept, request, bot_user_id=bot_user_id)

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
        waiting_ts=message_ts,
        read_replies=read_replies,
        # Whoever pressed the button waits for what comes of it.
        asked=True,
        request=request,
        turn=run["turn"],
        resumed=Resumed(
            tool_calls=tuple(run["tool_calls"]),
            input_responses=responses,
            request_state=run["result"].get("requestState"),
        ),
    )


async def _show_answer(
    client: AsyncWebClient,
    *,
    channel_id: str,
    message_ts: str,
    text: str,
    blocks: list[dict],
) -> None:
    # The buttons may be gone though Slack did not say so, and with them the
    # way to press again, so the same update is sent until Slack answers.
    for tries in itertools.count(1):
        try:
            await client.chat_update(
                channel=channel_id, ts=message_ts, text=text, blocks=blocks
            )
            return
        except Exception as error:
            pause = pause_before_showing_again(error, tries=tries)
            if pause is None:
                raise
            logger.warning(
                "No answer to showing what was answered; sending it again",
                exc_info=True,
            )
            await asyncio.sleep(pause)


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
