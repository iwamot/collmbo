"""
This module contains logic related to LiteLLM.
"""

from dataclasses import dataclass, field
from typing import cast

import litellm
from cobito import FileOutput, TextDelta, Thinking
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

# For a reply the model ended without writing anything. It stands beside the
# notes of cobito (REPLY_FAILURE_TEXT and the like) and reads as they do.
EMPTY_REPLY_TEXT = ":warning: The model ended without a reply. Please ask again."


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


def read_chunk(chunk: ModelResponse, *, thinking: bool, said: str) -> ChunkReading:
    """
    Read a chunk of a streamed turn.

    Only that the model thinks shows, never what, and once in a turn. Blank
    text waits for the words after it, so that a turn without any leaves no
    blank message.

    Args:
        chunk (ModelResponse): The chunk of model response.
        thinking (bool): Whether an earlier chunk of the turn was thinking.
        said (str): The text of the turn's earlier chunks.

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
        if said.strip():
            events.append(TextDelta(text=text))
        elif text.strip():
            events.append(TextDelta(text=said + text))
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
    if not response_message.tool_calls:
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


def read_finish_reason(chunks: list[ModelResponse]) -> str | None:
    """
    Read why a turn ended.

    Args:
        chunks (list[ModelResponse]): Every chunk of the turn.

    Returns:
        str | None: The reason, as LiteLLM names it for every provider; None
            when no chunk gave one.
    """
    reasons = [
        chunk.choices[0].get("finish_reason") for chunk in chunks if chunk.choices
    ]
    return next((reason for reason in reversed(reasons) if reason is not None), None)


def needs_empty_reply_note(
    turn: list[dict], *, sent_file: bool, finish_reason: str | None, asked: bool
) -> bool:
    """
    Tell whether a reply that ended is to say that the model wrote nothing.

    A model that ends of its own accord ("stop") may have chosen to say
    nothing, as the system prompt can ask of it where people talk to each
    other. So such an end is noted only for someone who asked the bot. Any
    other end, such as the token limit or a content filter, is no choice of
    the model's.

    Args:
        turn (list[dict]): The reply's messages, from its first.
        sent_file (bool): Whether the reply sent a file to the thread.
        finish_reason (str | None): Why the last turn ended.
        asked (bool): Whether someone asked the bot itself.

    Returns:
        bool: True if the thread needs the note.
    """
    wrote = any(
        message["role"] == "assistant" and message["content"].strip()
        for message in turn
    )
    return not wrote and not sent_file and (asked or finish_reason != "stop")


@dataclass(frozen=True)
class RunTools:
    """The reply goes on with the tools the model called."""

    tool_calls: list[ChatCompletionMessageToolCall]


@dataclass(frozen=True)
class EndReply:
    """The reply ends with the turn."""

    # The note the thread is given, when the model wrote nothing.
    note: str | None
    finish_reason: str | None


@dataclass(frozen=True)
class NoAnswer:
    """The model never answered."""


def is_finished(*, received_any: bool, received: str | None) -> bool:
    """
    Tell whether the provider said why a turn ended.

    Args:
        received_any (bool): The stream's `received_any_finish_reason`.
        received (str | None): The stream's `received_finish_reason`. LiteLLM
            keeps the reason in either of the two.

    Returns:
        bool: True if it did.
    """
    return received_any or received is not None


def is_file_sent(event: object) -> bool:
    """
    Tell whether what a tool call yields shows in the thread as a file.

    Args:
        event (object): What it yields.

    Returns:
        bool: True for a file, which answers as text does.
    """
    return isinstance(event, FileOutput)


def decide_after_turn(
    turn: Turn,
    *,
    earlier: list[dict],
    finish_reason: str | None,
    finished: bool,
    sent_file: bool,
    asked: bool,
) -> RunTools | EndReply | NoAnswer:
    """
    Decide what a reply does after a turn of the model.

    Args:
        turn (Turn): The turn.
        earlier (list[dict]): The reply's messages before the turn.
        finish_reason (str | None): Why the turn ended, as its chunks say.
        finished (bool): Whether the provider said why the turn ended.
        sent_file (bool): Whether the reply sent a file to the thread.
        asked (bool): Whether someone asked the bot itself.

    Returns:
        RunTools | EndReply | NoAnswer: What the reply does next.
    """
    if is_unanswered(turn, finished=finished):
        return NoAnswer()
    if turn.tool_calls:
        return RunTools(turn.tool_calls)
    noted = needs_empty_reply_note(
        [*earlier, turn.message],
        sent_file=sent_file,
        finish_reason=finish_reason,
        asked=asked,
    )
    return EndReply(
        note=EMPTY_REPLY_TEXT if noted else None, finish_reason=finish_reason
    )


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


def is_resendable(error: BaseException) -> bool:
    """
    Tell whether a conversation the model failed on may be sent again.

    Args:
        error (BaseException): The error a reply failed with.

    Returns:
        bool: False when the model did not answer in time, which sending less
            does not help.
    """
    return not is_model_timeout(error)


def extract_message_from_chunks(chunks: list) -> Message:
    """
    Extracts the message from the chunks of the model response.

    Args:
        chunks (list): The list of chunks from the model response.

    Returns:
        Message: The extracted message.

    Raises:
        RuntimeError: When there are no chunks.
    """
    response = litellm.stream_chunk_builder(chunks)
    if response is None:
        raise RuntimeError(
            "litellm.stream_chunk_builder returned None. "
            "Check the stream data or API behavior."
        )
    # Put together from its chunks, a reply holds whole choices.
    return cast("Choices", response.choices[0]).message
