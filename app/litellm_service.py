"""
This module provides functions to interact with the LiteLLM API.
"""

import logging
import os
from collections.abc import Coroutine, Iterator
from importlib import import_module
from typing import cast

import litellm
from litellm.litellm_core_utils.streaming_handler import CustomStreamWrapper
from litellm.types.utils import Choices, Message, ModelResponse

from app.env import (
    LITELLM_CALLBACK_MODULE_NAME,
    LITELLM_DROP_PARAMS,
    LLM_MAX_TOKENS,
    LLM_MODEL,
    LLM_TEMPERATURE,
    LLM_TIMEOUT_SECONDS,
)
from app.litellm_logic import (
    ReplyEvent,
    TextDelta,
    ToolRoundStart,
    extract_delta_content,
    is_final_chunk,
)
from app.message_logic import build_assistant_message
from app.tools_logic import (
    AbandonReply,
    ContinueReply,
    RejectedToolCallsError,
    collect_tool_names,
    decide_after_tool_calls,
)
from app.tools_service import get_all_tools, process_tool_calls

litellm.drop_params = True

logger = logging.getLogger(__name__)

if LITELLM_CALLBACK_MODULE_NAME is not None:
    callback_module = import_module(LITELLM_CALLBACK_MODULE_NAME)
    litellm.callbacks = [callback_module.CallbackHandler()]


def call_litellm_completion(
    *,
    messages: list[dict],
    user: str,
    max_tokens: int = 1024,
    temperature: float = 0,
    stream: bool = False,
    tools: list | None = None,
) -> ModelResponse | CustomStreamWrapper:
    """
    Calls the LiteLLM completion API.

    Args:
        messages (list[dict]): The list of messages to send to the API.
        user (str): The user ID of the person making the request.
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
    if LITELLM_DROP_PARAMS is not None:
        additional_kwargs["additional_drop_params"] = [
            param.strip() for param in LITELLM_DROP_PARAMS.split(",")
        ]

    response = litellm.completion(**kwargs, **additional_kwargs)
    # litellm types completion() as also returning a coroutine, which it does
    # only when called with acompletion=True. This call never passes it.
    if isinstance(response, Coroutine):
        raise TypeError("litellm.completion() returned a coroutine")
    return response


def start_litellm_stream(
    *,
    temperature: float,
    messages: list[dict],
    user: str,
    tools: list[dict],
) -> CustomStreamWrapper:
    """
    Starts a LiteLLM stream for generating completions.

    Args:
        temperature (float): The temperature for sampling.
        messages (list[dict]): The list of messages to send to the API.
        user (str): The user ID of the person making the request.
        tools (list[dict]): The tools to offer to the model.

    Returns:
        CustomStreamWrapper: The stream wrapper for the response.
    """
    response = call_litellm_completion(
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


def stream_reply_events(
    *,
    channel: str,
    user_id: str,
    messages: list[dict],
) -> Iterator[ReplyEvent]:
    """
    Runs the reply with LiteLLM, turn by turn, and yields what it streams.

    Each turn streams the model's text. A turn that ends with tool calls yields
    `ToolRoundStart`, runs the calls, and starts the next turn; a turn without
    them ends the reply. The turns' assistant and tool messages are appended
    to `messages`.

    Args:
        channel (str): The Slack channel ID.
        user_id (str): The user ID of the person who initiated the conversation.
        messages (list[dict]): The conversation so far.

    Yields:
        ReplyEvent: The reply as it streams.

    Raises:
        RejectedToolCallsError: When the model keeps calling tools it cannot use.
    """
    rejected_tool_rounds = 0
    while True:
        tools = get_all_tools(channel=channel, user_id=user_id)
        stream = start_litellm_stream(
            temperature=LLM_TEMPERATURE,
            messages=messages,
            user=user_id,
            tools=tools,
        )
        assistant_message = build_assistant_message()
        response_chunks: list = []
        for chunk in stream:
            response_chunks.append(chunk)
            delta_content = extract_delta_content(cast("ModelResponse", chunk))
            if delta_content is None:
                continue
            assistant_message["content"] += delta_content
            yield TextDelta(text=delta_content)
            if is_final_chunk(cast("ModelResponse", chunk)):
                break
        messages.append(assistant_message)

        response_message = extract_message_from_chunks(response_chunks)
        if response_message is None or response_message.tool_calls is None:
            return

        yield ToolRoundStart()
        rejections = process_tool_calls(
            response_message=response_message,
            assistant_message=assistant_message,
            messages=messages,
            tool_names=collect_tool_names(tools),
            user_id=user_id,
        )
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
