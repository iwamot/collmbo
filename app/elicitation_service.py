"""
The questions MCP servers ask in Slack.
"""

import asyncio
import itertools
import logging
from collections.abc import AsyncIterator, Generator
from contextlib import contextmanager
from dataclasses import dataclass

from cobito import ReplyEvent
from slack_sdk.web.async_client import AsyncWebClient

from app.elicitation_logic import (
    BUTTON_ACTIONS,
    Paused,
    Problems,
    answered_blocks,
    needs_time_zone,
    pause_before_showing_again,
    read_answers,
    show_problems,
)
from app.paused_run_logic import IgnoredPress, questions_of, read_pressed_question
from app.paused_run_service import load_paused_run

logger = logging.getLogger(__name__)

# The asking messages whose press is being handled.
_answering: set[str] = set()


@contextmanager
def only_press(message_ts: str) -> Generator[bool]:
    """
    Handle one press of a question at a time.

    Args:
        message_ts (str): The asking message.

    Yields:
        bool: Whether this is the only press being handled. Another one, made
            while the body runs, is told it is not.
    """
    if message_ts in _answering:
        yield False
        return
    _answering.add(message_ts)
    try:
        yield True
    finally:
        _answering.discard(message_ts)


@dataclass(frozen=True)
class Answer:
    """A paused reply, and what it was answered."""

    run: dict
    responses: dict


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


async def take_answer(client: AsyncWebClient, body: dict) -> Answer | None:
    """
    Take the answer of a press, which can be taken once.

    An answer is given only once its message shows who gave it and its
    buttons are gone, so that nobody can answer again. Until then a failure
    leaves the question as it was.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        body (dict): The block_actions payload.

    Returns:
        Answer | None: The answer; None when the question no longer waits, or
            the form was not filled in as asked, which the message then shows
            how to fix.
    """
    channel_id = body["container"]["channel_id"]
    message_ts = body["container"]["message_ts"]
    presser = body["user"]["id"]
    action = BUTTON_ACTIONS[body["actions"][0]["action_id"]]
    asking = await client.conversations_replies(
        channel=channel_id,
        ts=message_ts,
        latest=message_ts,
        inclusive=True,
        limit=1,
        include_all_metadata=True,
    )
    pressed = read_pressed_question(asking.get("messages", []), message_ts=message_ts)
    if isinstance(pressed, IgnoredPress):
        logger.log(pressed.level, pressed.reason)
        return None
    run = await load_paused_run(pressed.payload)
    questions = questions_of(run)
    time_zone = None
    if needs_time_zone(questions, action):
        time_zone = (await client.users_info(user=presser))["user"].get("tz")
    responses = read_answers(
        questions, action, state=body.get("state"), time_zone=time_zone
    )
    if isinstance(responses, Problems):
        await client.chat_update(
            channel=channel_id,
            ts=message_ts,
            text=pressed.text,
            blocks=show_problems(pressed.blocks, questions, responses),
        )
        return None
    await show_answer(
        client,
        channel_id=channel_id,
        message_ts=message_ts,
        text=pressed.text,
        blocks=answered_blocks(
            pressed.blocks, questions, responses, action=action, user_id=presser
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
