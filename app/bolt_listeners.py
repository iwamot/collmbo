"""
This module contains the logic for responding to new Slack posts.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from cobito import (
    Arrival,
    DisplayNames,
    FileCache,
    QueuedRequest,
    add_request,
    apply_history_cut,
    collect_user_ids,
    compact_to_payload_budget,
    get_replies,
    is_post_from_bot,
    select_files,
    send_with_resend,
)
from slack_bolt.context.async_context import AsyncBoltContext
from slack_sdk.web.async_client import AsyncWebClient

from app.bolt_logic import (
    Bot,
    acting_user,
    bot_of,
    is_asked_directly,
    read_post,
)
from app.conversation_service import fetch_file_blocks_for_selections, is_for_bot
from app.elicitation_logic import (
    Paused,
    PausedCall,
    Press,
    Resumed,
    read_press,
)
from app.elicitation_service import (
    Answer,
    ask,
    one_press_at_a_time,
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
    SYSTEM_PROMPT_TEMPLATE,
)
from app.home_tab_logic import (
    extract_cancel_server_index,
    extract_disable_server_index,
    extract_enable_server_index,
    read_action_id,
    read_user_id,
)
from app.home_tab_service import act_on_home_tab, show_home_tab
from app.litellm_logic import is_resendable
from app.litellm_service import stream_reply_events
from app.mcp.oauth_control_service import (
    cancel_user_oauth_polling,
    disable_user_oauth_session,
    enable_user_oauth_session,
)
from app.message_logic import (
    FILE_BLOCK_OVERHEAD_BYTES,
    FileBlock,
    build_conversation_messages,
    masks_to_apply,
)
from app.paused_run_logic import (
    build_paused_run,
    conversation_of,
    resume,
)
from app.paused_run_service import pause_run
from app.reply_service import OpenReply, open_reply, show_reply

# The names of the people and apps that threads mention, each looked up once
# and kept for the life of the process.
_names = DisplayNames()

# The message metadata event Collmbo records where a conversation was cut.
HISTORY_EVENT_TYPE = "collmbo_history"

MASKS = masks_to_apply(
    [
        (REDACT_EMAIL_PATTERN, "[EMAIL]"),
        (REDACT_CREDIT_CARD_PATTERN, "[CREDIT CARD]"),
        (REDACT_PHONE_PATTERN, "[PHONE]"),
        (REDACT_SSN_PATTERN, "[SSN]"),
        (REDACT_USER_DEFINED_PATTERN, "[REDACTED]"),
    ],
    enabled=REDACTION_ENABLED,
)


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
    if is_post_from_bot(payload):
        return

    post = read_post(payload, user_id=acting_user(context))
    if post is None:
        return
    bot = bot_of(context)
    if isinstance(bot, ValueError):
        raise bot
    addressed = await is_for_bot(
        client, payload, channel_id=post.channel_id, bot_user_id=bot.user_id
    )
    if not addressed:
        return

    async def read_replies() -> list[dict]:
        return await get_replies(
            client, payload, channel_id=post.channel_id, user_id=post.user_id
        )

    async with open_reply(
        client,
        channel_id=post.channel_id,
        thread_ts=post.thread_ts,
        team_id=context.team_id,
        recipient_user_id=post.user_id,
        waiting_ts=post.ts,
    ) as reply:
        await answer_in_thread(
            reply,
            client=client,
            channel_id=post.channel_id,
            bot=bot,
            user_id=post.user_id,
            reply_thread_ts=post.thread_ts,
            waiting_ts=post.ts,
            read_replies=read_replies,
            asked=is_asked_directly(payload, bot_user_id=bot.user_id),
        )


async def answer_queued_request(
    *,
    client: AsyncWebClient,
    request: QueuedRequest,
    thread_ts: str,
    team_id: str | None,
    bot: Bot,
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
        bot (Bot): Collmbo.

    Returns:
        None
    """

    async def read_replies() -> list[dict]:
        replies = await get_replies(
            client,
            {"thread_ts": thread_ts},
            channel_id=request.channel,
            user_id=bot.user_id,
        )
        return add_request(replies, request, bot_user_id=bot.user_id)

    async with open_reply(
        client,
        channel_id=request.channel,
        thread_ts=thread_ts,
        team_id=team_id,
        # The stream shows live to its recipient only. A request is nobody's,
        # so that is Collmbo itself, and the reply appears once it is done.
        recipient_user_id=bot.user_id,
        waiting_ts=thread_ts,
    ) as reply:
        await answer_in_thread(
            reply,
            client=client,
            channel_id=request.channel,
            bot=bot,
            # Nobody Slack verified asked, so no one's own tools are offered.
            user_id=None,
            reply_thread_ts=thread_ts,
            waiting_ts=thread_ts,
            read_replies=read_replies,
            asked=True,
            request=request,
        )


async def answer_in_thread(
    reply: OpenReply,
    *,
    client: AsyncWebClient,
    channel_id: str,
    bot: Bot,
    user_id: str | None,
    reply_thread_ts: str,
    waiting_ts: str,
    read_replies: Callable[[], Awaitable[list[dict]]],
    asked: bool,
    request: QueuedRequest | None = None,
    resumed: Resumed | None = None,
) -> None:
    """
    Stream a language model's reply to a conversation into a Slack thread.

    Reads the conversation and streams the reply, resending a conversation
    the model failed on before it replied. A reply that stops for someone's
    answer is kept in the message that asks, which the answer resumes.

    Args:
        reply (OpenReply): The reply to make.
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        channel_id (str): The channel to reply in.
        bot (Bot): Collmbo.
        user_id (str | None): The Slack user the reply is for, whose own
            tools are offered in a DM; None for nobody.
        reply_thread_ts (str): The thread to reply in.
        waiting_ts (str): The post that is marked while the reply is worked on.
        read_replies (Callable[[], Awaitable[list[dict]]]): Reads the
            conversation, as Slack replies in chronological order.
        asked (bool): Whether someone asked the bot itself, and so is told
            when the model writes nothing.
        request (QueuedRequest | None): The request from outside Slack the
            reply answers, if any, kept with a paused reply to read the
            conversation the same way again.
        resumed (Resumed | None): The answer a paused reply goes on with.

    Returns:
        None
    """
    read = await read_replies()
    conversation = await gather_conversation(
        client=client, file_cache=reply.file_cache, replies=read, bot=bot
    )
    # The model part is treated as if it ran elsewhere, as Welt treats
    # its agent: a failure before anything of the reply streamed is
    # resent, once as it was, then without the oldest turns (see
    # `cobito.send_with_resend`). One after it started is not, since tools
    # may already have run, and neither is the model going quiet past its
    # timeout, which no overflow causes.

    async def send(sent: list[dict], metadata: dict | None, arrival: Arrival) -> None:
        async def pause(call: PausedCall, turn: list[dict]) -> Paused | None:
            run = build_paused_run(
                call,
                channel=channel_id,
                thread_ts=reply_thread_ts,
                user_id=user_id,
                waiting_ts=waiting_ts,
                read=read,
                sent=sent,
                request=request,
                turn=turn,
            )
            return await pause_run(call, run)

        events = stream_reply_events(
            channel=channel_id,
            user_id=user_id,
            messages=build_conversation_messages(
                sent,
                bot_user_id=bot.user_id,
                file_blocks=conversation.file_blocks,
                display_names=conversation.display_names,
                system_prompt_template=SYSTEM_PROMPT_TEMPLATE,
                masks=MASKS,
                prompt_caching_enabled=PROMPT_CACHING_ENABLED,
                prompt_caching_ttl=PROMPT_CACHING_TTL,
            ),
            pause=pause,
            asked=asked,
            resumed=resumed,
        )
        for question in await show_reply(
            reply.streamer, events, arrival=arrival, metadata=metadata
        ):
            await ask(
                client, question, channel_id=channel_id, thread_ts=reply_thread_ts
            )

    await send_with_resend(
        conversation.replies,
        send,
        bot_user_id=bot.user_id,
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
    press = read_press(body)
    if isinstance(press, ValueError):
        raise press
    bot = bot_of(context)
    if isinstance(bot, ValueError):
        raise bot
    # Marking the message right away shows the press was taken.
    async with (
        one_press_at_a_time(press.message_ts),
        open_reply(
            client,
            channel_id=press.channel_id,
            thread_ts=press.thread_ts,
            team_id=context.team_id,
            recipient_user_id=press.user_id,
            waiting_ts=press.message_ts,
        ) as reply,
    ):
        answer = await take_answer(client, press)
        if answer is not None:
            await go_on_with_reply(
                reply, client=client, bot=bot, press=press, answer=answer
            )


async def go_on_with_reply(
    reply: OpenReply,
    *,
    client: AsyncWebClient,
    bot: Bot,
    press: Press,
    answer: Answer,
) -> None:
    """
    Go on with the reply that waited for an answer.

    Args:
        reply (OpenReply): The reply to go on in.
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        bot (Bot): Collmbo.
        press (Press): The press that gave the answer.
        answer (Answer): The paused reply, and what it was answered.
    """
    run = answer.run

    async def read_replies() -> list[dict]:
        replies = await get_replies(
            client,
            {"thread_ts": run.thread_ts},
            channel_id=run.channel,
            user_id=press.user_id,
        )
        return conversation_of(run, replies, bot_user_id=bot.user_id)

    await answer_in_thread(
        reply,
        client=client,
        channel_id=run.channel,
        bot=bot,
        # The reply goes on as the one who asked: their own tools stay theirs.
        user_id=run.user_id,
        reply_thread_ts=run.thread_ts,
        waiting_ts=press.message_ts,
        read_replies=read_replies,
        # Whoever pressed the button waits for what comes of it.
        asked=True,
        request=run.request,
        resumed=resume(run, answer.responses),
    )


@dataclass(frozen=True)
class Conversation:
    """What the model is sent of a thread."""

    replies: list[dict]
    # The downloaded files by Slack file ID.
    file_blocks: dict[str, FileBlock]
    # The names by Slack ID.
    display_names: dict[str, str]


async def gather_conversation(
    *,
    client: AsyncWebClient,
    file_cache: FileCache | None,
    replies: list[dict],
    bot: Bot,
) -> Conversation:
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
        bot (Bot): Collmbo.

    Returns:
        Conversation: The conversation.
    """
    replies = apply_history_cut(
        replies,
        bot_user_id=bot.user_id,
        event_type=HISTORY_EVENT_TYPE,
    )
    selections = select_files(
        replies,
        bot_user_id=bot.user_id,
        bot_scopes=bot.scopes,
        allowed_modalities=FILE_INPUT_MODALITIES,
    )
    # Names are read before the thread is trimmed, so what the budget counts
    # is the text the request will carry.
    display_names = await _names.fetch(
        client, collect_user_ids(replies, bot_user_id=bot.user_id)
    )
    kept_replies, selections = compact_to_payload_budget(
        replies,
        selections,
        bot_user_id=bot.user_id,
        display_names=display_names,
        file_overhead_bytes=FILE_BLOCK_OVERHEAD_BYTES,
        masks=MASKS,
    )
    file_blocks = await fetch_file_blocks_for_selections(
        bot.token, selections, file_cache
    )
    return Conversation(kept_replies, file_blocks, display_names)


async def handle_app_home_opened(client: AsyncWebClient, event: dict) -> None:
    """
    Handle app_home_opened event to display MCP server information.

    Args:
        client (AsyncWebClient): Slack AsyncWebClient instance.
        event (dict): The app_home_opened event payload.

    Returns:
        None
    """
    user_id = read_user_id(event)
    if user_id is not None:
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
    user_id = read_user_id(body)
    if user_id is None:
        return

    async def enable() -> None:
        index = extract_enable_server_index(read_action_id(body))
        if isinstance(index, ValueError):
            raise index
        await enable_user_oauth_session(
            user_id, index, on_update=lambda: show_home_tab(client, user_id)
        )

    await act_on_home_tab(client, user_id, enable)


async def handle_disable_mcp_oauth_action(body: dict, client: AsyncWebClient) -> None:
    """
    Handle disable authentication action from home tab.

    Args:
        body (dict): Action payload from Slack.
        client (AsyncWebClient): Slack AsyncWebClient instance.

    Returns:
        None
    """
    user_id = read_user_id(body)
    if user_id is None:
        return

    async def disable() -> None:
        index = extract_disable_server_index(read_action_id(body))
        if isinstance(index, ValueError):
            raise index
        await disable_user_oauth_session(user_id, index)

    await act_on_home_tab(client, user_id, disable)


async def handle_cancel_mcp_oauth_action(body: dict, client: AsyncWebClient) -> None:
    """
    Handle cancel OAuth polling action from home tab.

    Args:
        body (dict): Action payload from Slack.
        client (AsyncWebClient): Slack AsyncWebClient instance.

    Returns:
        None
    """
    user_id = read_user_id(body)
    if user_id is None:
        return

    async def cancel() -> None:
        index = extract_cancel_server_index(read_action_id(body))
        if isinstance(index, ValueError):
            raise index
        await cancel_user_oauth_polling(user_id, index)

    await act_on_home_tab(client, user_id, cancel)
