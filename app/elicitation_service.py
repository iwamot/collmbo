"""
The questions MCP servers ask in Slack.
"""

import asyncio
import itertools
import logging
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import tzinfo
from weakref import WeakValueDictionary

from cobito import ReplyEvent, find_time_zone
from slack_sdk.web.async_client import AsyncWebClient

from app.elicitation_logic import (
    Paused,
    Press,
    Problems,
    Question,
    answered_blocks,
    needs_time_zone,
    pause_before_showing_again,
    read_answers,
    show_problems,
)
from app.home_tab_logic import read_time_zone
from app.paused_run_logic import (
    IgnoredPress,
    PausedRun,
    PressedQuestion,
    messages_in,
    read_pressed_question,
)
from app.paused_run_service import load_paused_run

logger = logging.getLogger(__name__)

# The lock of each asking message whose press is being handled.
_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def one_press_at_a_time(message_ts: str) -> asyncio.Lock:
    """
    Handle the presses of a question one after another.

    A press that waited finds the question as the one before left it: answered,
    or still to be answered.

    Args:
        message_ts (str): The asking message.

    Returns:
        asyncio.Lock: The message's lock, to hold while a press is handled.
    """
    return _locks.setdefault(message_ts, asyncio.Lock())


@dataclass(frozen=True)
class Answer:
    """A paused reply, and what it was answered."""

    run: PausedRun
    responses: dict[str, dict]


async def show_answer(
    client: AsyncWebClient,
    *,
    channel_id: str,
    message_ts: str,
    text: str,
    blocks: list[dict],
) -> None:
    """
    Show in a question's message what was answered, until Slack says so.

    The buttons may be gone though Slack did not say so, and with them the way
    to press again, so the same update is sent until Slack answers.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        channel_id (str): The channel of the message.
        message_ts (str): The message.
        text (str): Its new text.
        blocks (list[dict]): Its new blocks.
    """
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


async def find_question(client: AsyncWebClient, press: Press) -> PressedQuestion | None:
    """
    Find the question a button was pressed on, if it still waits.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        press (Press): The press.

    Returns:
        PressedQuestion | None: The question.
    """
    asking = await client.conversations_replies(
        channel=press.channel_id,
        ts=press.message_ts,
        latest=press.message_ts,
        inclusive=True,
        limit=1,
        include_all_metadata=True,
    )
    pressed = read_pressed_question(
        messages_in(asking.data), message_ts=press.message_ts
    )
    if isinstance(pressed, IgnoredPress):
        logger.log(pressed.level, pressed.reason)
        return None
    return pressed


async def time_zone_to_read_with(
    client: AsyncWebClient, press: Press, questions: Sequence[Question]
) -> tzinfo:
    """
    Look up the presser's time zone, when reading the answer needs it.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        press (Press): The press.
        questions (Sequence[Question]): The questions.

    Returns:
        tzinfo: The time zone; UTC when it is not needed or not known.
    """
    if not needs_time_zone(questions, press.action):
        return find_time_zone(None)
    user = (await client.users_info(user=press.user_id)).get("user")
    return find_time_zone(read_time_zone(user))


async def take_answer(client: AsyncWebClient, press: Press) -> Answer | None:
    """
    Take the answer of a press, which can be taken once.

    An answer is given only once its message shows who gave it and its
    buttons are gone, so that nobody can answer again. Until then a failure
    leaves the question as it was.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        press (Press): The press.

    Returns:
        Answer | None: The answer; None when the question no longer waits, or
            the form was not filled in as asked, which the message then shows
            how to fix.
    """
    pressed = await find_question(client, press)
    if pressed is None:
        return None
    run = await load_paused_run(pressed.payload)
    questions = run.questions
    responses = read_answers(
        questions,
        press.action,
        state=press.state,
        time_zone=await time_zone_to_read_with(client, press, questions),
    )
    if isinstance(responses, Problems):
        await client.chat_update(
            channel=press.channel_id,
            ts=press.message_ts,
            text=pressed.text,
            blocks=show_problems(pressed.blocks, questions, responses),
        )
        return None
    await show_answer(
        client,
        channel_id=press.channel_id,
        message_ts=press.message_ts,
        text=pressed.text,
        blocks=answered_blocks(
            pressed.blocks,
            questions,
            responses,
            action=press.action,
            user_id=press.user_id,
        ),
    )
    return Answer(run, responses)


async def set_aside_pause(
    events: AsyncIterator[ReplyEvent | Paused], paused: list[Paused]
) -> AsyncIterator[ReplyEvent]:
    """
    Give a reply's events without the pause it may end on.

    The pause is not part of the reply: its question is posted once the reply
    is done.

    Args:
        events (AsyncIterator[ReplyEvent | Paused]): The reply as it streams.
        paused (list[Paused]): Where the pause goes.

    Yields:
        ReplyEvent: The reply.
    """
    async for event in events:
        if isinstance(event, Paused):
            paused.append(event)
        else:
            yield event


async def ask(
    client: AsyncWebClient, question: Paused, *, channel_id: str, thread_ts: str
) -> None:
    """
    Post the message that asks for someone's answer.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        question (Paused): The message, which keeps the paused reply.
        channel_id (str): The channel of the reply.
        thread_ts (str): The thread of the reply.
    """
    await client.chat_postMessage(
        channel=channel_id,
        thread_ts=thread_ts,
        text=question.text,
        blocks=question.blocks,
        metadata=question.metadata,
    )
