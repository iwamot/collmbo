from itertools import product

import litellm
from litellm.exceptions import MidStreamFallbackError
from litellm.types.utils import Delta, ModelResponse, StreamingChoices

from app.litellm_logic import (
    extract_delta_content,
    is_final_chunk,
    is_model_timeout,
    is_reasoning_chunk,
)
from app.litellm_service import extract_message_from_chunks

CONTENTS = [None, "", "Hello", "17", "日本\n"]
# Reasoning whose text the provider hides arrives empty.
REASONINGS = [None, "", "Let me"]
FINISHES = [None, "stop", "length", "tool_calls"]


def _chunk(delta: Delta | None, finish_reason: str | None = None) -> ModelResponse:
    chunk = ModelResponse(choices=[StreamingChoices(delta=delta)], stream=True)
    # LiteLLM fills in "stop" for a reason that is not given.
    chunk.choices[0]["finish_reason"] = finish_reason
    return chunk


def _delta(content: str | None, reasoning: str | None, tools: bool) -> Delta:
    return Delta(
        content=content,
        reasoning_content=reasoning,
        tool_calls=[] if tools else None,
    )


# What a chunk that says nothing at all may look like.
EMPTY = [_chunk(None), ModelResponse(choices=[], stream=True)]


def test_a_chunks_text_is_the_text_it_carries():
    for content, reasoning, tools, finish in product(
        CONTENTS, REASONINGS, [False, True], FINISHES
    ):
        chunk = _chunk(_delta(content, reasoning, tools), finish)
        assert extract_delta_content(chunk) == content, chunk
    for chunk in EMPTY:
        assert extract_delta_content(chunk) is None


def test_a_chunk_is_reasoning_when_it_carries_reasoning_even_empty():
    for content, reasoning, tools in product(CONTENTS, REASONINGS, [False, True]):
        chunk = _chunk(_delta(content, reasoning, tools))
        assert is_reasoning_chunk(chunk) is (reasoning is not None), chunk
    for chunk in EMPTY:
        assert is_reasoning_chunk(chunk) is False


def test_a_chunk_is_the_last_when_it_says_why_the_reply_ended():
    for content, reasoning, finish in product(CONTENTS, REASONINGS, FINISHES):
        chunk = _chunk(_delta(content, reasoning, False), finish)
        assert is_final_chunk(chunk) is (finish is not None), chunk


def test_only_the_model_not_answering_in_time_is_a_model_timeout():
    model = "openai/gpt-x"
    errors: list[tuple[Exception | None, bool]] = [
        (litellm.Timeout("timed out", model=model, llm_provider="openai"), True),
        (
            litellm.APIConnectionError("cut", llm_provider="openai", model=model),
            False,
        ),
        # Slack's calls time out with the built-in error.
        (TimeoutError(), False),
        (None, False),
    ]
    for error, expected in errors:
        if error is not None:
            assert is_model_timeout(error) is expected, error
        # A stream that fails after it started.
        wrapped = MidStreamFallbackError(
            "failed", model=model, llm_provider="openai", original_exception=error
        )
        assert is_model_timeout(wrapped) is expected, error


def test_the_message_of_a_stream_is_all_its_text_in_order():
    pieces = ["", "a", " b", "日本\n"]
    for size in range(1, 5):
        for texts in product(pieces, repeat=size):
            chunks = [
                *(_chunk(Delta(role="assistant", content=text)) for text in texts),
                _chunk(Delta(), "stop"),
            ]
            message = extract_message_from_chunks(chunks)
            assert message is not None
            assert message.role == "assistant"
            assert (message.content or "") == "".join(texts), texts
