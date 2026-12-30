"""
This module contains logic related to LiteLLM.
"""

from dataclasses import dataclass, field

from cobito import FileOutput, TextDelta, Thinking, ToolResult, ToolUse
from litellm.exceptions import MidStreamFallbackError, Timeout
from litellm.types.utils import (
    ChatCompletionMessageCustomToolCall,
    ChatCompletionMessageToolCall,
    Message,
    ModelResponse,
    TextCompletionResponse,
)

from app.elicitation_logic import Paused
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
    return bool(chunk.choices) and chunk.choices[0].get("finish_reason") is not None


@dataclass(frozen=True)
class TurnSoFar:
    """What the chunks read so far make of a turn."""

    text: str = ""
    # Whether the turn is known to be thinking.
    thinking: bool = False


@dataclass(frozen=True)
class ChunkReading:
    """What one chunk of a streamed turn gives."""

    # What the reader is shown, in order.
    events: tuple[Thinking | TextDelta, ...]
    # The turn with the chunk.
    so_far: TurnSoFar
    # Whether nothing after the chunk needs reading.
    last: bool


def read_chunk(chunk: ModelResponse, so_far: TurnSoFar) -> ChunkReading:
    """
    Read a chunk of a streamed turn.

    Only that the model thinks shows, never what, and once in a turn. Blank
    text waits for the words after it, so that a turn without any leaves no
    blank message.

    Args:
        chunk (ModelResponse): The chunk of model response.
        so_far (TurnSoFar): What the turn's earlier chunks made of it.

    Returns:
        ChunkReading: What to show, the turn with the chunk, and whether to
            read on.
    """
    events: list[Thinking | TextDelta] = []
    begins_thinking = not so_far.thinking and is_reasoning_chunk(chunk)
    if begins_thinking:
        events.append(Thinking(thinking_id=chunk.id))
    text = extract_delta_content(chunk)
    # A reasoning chunk carries empty text, which would close the thinking
    # task as text would.
    if text:
        if so_far.text.strip():
            events.append(TextDelta(text=text))
        elif text.strip():
            events.append(TextDelta(text=so_far.text + text))
    return ChunkReading(
        events=tuple(events),
        so_far=TurnSoFar(
            text=so_far.text + (text or ""),
            thinking=so_far.thinking or begins_thinking,
        ),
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


def read_turn(text: str, response_message: Message | None) -> Turn:
    """
    Read a finished turn as its message and the tool calls it asks for.

    Args:
        text (str): The text the turn streamed.
        response_message (Message | None): The message the turn's chunks make;
            None when they make none.

    Returns:
        Turn: The turn.
    """
    message = build_assistant_message(text)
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
    empty = not (turn.message.get("content") or turn.tool_calls or turn.skipped)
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
        message.get("role") == "assistant"
        and isinstance(text := message.get("content"), str)
        and text.strip()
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


def has_sent_file(
    event: ToolUse | ToolResult | FileOutput | Paused, *, before: bool
) -> bool:
    """
    Tell whether a reply has sent a file to the thread, which answers as text
    does.

    Args:
        event (ToolUse | ToolResult | FileOutput | Paused): What a tool call
            of the reply just yielded.
        before (bool): Whether the reply had sent one before.

    Returns:
        bool: True if it has.
    """
    return before or isinstance(event, FileOutput)


@dataclass(frozen=True)
class TurnRead:
    """A turn of the model, read to its end."""

    turn: Turn
    finish_reason: str | None
    # Whether the provider said why the turn ended.
    finished: bool


def read_whole_turn(
    text: str,
    chunks: list[ModelResponse],
    response: ModelResponse | TextCompletionResponse | None,
    *,
    received_any: bool,
    received: str | None,
) -> TurnRead:
    """
    Read a turn whose stream was read to its end.

    Args:
        text (str): The text the turn streamed.
        chunks (list[ModelResponse]): Every chunk of the turn.
        response (ModelResponse | TextCompletionResponse | None): What LiteLLM
            made of the chunks.
        received_any (bool): The stream's `received_any_finish_reason`.
        received (str | None): The stream's `received_finish_reason`.

    Returns:
        TurnRead: The turn, and how it ended.
    """
    return TurnRead(
        turn=read_turn(text, message_of(response)),
        finish_reason=read_finish_reason(chunks),
        finished=is_finished(received_any=received_any, received=received),
    )


def decide_after_turn(
    read: TurnRead,
    *,
    earlier: list[dict],
    sent_file: bool,
    asked: bool,
) -> RunTools | EndReply | NoAnswer:
    """
    Decide what a reply does after a turn of the model.

    Args:
        read (TurnRead): The turn.
        earlier (list[dict]): The reply's messages before the turn.
        sent_file (bool): Whether the reply sent a file to the thread.
        asked (bool): Whether someone asked the bot itself.

    Returns:
        RunTools | EndReply | NoAnswer: What the reply does next.
    """
    if is_unanswered(read.turn, finished=read.finished):
        return NoAnswer()
    if read.turn.tool_calls:
        return RunTools(read.turn.tool_calls)
    noted = needs_empty_reply_note(
        [*earlier, read.turn.message],
        sent_file=sent_file,
        finish_reason=read.finish_reason,
        asked=asked,
    )
    return EndReply(
        note=EMPTY_REPLY_TEXT if noted else None, finish_reason=read.finish_reason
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


def message_of(
    response: ModelResponse | TextCompletionResponse | None,
) -> Message | None:
    """
    Find the message in a reply put together from its chunks.

    Args:
        response (ModelResponse | TextCompletionResponse | None): What LiteLLM
            made of the chunks; None when it made nothing of them.

    Returns:
        Message | None: The message, if there is one.
    """
    if not isinstance(response, ModelResponse) or not response.choices:
        return None
    return response.choices[0].message
