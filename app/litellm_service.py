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
from cobito import ReplyEvent, TextDelta, Thinking
from litellm.litellm_core_utils.streaming_handler import CustomStreamWrapper
from litellm.types.utils import (
    ChatCompletionMessageToolCall,
    Choices,
    Message,
    ModelResponse,
)

from app.elicitation_logic import Paused, Resumed
from app.env import (
    LLM_CALLBACK_MODULE_NAME,
    LLM_DROP_PARAMS,
    LLM_MAX_TOKENS,
    LLM_MODEL,
    LLM_TEMPERATURE,
    LLM_TIMEOUT_SECONDS,
)
from app.litellm_logic import (
    extract_delta_content,
    is_final_chunk,
    is_reasoning_chunk,
)
from app.message_logic import build_assistant_message
from app.tools_logic import (
    AbandonReply,
    ContinueReply,
    RejectedToolCallsError,
    collect_tool_names,
    decide_after_tool_calls,
)
from app.tools_service import (
    PauseReply,
    function_tool_calls,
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
    temperature: float = 0,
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
        temperature (float): The temperature for sampling.
        stream (bool): Whether to stream the response.
        tools (Optional[list]): The list of tools to use.

    Returns:
        Union[ModelResponse, CustomStreamWrapper]: The response from the API.
    """
    kwargs = {
        "model": LLM_MODEL,
        "messages": messages,
        "top_p": 1,
        "n": 1,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "presence_penalty": 0,
        "frequency_penalty": 0,
        "user": user,
        "stream": stream,
        # Bounds the wait for the next streamed chunk (or for the whole
        # response when not streaming). A reply that keeps streaming is never
        # cut off by this.
        "timeout": LLM_TIMEOUT_SECONDS,
        "aws_region_name": os.environ.get("AWS_REGION_NAME"),
    }

    if tools is not None:
        kwargs["tools"] = tools

    additional_kwargs: dict[str, list[str]] = {}
    if LLM_DROP_PARAMS is not None:
        additional_kwargs["additional_drop_params"] = [
            param.strip() for param in LLM_DROP_PARAMS.split(",")
        ]

    return await litellm.acompletion(**kwargs, **additional_kwargs)


async def start_litellm_stream(
    *,
    temperature: float,
    messages: list[dict],
    user: str | None,
    tools: list[dict],
) -> CustomStreamWrapper:
    """
    Starts a LiteLLM stream for generating completions.

    Args:
        temperature (float): The temperature for sampling.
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
    resumed: Resumed | None = None,
    turn_start: int | None = None,
) -> AsyncGenerator[ReplyEvent | Paused]:
    """
    Runs the reply with LiteLLM, turn by turn, and yields what it streams.

    Each turn streams the model's text. A turn that ends with tool calls runs
    them, yielding each as it starts and ends, and starts the next turn; a
    turn without them ends the reply. The turns' assistant and tool messages
    are appended to `messages`. A tool call that stops for the user's input
    pauses the reply, which ends on `Paused`. A caller that stops reading
    before the end closes it, and it closes the model's stream it was reading.

    Args:
        channel (str): The Slack channel ID.
        user_id (str | None): The user ID of the person who initiated the
            conversation; None for a request from outside Slack.
        messages (list[dict]): The conversation so far.
        pause (PauseReply): Keeps a paused reply.
        resumed (Resumed | None): The answer a paused reply goes on with:
            its tool calls run first, the paused one with the answer.
        turn_start (int | None): Where the reply's own messages start in
            `messages`; the end of them when None.

    Yields:
        ReplyEvent | Paused: The reply as it streams, and the pause.

    Raises:
        RejectedToolCallsError: When the model keeps calling tools it cannot use.
    """
    start = len(messages) if turn_start is None else turn_start
    rejected_tool_rounds = 0
    tool_calls = (
        []
        if resumed is None
        else [ChatCompletionMessageToolCall(**call) for call in resumed.tool_calls]
    )
    while True:
        tools = get_all_tools(channel=channel, user_id=user_id)
        if not tool_calls:
            stream = await start_litellm_stream(
                temperature=LLM_TEMPERATURE,
                messages=messages,
                user=user_id,
                tools=tools,
            )
            assistant_message = build_assistant_message()
            response_chunks: list = []
            thinking = False
            # The stream is left at its final chunk, and the reply may be read
            # no further, so it is closed here rather than whenever it is
            # collected.
            async with stream:
                async for chunk in stream:
                    response_chunks.append(chunk)
                    chunk_response = cast("ModelResponse", chunk)
                    if not thinking and is_reasoning_chunk(chunk_response):
                        # Only that the model thinks shows, never what.
                        thinking = True
                        yield Thinking(thinking_id=chunk.id)
                    delta_content = extract_delta_content(chunk_response)
                    if delta_content is None:
                        continue
                    if delta_content:
                        # A reasoning chunk carries empty text, which would
                        # close the thinking task as text would.
                        assistant_message["content"] += delta_content
                        yield TextDelta(text=delta_content)
                    if is_final_chunk(chunk_response):
                        break
            messages.append(assistant_message)

            response_message = extract_message_from_chunks(response_chunks)
            if response_message is None or response_message.tool_calls is None:
                return
            assistant_message["tool_calls"] = response_message.model_dump()[
                "tool_calls"
            ]
            tool_calls = function_tool_calls(response_message)

        rejections: list[str] = []
        async with aclosing(
            process_tool_calls(
                tool_calls=tool_calls,
                messages=messages,
                turn_start=start,
                tool_names=collect_tool_names(tools),
                rejections=rejections,
                pause=pause,
                resumed=resumed,
                user_id=user_id,
            )
        ) as events:
            async for event in events:
                yield event
                if isinstance(event, Paused):
                    return
        tool_calls = []
        resumed = None
        match decide_after_tool_calls(rejections, rejected_tool_rounds):
            case AbandonReply(message=message):
                raise RejectedToolCallsError(message)
            case ContinueReply(rejected_tool_rounds=rounds):
                rejected_tool_rounds = rounds


def extract_message_from_chunks(chunks: list) -> Message | None:
    """
    Extracts the message from the chunks of the model response.

    Args:
        chunks (list): The list of chunks from the model response.

    Returns:
        Optional[Message]: The extracted message, or None if not found.
    """
    response = litellm.stream_chunk_builder(chunks)
    if response is None:
        raise RuntimeError(
            "litellm.stream_chunk_builder returned None. "
            "Check the stream data or API behavior."
        )
    if isinstance(response.choices[0], Choices):
        return response.choices[0].message
    return None
