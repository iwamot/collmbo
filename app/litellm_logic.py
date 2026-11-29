"""
This module contains logic related to LiteLLM.
"""

from dataclasses import dataclass

from litellm.types.utils import ModelResponse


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
class TextDelta:
    """A piece of reply text the model streamed."""

    text: str


@dataclass(frozen=True)
class ToolUse:
    """A tool the model is calling, for a "using tool" indicator."""

    name: str | None
    tool_use_id: str | None


@dataclass(frozen=True)
class ToolResult:
    """A tool call that finished, or was rejected (`error`), for closing its indicator."""

    tool_use_id: str | None
    error: bool


# What the reply loop hands to whatever shows the reply: text as it streams,
# and each tool call as it starts and ends.
ReplyEvent = TextDelta | ToolUse | ToolResult
