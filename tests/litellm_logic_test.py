import json
from itertools import product

import litellm
from cobito import TextDelta, Thinking
from litellm.exceptions import MidStreamFallbackError
from litellm.types.llms.openai import (
    ChatCompletionRedactedThinkingBlock,
    ChatCompletionThinkingBlock,
)
from litellm.types.utils import (
    ChatCompletionDeltaToolCall,
    Delta,
    Function,
    ModelResponse,
    StreamingChoices,
)

from app.litellm_logic import (
    extract_delta_content,
    extract_message_from_chunks,
    is_final_chunk,
    is_model_timeout,
    is_reasoning_chunk,
    is_unanswered,
    needs_empty_reply_note,
    read_chunk,
    read_finish_reason,
    read_turn,
    without_thinking,
)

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


def test_a_turn_shows_its_text_in_order_and_that_it_thinks_once():
    said = list(product(["", "\n\n", "Hello", "日本\n"], REASONINGS))
    chunks = [_chunk(_delta(content, why, False)) for content, why in said]
    for size in range(1, 4):
        for picked in product(range(len(said)), repeat=size):
            thinking, text = False, ""
            events: list[Thinking | TextDelta] = []
            for i in picked:
                reading = read_chunk(chunks[i], thinking=thinking, said=text)
                thinking = reading.thinking
                text += reading.text
                events += reading.events
            whole = "".join(said[i][0] for i in picked)
            assert text == whole
            shown = [event for event in events if isinstance(event, TextDelta)]
            # Empty text would close the thinking task.
            assert all(event.text for event in shown)
            # Blank text alone would leave a blank message.
            words = whole if whole.strip() else ""
            assert "".join(event.text for event in shown) == words
            thoughts = [i for i in picked if said[i][1] is not None]
            started = [event for event in events if isinstance(event, Thinking)]
            assert [event.thinking_id for event in started] == [
                chunks[i].id for i in thoughts[:1]
            ]
            if thoughts:
                # It shows before the text of the chunk it came with.
                before = "".join(
                    said[i][0] for i in picked[: picked.index(thoughts[0])]
                )
                ahead = events[: events.index(started[0])]
                assert "".join(e.text for e in ahead if isinstance(e, TextDelta)) == (
                    before if before.strip() else ""
                )


def test_a_turn_is_read_until_a_chunk_with_text_ends_it():
    for content, reasoning, finish, thinking in product(
        CONTENTS, REASONINGS, FINISHES, [False, True]
    ):
        chunk = _chunk(_delta(content, reasoning, False), finish)
        # The usage can follow an end that carries no text.
        ends = finish is not None and content is not None
        assert read_chunk(chunk, thinking=thinking, said="").last is ends, chunk
    for chunk, thinking in product(EMPTY, [False, True]):
        reading = read_chunk(chunk, thinking=thinking, said="")
        assert reading.events == ()
        assert (reading.text, reading.thinking, reading.last) == ("", thinking, False)


def _call_chunk(index: int, name: str, arguments: str = "{}") -> ModelResponse:
    call = ChatCompletionDeltaToolCall(
        id=f"c{index}",
        function=Function(name=name, arguments=arguments),
        type="function",
        index=index,
    )
    return _chunk(Delta(role="assistant", content=None, tool_calls=[call]))


def test_a_turn_ends_the_reply_unless_it_calls_tools():
    # A provider may leave tool_calls out of a delta without calls, or send it
    # empty.
    for text, count, first, last in product(
        ["", "Hello"], range(4), [None, []], [None, []]
    ):
        names = [f"tool{i}" for i in range(count)]
        chunks = [
            _chunk(Delta(role="assistant", content=text, tool_calls=first)),
            *(_call_chunk(i, name) for i, name in enumerate(names)),
            _chunk(Delta(tool_calls=last), "tool_calls" if names else "stop"),
        ]
        turn = read_turn(text, chunks)
        assert turn.message["role"] == "assistant"
        assert turn.message["content"] == text
        assert turn.skipped == []
        if not names:
            assert turn.tool_calls == []
            assert "tool_calls" not in turn.message
            continue
        assert [call.function.name for call in turn.tool_calls] == names
        # The conversation keeps the calls their answers will name.
        assert [
            (c["id"], c["function"]["name"]) for c in turn.message["tool_calls"]
        ] == [(call.id, call.function.name) for call in turn.tool_calls]


def test_a_call_is_run_as_the_model_wrote_it_and_kept_as_a_json_object():
    # The second is cut short, as by the token limit.
    written = ['{"city": "東京"}', '{"city": "東', "[1]"]
    for size in range(1, 4):
        for picked in product(written, repeat=size):
            chunks = [
                *(_call_chunk(i, "tool", raw) for i, raw in enumerate(picked)),
                _chunk(Delta(), "tool_calls"),
            ]
            turn = read_turn("", chunks)
            assert [call.function.arguments for call in turn.tool_calls] == [*picked]
            for raw, kept in zip(picked, turn.message["tool_calls"], strict=True):
                assert isinstance(json.loads(kept["function"]["arguments"]), dict), raw


def test_a_turn_that_calls_tools_keeps_its_thinking_and_one_kept_for_later_does_not():
    blocks: list[ChatCompletionThinkingBlock | ChatCompletionRedactedThinkingBlock] = [
        ChatCompletionThinkingBlock(
            type="thinking", thinking=thought, signature=signature
        )
        for thought, signature in [("", "c2ln"), ("Let me see.", "c2lnMg==")]
    ]
    for size, text, calls in product(range(3), ["", "Hello"], [False, True]):
        chunks = [
            *(
                _chunk(Delta(role="assistant", content="", thinking_blocks=[block]))
                for block in blocks[:size]
            ),
            _chunk(Delta(role="assistant", content=text)),
            *([_call_chunk(0, "tool")] if calls else []),
            _chunk(Delta(), "tool_calls" if calls else "stop"),
        ]
        message = read_turn(text, chunks).message
        kept = [
            (block["thinking"], block["signature"])
            for block in message.get("thinking_blocks", [])
        ]
        assert kept == [
            (block.get("thinking"), block.get("signature"))
            for block in blocks[:size]
            if calls
        ]
        before = dict(message)
        [later] = without_thinking([message])
        assert later == {k: v for k, v in before.items() if k != "thinking_blocks"}
        assert message == before


def test_only_a_turn_with_nothing_in_it_and_no_end_was_never_answered():
    for text, calls, finished in product(["", "Hello"], [False, True], [False, True]):
        chunks = [
            _chunk(Delta(role="assistant", content=text)),
            *([_call_chunk(0, "tool")] if calls else []),
            _chunk(Delta(), "tool_calls" if calls else "stop"),
        ]
        never = not text and not calls and not finished
        assert is_unanswered(read_turn(text, chunks), finished=finished) is never


def test_a_turns_finish_reason_is_the_one_a_chunk_gives():
    # Text before the end, and the usage and nothing after it.
    before = [_chunk(Delta(content="Hello")), *EMPTY]
    for reason, ahead, after in product(FINISHES, range(4), range(3)):
        chunks = [*before[:ahead], _chunk(Delta(), reason), *EMPTY[:after]]
        assert read_finish_reason(chunks) == reason
    assert read_finish_reason([]) is None


def test_a_reply_with_nothing_in_it_is_noted_unless_it_may_be_meant():
    def says(content: str) -> dict:
        return {"role": "assistant", "content": content}

    # A tool's answer is not shown in the thread.
    used_tool = {"role": "tool", "tool_call_id": "c0", "content": "It is noon."}
    silent = [
        [says("")],
        [says("\n\n")],
        [says(""), used_tool, says("")],
        [says(" \n"), used_tool, says("\t")],
    ]
    spoken = [
        [says("Hello")],
        [says("Let me look."), used_tool, says("")],
        [says(""), used_tool, says("日本\n")],
    ]
    cut = ["length", "content_filter", "tool_calls", None]
    for sent_file, reason, asked in product(
        [False, True], ["stop", *cut], [False, True]
    ):
        end = {"sent_file": sent_file, "finish_reason": reason, "asked": asked}
        for turn in spoken:
            assert not needs_empty_reply_note(turn, **end), (turn, end)
        for turn in silent:
            noted = needs_empty_reply_note(turn, **end)
            if sent_file:
                assert not noted, (turn, end)
            elif reason in cut:
                assert noted, (turn, end)
            else:
                # The model may have chosen silence, but not to who asked it.
                assert noted is asked, (turn, end)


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
