import pytest
from litellm.types.utils import Choices, Delta, Message, ModelResponse, StreamingChoices

from app.litellm_logic import (
    extract_delta_content,
    is_final_chunk,
    is_reasoning_chunk,
)


@pytest.mark.parametrize(
    "chunk, expected",
    [
        (
            ModelResponse(
                choices=[StreamingChoices(delta=Delta(content="Hello"))],
                stream=True,
            ),
            "Hello",
        ),
        (
            ModelResponse(
                choices=[StreamingChoices(delta=Delta(tool_calls=[]))],
                stream=True,
            ),
            None,
        ),
        (
            ModelResponse(
                choices=[StreamingChoices(delta=None)],
                stream=True,
            ),
            None,
        ),
        (
            ModelResponse(
                choices=[],
                stream=True,
            ),
            None,
        ),
    ],
)
def test_extract_delta_content(chunk, expected):
    result = extract_delta_content(chunk)

    assert result == expected


@pytest.mark.parametrize(
    "chunk, expected",
    [
        (
            ModelResponse(
                choices=[
                    Choices(
                        finish_reason="stop",
                        index=0,
                        message=Message(content="Hello"),
                    )
                ],
            ),
            True,
        ),
        (
            ModelResponse(
                choices=[
                    Choices(
                        finish_reason="length",
                        index=0,
                        message=Message(role="assistant"),
                    )
                ],
            ),
            True,
        ),
    ],
)
def test_is_final_chunk(chunk, expected):
    result = is_final_chunk(chunk)

    assert result == expected


@pytest.mark.parametrize(
    "choices, expected",
    [
        ([StreamingChoices(delta=Delta(reasoning_content="Let me"))], True),
        # Reasoning whose text the provider hides arrives empty.
        ([StreamingChoices(delta=Delta(reasoning_content=""))], True),
        ([StreamingChoices(delta=Delta(content=""))], False),
        ([StreamingChoices(delta=Delta(content="17"))], False),
        ([StreamingChoices(delta=Delta(tool_calls=[]))], False),
        ([StreamingChoices(delta=None)], False),
        ([], False),
    ],
)
def test_a_chunk_is_reasoning_when_it_carries_reasoning_even_empty(choices, expected):
    chunk = ModelResponse(choices=choices, stream=True)

    assert is_reasoning_chunk(chunk) is expected
