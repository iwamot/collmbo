"""
This module provides functions to interact with the LiteLLM API.
"""

import logging
import os
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import assert_never, cast

import litellm
from cobito import ReplyEvent, TextDelta
from litellm.litellm_core_utils.streaming_handler import CustomStreamWrapper
from litellm.types.utils import ModelResponse

from app.elicitation_logic import (
    Paused,
    Resumed,
    calls_to_run,
    resumed_tool_calls,
    turn_so_far,
)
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
    RunTools,
    TurnRead,
    TurnSoFar,
    UnansweredError,
    decide_after_turn,
    has_sent_file,
    read_chunk,
    read_whole_turn,
)
from app.tools_logic import (
    AbandonReply,
    CallEnd,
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
    so_far = TurnSoFar()
    # The stream is left at its final chunk, and the reply may be read no
    # further, so it is closed here rather than whenever it is collected.
    async with stream:
        async for chunk in stream:
            chunks.append(cast("ModelResponse", chunk))
            reading = read_chunk(chunks[-1], so_far)
            so_far = reading.so_far
            for event in reading.events:
                yield event
            if reading.last:
                break
    reads.append(
        read_whole_turn(
            so_far.text,
            chunks,
            litellm.stream_chunk_builder(chunks),
            received_any=stream.received_any_finish_reason,
            received=stream.received_finish_reason,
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


async def take_turn(
    *,
    messages: list[dict],
    turn: list[dict],
    user_id: str | None,
    tools: list[dict],
    sent_file: bool,
    asked: bool,
    steps: list[RunTools | EndReply],
) -> AsyncGenerator[ReplyEvent]:
    """
    Have the model take a turn of a reply, and decide what comes after it.

    Args:
        messages (list[dict]): The conversation the reply answers.
        turn (list[dict]): The reply's messages so far. The model's is added.
        user_id (str | None): Who the reply is for.
        tools (list[dict]): The tools the model may call.
        sent_file (bool): Whether the reply sent a file to the thread.
        asked (bool): Whether someone asked the bot itself.
        steps (list[RunTools | EndReply]): Where what the reply does next goes.

    Yields:
        ReplyEvent: The turn as it streams.

    Raises:
        UnansweredError: When the model's stream held no answer.
    """
    reads: list[TurnRead] = []
    async with aclosing(
        stream_turn(
            messages=[*messages, *turn], user_id=user_id, tools=tools, reads=reads
        )
    ) as events:
        async for event in events:
            yield event
    [read] = reads
    step = decide_after_turn(read, earlier=turn, sent_file=sent_file, asked=asked)
    if isinstance(step, NoAnswer):
        raise UnansweredError("The model's stream ended with no answer in it")
    for skipped_call in read.turn.skipped:
        logger.warning("Skipped non-function tool call: %s", skipped_call)
    turn.append(read.turn.message)
    steps.append(step)


async def stream_reply_events(
    *,
    channel: str,
    user_id: str | None,
    messages: list[dict],
    pause: PauseReply,
    asked: bool,
    resumed: Resumed | None,
) -> AsyncGenerator[ReplyEvent | Paused]:
    """
    Runs the reply with LiteLLM, turn by turn, and yields what it streams.

    Each turn streams the model's text. A turn that ends with tool calls runs
    them, yielding each as it starts and ends, and starts the next turn; a
    turn without them ends the reply. A tool call that stops for the user's
    input pauses the reply, which ends on `Paused`. A reply that ends with
    nothing written may end on a note saying so (see
    `needs_empty_reply_note`), which the model is never sent. A caller that
    stops reading before the end closes it, and it closes the model's stream
    it was reading.

    Args:
        channel (str): The Slack channel ID.
        user_id (str | None): The user ID of the person who initiated the
            conversation; None for a request from outside Slack.
        messages (list[dict]): The conversation the reply answers.
        pause (PauseReply): Keeps a paused reply.
        asked (bool): Whether someone asked the bot itself, and so waits for
            an answer.
        resumed (Resumed | None): The answer a paused reply goes on with:
            its tool calls run first, the paused one with the answer.

    Yields:
        ReplyEvent | Paused: The reply as it streams, and the pause.

    Raises:
        RejectedToolCallsError: When the model keeps calling tools it cannot use.
        UnansweredError: When the model's stream held no answer.
    """
    # The same for the whole reply, though the servers' tools may be loaded
    # again meanwhile: Claude refuses its thinking back with other tools.
    loaded = get_all_tools(channel=channel, user_id=user_id)
    tools = tools_for_model(loaded)
    tool_names = collect_tool_names(loaded)
    turn = turn_so_far(resumed)
    # None for a reply that begins, so its first step is the model's.
    calls = calls_to_run(resumed_tool_calls(resumed), resumed)
    rejected_tool_rounds = 0
    sent_file = False
    while True:
        ends: list[CallEnd] = []
        async with aclosing(
            process_tool_calls(
                calls=calls,
                turn=turn,
                tool_names=tool_names,
                ends=ends,
                pause=pause,
                user_id=user_id,
            )
        ) as tool_events:
            async for event in tool_events:
                yield event
                sent_file = has_sent_file(event, before=sent_file)
                if isinstance(event, Paused):
                    return
        after_calls = decide_after_tool_calls(ends, rejected_tool_rounds)
        match after_calls:
            case AbandonReply(message=message):
                raise RejectedToolCallsError(message)
            case ContinueReply(rejected_tool_rounds=rounds):
                rejected_tool_rounds = rounds
            case _:
                assert_never(after_calls)

        steps: list[RunTools | EndReply] = []
        async with aclosing(
            take_turn(
                messages=messages,
                turn=turn,
                user_id=user_id,
                tools=tools,
                sent_file=sent_file,
                asked=asked,
                steps=steps,
            )
        ) as turn_events:
            async for event in turn_events:
                yield event
        [step] = steps
        if isinstance(step, EndReply):
            if step.note is not None:
                logger.warning(
                    "The model ended without a reply (finish reason: %s)",
                    step.finish_reason,
                )
                yield TextDelta(text=step.note)
            return
        calls = calls_to_run(step.tool_calls, None)
