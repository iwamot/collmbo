"""
This module provides functions to interact with the LiteLLM API.
"""

import logging
import os
from collections.abc import AsyncGenerator
from contextlib import aclosing
from importlib import import_module
from typing import cast

import litellm
from cobito import FileOutput, ReplyEvent, TextDelta
from litellm.litellm_core_utils.streaming_handler import CustomStreamWrapper
from litellm.types.utils import (
    ModelResponse,
)

from app.elicitation_logic import Paused, Resumed, resumed_tool_calls
from app.env import (
    LLM_CALLBACK_MODULE_NAME,
    LLM_DROP_PARAMS,
    LLM_MAX_TOKENS,
    LLM_MODEL,
    LLM_REASONING_EFFORT,
    LLM_TEMPERATURE,
    LLM_TIMEOUT_SECONDS,
)
from app.litellm_logic import (
    EMPTY_REPLY_TEXT,
    UnansweredError,
    is_unanswered,
    needs_empty_reply_note,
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

litellm.drop_params = True

logger = logging.getLogger(__name__)

if LLM_CALLBACK_MODULE_NAME is not None:
    callback_module = import_module(LLM_CALLBACK_MODULE_NAME)
    litellm.callbacks = [callback_module.CallbackHandler()]


async def call_litellm_completion(
    *,
    messages: list[dict],
    user: str | None,
    max_tokens: int = 1024,
    temperature: float | None = None,
    stream: bool = False,
    tools: list | None = None,
) -> ModelResponse | CustomStreamWrapper:
    """
    Calls the LiteLLM completion API.

    Args:
        messages (list[dict]): The list of messages to send to the API.
        user (str | None): The user ID of the person making the request;
            None for a request from outside Slack.
        max_tokens (int): The maximum number of tokens to generate.
        temperature (float | None): The temperature for sampling; None
            leaves it to the model.
        stream (bool): Whether to stream the response.
        tools (Optional[list]): The list of tools to use.

    Returns:
        Union[ModelResponse, CustomStreamWrapper]: The response from the API.
    """
    kwargs = {
        "model": LLM_MODEL,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "reasoning_effort": LLM_REASONING_EFFORT,
        "user": user,
        "stream": stream,
        # Bounds the wait for the next streamed chunk (or for the whole
        # response when not streaming). A reply that keeps streaming is never
        # cut off by this.
        "timeout": LLM_TIMEOUT_SECONDS,
        "aws_region_name": os.environ.get("AWS_REGION_NAME"),
        "additional_drop_params": list(LLM_DROP_PARAMS),
    }

    if tools is not None:
        kwargs["tools"] = tools

    return await litellm.acompletion(**kwargs)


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
    response = await call_litellm_completion(
        messages=messages,
        max_tokens=LLM_MAX_TOKENS,
        temperature=temperature,
        user=user,
        stream=True,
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
    turn_start: int | None = None,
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
        turn_start (int | None): Where the reply's own messages start in
            `messages`; the end of them when None.

    Yields:
        ReplyEvent | Paused: The reply as it streams, and the pause.

    Raises:
        RejectedToolCallsError: When the model keeps calling tools it cannot use.
        UnansweredError: When the model's stream held no answer.
    """
    start = len(messages) if turn_start is None else turn_start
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
            stream = await start_litellm_stream(
                temperature=LLM_TEMPERATURE,
                messages=messages,
                user=user_id,
                tools=tools,
            )
            chunks: list[ModelResponse] = []
            text = ""
            thinking = False
            # The stream is left at its final chunk, and the reply may be read
            # no further, so it is closed here rather than whenever it is
            # collected.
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
            turn = read_turn(text, chunks)
            # LiteLLM keeps the reason a provider gave in either of the two.
            finished = (
                stream.received_any_finish_reason
                or stream.received_finish_reason is not None
            )
            if is_unanswered(turn, finished=finished):
                raise UnansweredError("The model's stream ended with no answer in it")
            messages.append(turn.message)
            for skipped_call in turn.skipped:
                logger.warning("Skipped non-function tool call: %s", skipped_call)
            if not turn.tool_calls:
                finish_reason = read_finish_reason(chunks)
                if needs_empty_reply_note(
                    messages[start:],
                    sent_file=sent_file,
                    finish_reason=finish_reason,
                    asked=asked,
                ):
                    logger.warning(
                        "The model ended without a reply (finish reason: %s)",
                        finish_reason,
                    )
                    yield TextDelta(text=EMPTY_REPLY_TEXT)
                return
            tool_calls = turn.tool_calls

        rejections: list[str] = []
        async with aclosing(
            process_tool_calls(
                tool_calls=tool_calls,
                messages=messages,
                turn_start=start,
                tool_names=tool_names,
                rejections=rejections,
                pause=pause,
                resumed=resumed,
                user_id=user_id,
            )
        ) as events:
            async for event in events:
                yield event
                sent_file = sent_file or isinstance(event, FileOutput)
                if isinstance(event, Paused):
                    return
        tool_calls = []
        resumed = None
        match decide_after_tool_calls(rejections, rejected_tool_rounds):
            case AbandonReply(message=message):
                raise RejectedToolCallsError(message)
            case ContinueReply(rejected_tool_rounds=rounds):
                rejected_tool_rounds = rounds
