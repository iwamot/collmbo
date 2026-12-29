"""
This module contains logic related to LiteLLM.
"""

from dataclasses import dataclass, field

import litellm
from cobito import TextDelta, Thinking
from litellm.exceptions import MidStreamFallbackError, Timeout
from litellm.types.utils import (
    ChatCompletionMessageCustomToolCall,
    ChatCompletionMessageToolCall,
    Choices,
    Message,
    ModelResponse,
)

from app.message_logic import build_assistant_message
from app.tools_logic import arguments_to_send_back, split_tool_calls


def extract_delta_content(chunk: ModelResponse) -> str | None:
    """
    Extract the delta content from a chunk of model response.

    Args:
        chunk (ModelResponse): The chunk of model response.

    Returns:
        Optional[str]: The delta content, or None if not found.
    """
    if not chunk.choices:
        return None
    delta = chunk.choices[0].get("delta")
    return None if delta is None else delta.get("content")


def is_reasoning_chunk(chunk: ModelResponse) -> bool:
    """
    Tell whether a chunk of model response carries the model's reasoning.

    A reasoning whose text the provider hides still arrives, with empty
    text, so only its absence says the model is not thinking.

    Args:
        chunk (ModelResponse): The chunk of model response.

    Returns:
        bool: True if the chunk is part of the model's reasoning.
    """
    if not chunk.choices:
        return False
    delta = chunk.choices[0].get("delta")
    return delta is not None and delta.get("reasoning_content") is not None


def is_final_chunk(chunk: ModelResponse) -> bool:
    """
    Check if the chunk is the final chunk of the model response.

    Args:
        chunk (ModelResponse): The chunk of model response.

    Returns:
        bool: True if the chunk is the final chunk, False otherwise.
    """
    return chunk.choices[0].get("finish_reason") is not None


@dataclass(frozen=True)
class ChunkReading:
    """What one chunk of a streamed turn gives."""

    # What the reader is shown, in order.
    events: tuple[Thinking | TextDelta, ...]
    # The text to add to the turn's.
    text: str
    # Whether the turn is known to be thinking, from this chunk or before.
    thinking: bool
    # Whether nothing after the chunk needs reading.
    last: bool


def read_chunk(chunk: ModelResponse, *, thinking: bool) -> ChunkReading:
    """
    Read a chunk of a streamed turn.

    Only that the model thinks shows, never what, and once in a turn.

    Args:
        chunk (ModelResponse): The chunk of model response.
        thinking (bool): Whether an earlier chunk of the turn was thinking.

    Returns:
        ChunkReading: What to show, the text to keep, and whether to read on.
    """
    events: list[Thinking | TextDelta] = []
    if not thinking and is_reasoning_chunk(chunk):
        thinking = True
        events.append(Thinking(thinking_id=chunk.id))
    text = extract_delta_content(chunk)
    # A reasoning chunk carries empty text, which would close the thinking
    # task as text would.
    if text:
        events.append(TextDelta(text=text))
    return ChunkReading(
        events=tuple(events),
        text=text or "",
        thinking=thinking,
        last=text is not None and is_final_chunk(chunk),
    )


@dataclass(frozen=True)
class Turn:
    """A turn the model finished."""

    # The assistant message, as the conversation keeps it.
    message: dict
    # The calls to run before the next turn; the reply ends here without any.
    tool_calls: list[ChatCompletionMessageToolCall] = field(default_factory=list)
    # The calls that are not to functions, which nothing can run.
    skipped: list[ChatCompletionMessageCustomToolCall] = field(default_factory=list)


def read_turn(text: str, chunks: list) -> Turn:
    """
    Read a finished turn as its message and the tool calls it asks for.

    Args:
        text (str): The text the turn streamed.
        chunks (list): Every chunk of the turn.

    Returns:
        Turn: The turn.
    """
    message = build_assistant_message(text)
    response_message = extract_message_from_chunks(chunks)
    # LiteLLM gives an empty list when the chunks carried one, and None when
    # they carried nothing; the turn calls no tool either way.
    if response_message is None or not response_message.tool_calls:
        return Turn(message=message)
    message["tool_calls"] = response_message.model_dump()["tool_calls"]
    for call in message["tool_calls"]:
        if "function" in call:
            function = call["function"]
            function["arguments"] = arguments_to_send_back(function["arguments"])
    # Claude goes on from its thinking only when it is sent back as it came.
    thinking_blocks = getattr(response_message, "thinking_blocks", None)
    if thinking_blocks:
        message["thinking_blocks"] = thinking_blocks
    tool_calls, skipped = split_tool_calls(response_message)
    return Turn(message=message, tool_calls=tool_calls, skipped=skipped)


class UnansweredError(RuntimeError):
    """Raised when the model's stream ended with no answer in it."""


def is_unanswered(turn: Turn, *, finished: bool) -> bool:
    """
    Tell whether a turn holds nothing because the model never answered.

    What answers in the provider's place, such as a proxy's page sent with a
    success status, holds no event, and LiteLLM ends its stream as it ends a
    turn with no text. A model that chose to say nothing says that it finished.

    Args:
        turn (Turn): The turn, as read from the stream.
        finished (bool): Whether the provider said why the turn ended.

    Returns:
        bool: True if the model gave no answer.
    """
    empty = not (turn.message["content"] or turn.tool_calls or turn.skipped)
    return empty and not finished


def without_thinking(messages: list[dict]) -> list[dict]:
    """
    Leave the model's thinking out of a turn kept for later.

    Claude refuses thinking sent back after other tools or messages than it
    had when it thought, and those can change by the time a reply goes on.

    Args:
        messages (list[dict]): The turn's messages.

    Returns:
        list[dict]: The messages, without the thinking.
    """
    return [
        {key: value for key, value in message.items() if key != "thinking_blocks"}
        for message in messages
    ]


def is_model_timeout(error: BaseException) -> bool:
    """
    Tell whether an error says the model did not answer in time.

    A stream that times out after it started arrives wrapped, with the
    timeout as the error it wraps.

    Args:
        error (BaseException): The error a reply failed with.

    Returns:
        bool: True if the model did not answer in time.
    """
    if isinstance(error, MidStreamFallbackError):
        return isinstance(error.original_exception, Timeout)
    return isinstance(error, Timeout)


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
