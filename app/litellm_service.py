"""
This module provides functions to interact with the LiteLLM API.
"""

import logging
import os
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass
from typing import cast

import litellm
from cobito import ReplyEvent, TextDelta
from litellm.litellm_core_utils.streaming_handler import CustomStreamWrapper
from litellm.types.utils import ModelResponse

from app.elicitation_logic import Paused, Resumed, resumed_tool_calls
from app.env import (
    LLM_DROP_PARAMS,
    LLM_MAX_TOKENS,
    LLM_MODEL,
    LLM_REASONING_EFFORT,
    LLM_TEMPERATURE,
    LLM_TIMEOUT_SECONDS,
)
from app.litellm_logic import (
    EndReply,
    NoAnswer,
    Turn,
    UnansweredError,
    decide_after_turn,
    is_file_sent,
    is_finished,
    read_chunk,
    read_finish_reason,
    read_turn,
)
from app.tools_logic import (
    AbandonReply,
    ContinueReply,
    RejectedToolCallsError,
    collect_tool_names,
    decide_after_tool_calls,
    tools_for_model,
)
from app.tools_service import (
    PauseReply,
    get_all_tools,
    process_tool_calls,
)

logger = logging.getLogger(__name__)

litellm.drop_params = True


@dataclass(frozen=True)
class TurnRead:
    """A turn of the model, read to its end."""

    turn: Turn
    finish_reason: str | None
    # Whether the provider said why the turn ended.
    finished: bool


async def stream_turn(
    *,
    messages: list[dict],
    user_id: str | None,
    tools: list[dict],
    reads: list[TurnRead],
) -> AsyncGenerator[ReplyEvent]:
    """
    Have the model take a turn, and yield what it streams.

    The turn is given only once it was read to its end: one that fails, or
    that the caller stops reading, gives none. Either way the model's stream
    is closed.

    Args:
        messages (list[dict]): The conversation so far.
        user_id (str | None): Who the reply is for.
        tools (list[dict]): The tools the model may call.
        reads (list[TurnRead]): Where the turn goes.

    Yields:
        ReplyEvent: The turn as it streams.
    """
    stream = await start_litellm_stream(
        temperature=LLM_TEMPERATURE, messages=messages, user=user_id, tools=tools
    )
    chunks: list[ModelResponse] = []
    text = ""
    thinking = False
    # The stream is left at its final chunk, and the reply may be read no
    # further, so it is closed here rather than whenever it is collected.
    async with stream:
        async for chunk in stream:
            chunks.append(cast("ModelResponse", chunk))
            reading = read_chunk(chunks[-1], thinking=thinking, said=text)
            thinking = reading.thinking
            text += reading.text
            for event in reading.events:
                yield event
            if reading.last:
                break
    reads.append(
        TurnRead(
            turn=read_turn(text, chunks),
            finish_reason=read_finish_reason(chunks),
            finished=is_finished(
                received_any=stream.received_any_finish_reason,
                received=stream.received_finish_reason,
            ),
        )
    )


async def start_litellm_stream(
    *,
    temperature: float | None,
    messages: list[dict],
    user: str | None,
    tools: list[dict],
) -> CustomStreamWrapper:
    """
    Starts a LiteLLM stream for generating completions.

    Args:
        temperature (float | None): The temperature for sampling; None
            leaves it to the model.
        messages (list[dict]): The list of messages to send to the API.
        user (str | None): The user ID of the person making the request;
            None for a request from outside Slack.
        tools (list[dict]): The tools to offer to the model.

    Returns:
        CustomStreamWrapper: The stream wrapper for the response.
    """
    response = await litellm.acompletion(
        model=LLM_MODEL,
        messages=messages,
        max_tokens=LLM_MAX_TOKENS,
        temperature=temperature,
        reasoning_effort=LLM_REASONING_EFFORT,
        user=user,
        stream=True,
        # Bounds the wait for the next streamed chunk. A reply that keeps
        # streaming is never cut off by this.
        timeout=LLM_TIMEOUT_SECONDS,
        aws_region_name=os.environ.get("AWS_REGION_NAME"),
        additional_drop_params=list(LLM_DROP_PARAMS),
        tools=tools,
    )
    if not isinstance(response, CustomStreamWrapper):
        raise TypeError("Expected CustomStreamWrapper when streaming is enabled")
    return response


async def stream_reply_events(
    *,
    channel: str,
    user_id: str | None,
    messages: list[dict],
    pause: PauseReply,
    asked: bool,
    resumed: Resumed | None = None,
    turn_start: int,
) -> AsyncGenerator[ReplyEvent | Paused]:
    """
    Runs the reply with LiteLLM, turn by turn, and yields what it streams.

    Each turn streams the model's text. A turn that ends with tool calls runs
    them, yielding each as it starts and ends, and starts the next turn; a
    turn without them ends the reply. The turns' assistant and tool messages
    are appended to `messages`. A tool call that stops for the user's input
    pauses the reply, which ends on `Paused`. A reply that ends with nothing
    written may end on a note saying so (see `needs_empty_reply_note`), which
    is not kept in `messages`. A caller that stops reading
    before the end closes it, and it closes the model's stream it was reading.

    Args:
        channel (str): The Slack channel ID.
        user_id (str | None): The user ID of the person who initiated the
            conversation; None for a request from outside Slack.
        messages (list[dict]): The conversation so far.
        pause (PauseReply): Keeps a paused reply.
        asked (bool): Whether someone asked the bot itself, and so waits for
            an answer.
        resumed (Resumed | None): The answer a paused reply goes on with:
            its tool calls run first, the paused one with the answer.
        turn_start (int): Where the reply's own messages start in `messages`.

    Yields:
        ReplyEvent | Paused: The reply as it streams, and the pause.

    Raises:
        RejectedToolCallsError: When the model keeps calling tools it cannot use.
        UnansweredError: When the model's stream held no answer.
    """
    rejected_tool_rounds = 0
    sent_file = False
    tool_calls = resumed_tool_calls(resumed)
    # The same for the whole reply, though the servers' tools may be loaded
    # again meanwhile: Claude refuses its thinking back with other tools.
    loaded = get_all_tools(channel=channel, user_id=user_id)
    tools = tools_for_model(loaded)
    tool_names = collect_tool_names(loaded)
    while True:
        if not tool_calls:
            reads: list[TurnRead] = []
            async with aclosing(
                stream_turn(
                    messages=messages, user_id=user_id, tools=tools, reads=reads
                )
            ) as turn_events:
                async for event in turn_events:
                    yield event
            [read] = reads
            turn = read.turn
            step = decide_after_turn(
                turn,
                earlier=messages[turn_start:],
                finish_reason=read.finish_reason,
                finished=read.finished,
                sent_file=sent_file,
                asked=asked,
            )
            if isinstance(step, NoAnswer):
                raise UnansweredError("The model's stream ended with no answer in it")
            messages.append(turn.message)
            for skipped_call in turn.skipped:
                logger.warning("Skipped non-function tool call: %s", skipped_call)
            if isinstance(step, EndReply):
                if step.note is not None:
                    logger.warning(
                        "The model ended without a reply (finish reason: %s)",
                        step.finish_reason,
                    )
                    yield TextDelta(text=step.note)
                return
            tool_calls = step.tool_calls

        rejections: list[str] = []
        async with aclosing(
            process_tool_calls(
                tool_calls=tool_calls,
                messages=messages,
                turn_start=turn_start,
                tool_names=tool_names,
                rejections=rejections,
                pause=pause,
                resumed=resumed,
                user_id=user_id,
            )
        ) as events:
            async for event in events:
                yield event
                sent_file = sent_file or is_file_sent(event)
                if isinstance(event, Paused):
                    return
        tool_calls = []
        resumed = None
        match decide_after_tool_calls(rejections, rejected_tool_rounds):
            case AbandonReply(message=message):
                raise RejectedToolCallsError(message)
            case ContinueReply(rejected_tool_rounds=rounds):
                rejected_tool_rounds = rounds
