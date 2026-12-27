"""
This module contains logic related to LiteLLM.
"""

import litellm
from litellm.exceptions import MidStreamFallbackError, Timeout
from litellm.types.utils import Choices, Message, ModelResponse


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
