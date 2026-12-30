import litellm
import pytest
from cobito import FileOutput, TextDelta, Thinking, ToolResult, ToolUse
from litellm.exceptions import MidStreamFallbackError
from litellm.types.llms.openai import ChatCompletionThinkingBlock
from litellm.types.utils import (
    ChatCompletionDeltaCustomToolCall,
    ChatCompletionDeltaCustomToolCallPayload,
    ChatCompletionDeltaToolCall,
    ChatCompletionMessageCustomToolCall,
    ChatCompletionMessageToolCall,
    Choices,
    Delta,
    Function,
    Message,
    ModelResponse,
    StreamingChoices,
    TextCompletionResponse,
)

from app.elicitation_logic import Paused
from app.litellm_logic import (
    ChunkReading,
    EndReply,
    NoAnswer,
    RunTools,
    Turn,
    TurnRead,
    TurnSoFar,
    decide_after_turn,
    extract_delta_content,
    has_sent_file,
    is_final_chunk,
    is_finished,
    is_model_timeout,
    is_reasoning_chunk,
    is_resendable,
    is_unanswered,
    message_of,
    needs_empty_reply_note,
    read_chunk,
    read_finish_reason,
    read_turn,
    read_whole_turn,
    without_thinking,
)

EMPTY_NOTE = ":warning: The model ended without a reply. Please ask again."


def _chunk(delta: Delta | None, finish_reason: str | None = None) -> ModelResponse:
    chunk = ModelResponse(id="m1", choices=[StreamingChoices(delta=delta)], stream=True)
    # LiteLLM fills in "stop" for a reason that is not given.
    chunk.choices[0]["finish_reason"] = finish_reason
    return chunk


# What a chunk that says nothing at all may look like.
NO_DELTA = _chunk(None)
NO_CHOICES = ModelResponse(id="m1", choices=[], stream=True)


@pytest.mark.parametrize(
    ("chunk", "expected"),
    [
        (_chunk(Delta(content="Hello")), "Hello"),
        (_chunk(Delta(content="日本\n"), "stop"), "日本\n"),
        (_chunk(Delta(content="")), ""),
        (_chunk(Delta(content=None)), None),
        (_chunk(Delta(content="", reasoning_content="Let me")), ""),
        (_chunk(Delta(content=None, tool_calls=[]), "tool_calls"), None),
        (NO_DELTA, None),
        (NO_CHOICES, None),
    ],
)
def test_extract_delta_content(chunk: ModelResponse, expected: str | None):
    assert extract_delta_content(chunk) == expected


@pytest.mark.parametrize(
    ("chunk", "expected"),
    [
        (_chunk(Delta(content="", reasoning_content="Let me")), True),
        (_chunk(Delta(content="Hello", reasoning_content="Let me")), True),
        # Reasoning whose text the provider hides arrives empty.
        (_chunk(Delta(content=None, reasoning_content="")), True),
        (_chunk(Delta(content="Hello", reasoning_content=None)), False),
        (_chunk(Delta(content=None, tool_calls=[])), False),
        (NO_DELTA, False),
        (NO_CHOICES, False),
    ],
)
def test_is_reasoning_chunk(chunk: ModelResponse, expected: bool):
    assert is_reasoning_chunk(chunk) is expected


@pytest.mark.parametrize(
    ("chunk", "expected"),
    [
        (_chunk(Delta(content=None), "stop"), True),
        (_chunk(Delta(content="Hello"), "length"), True),
        (_chunk(Delta(content=None), "tool_calls"), True),
        (_chunk(Delta(content="Hello")), False),
        (_chunk(Delta(content=None)), False),
        (NO_DELTA, False),
        (NO_CHOICES, False),
    ],
)
def test_is_final_chunk(chunk: ModelResponse, expected: bool):
    assert is_final_chunk(chunk) is expected


@pytest.mark.parametrize(
    ("chunk", "so_far", "expected"),
    [
        (
            _chunk(Delta(content="Hello")),
            TurnSoFar(),
            ChunkReading((TextDelta("Hello"),), TurnSoFar("Hello"), last=False),
        ),
        (
            _chunk(Delta(content=" 日本")),
            TurnSoFar("Hello"),
            ChunkReading((TextDelta(" 日本"),), TurnSoFar("Hello 日本"), last=False),
        ),
        # Blank text waits for the words after it.
        (
            _chunk(Delta(content="\n\n")),
            TurnSoFar(),
            ChunkReading((), TurnSoFar("\n\n"), last=False),
        ),
        (
            _chunk(Delta(content=" ")),
            TurnSoFar("\n\n"),
            ChunkReading((), TurnSoFar("\n\n "), last=False),
        ),
        (
            _chunk(Delta(content="Hello")),
            TurnSoFar("\n\n"),
            ChunkReading((TextDelta("\n\nHello"),), TurnSoFar("\n\nHello"), last=False),
        ),
        (
            _chunk(Delta(content="\n\n")),
            TurnSoFar("Hello"),
            ChunkReading((TextDelta("\n\n"),), TurnSoFar("Hello\n\n"), last=False),
        ),
        # That the model thinks shows once, without empty text to end it.
        (
            _chunk(Delta(content="", reasoning_content="Let me")),
            TurnSoFar(),
            ChunkReading((Thinking("m1"),), TurnSoFar(thinking=True), last=False),
        ),
        (
            _chunk(Delta(content=None, reasoning_content="")),
            TurnSoFar("Hello"),
            ChunkReading(
                (Thinking("m1"),), TurnSoFar("Hello", thinking=True), last=False
            ),
        ),
        (
            _chunk(Delta(content="", reasoning_content="see")),
            TurnSoFar(thinking=True),
            ChunkReading((), TurnSoFar(thinking=True), last=False),
        ),
        (
            _chunk(Delta(content="Hello", reasoning_content="Let me")),
            TurnSoFar(),
            ChunkReading(
                (Thinking("m1"), TextDelta("Hello")),
                TurnSoFar("Hello", thinking=True),
                last=False,
            ),
        ),
        (
            _chunk(Delta(content="Hello")),
            TurnSoFar(thinking=True),
            ChunkReading(
                (TextDelta("Hello"),), TurnSoFar("Hello", thinking=True), last=False
            ),
        ),
        # A chunk with text that says why the turn ended is the last to read.
        (
            _chunk(Delta(content="Hello"), "stop"),
            TurnSoFar(),
            ChunkReading((TextDelta("Hello"),), TurnSoFar("Hello"), last=True),
        ),
        (
            _chunk(Delta(content=""), "length"),
            TurnSoFar("Hello"),
            ChunkReading((), TurnSoFar("Hello"), last=True),
        ),
        # The usage can follow an end that carries no text.
        (
            _chunk(Delta(content=None), "stop"),
            TurnSoFar("Hello"),
            ChunkReading((), TurnSoFar("Hello"), last=False),
        ),
        (
            NO_DELTA,
            TurnSoFar("Hi", thinking=True),
            ChunkReading((), TurnSoFar("Hi", thinking=True), last=False),
        ),
        (
            NO_CHOICES,
            TurnSoFar("Hi"),
            ChunkReading((), TurnSoFar("Hi"), last=False),
        ),
    ],
)
def test_read_chunk(chunk: ModelResponse, so_far: TurnSoFar, expected: ChunkReading):
    assert read_chunk(chunk, so_far) == expected


# --- the turn -----------------------------------------------------------------


def _call(id_: str, name: str, arguments: str = "{}") -> ChatCompletionMessageToolCall:
    return ChatCompletionMessageToolCall(
        id=id_, function=Function(name=name, arguments=arguments)
    )


def _kept(id_: str, name: str, arguments: str = "{}") -> dict:
    """A call as the conversation keeps it."""
    return {
        "id": id_,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


CUSTOM = ChatCompletionMessageCustomToolCall.model_validate(
    {"id": "c9", "type": "custom", "custom": {"name": "note", "input": "hi"}}
)
CUSTOM_KEPT = {"id": "c9", "type": "custom", "custom": {"name": "note", "input": "hi"}}
THOUGHT = ChatCompletionThinkingBlock(
    type="thinking", thinking="Let me see.", signature="c2ln"
)
HIDDEN = ChatCompletionThinkingBlock(type="thinking", thinking="", signature="c2lnMg==")


@pytest.mark.parametrize(
    ("text", "response_message", "expected"),
    [
        ("Hello", None, Turn({"role": "assistant", "content": "Hello"})),
        ("", None, Turn({"role": "assistant", "content": ""})),
        (
            "日本",
            Message(content="日本", tool_calls=None),
            Turn({"role": "assistant", "content": "日本"}),
        ),
        # The calls run in the model's order.
        (
            "Hello",
            Message(content="Hello", tool_calls=[_call("c0", "a"), _call("c1", "b")]),
            Turn(
                {
                    "role": "assistant",
                    "content": "Hello",
                    "tool_calls": [_kept("c0", "a"), _kept("c1", "b")],
                },
                tool_calls=[_call("c0", "a"), _call("c1", "b")],
            ),
        ),
        # A call is run as the model wrote it, and kept as a JSON object. The
        # second is cut short, as by the token limit.
        (
            "",
            Message(
                tool_calls=[
                    _call("c0", "a", '{"city": "東京"}'),
                    _call("c1", "a", '{"city": "東'),
                    _call("c2", "a", "[1]"),
                ]
            ),
            Turn(
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        _kept("c0", "a", '{"city": "東京"}'),
                        _kept("c1", "a", r'{"INVALID_JSON": "{\"city\": \"東"}'),
                        _kept("c2", "a", '{"INVALID_JSON": "[1]"}'),
                    ],
                },
                tool_calls=[
                    _call("c0", "a", '{"city": "東京"}'),
                    _call("c1", "a", '{"city": "東'),
                    _call("c2", "a", "[1]"),
                ],
            ),
        ),
        # The calls nothing can run are set apart, and kept all the same.
        (
            "",
            Message(tool_calls=[CUSTOM, _call("c1", "a")]),
            Turn(
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [CUSTOM_KEPT, _kept("c1", "a")],
                },
                tool_calls=[_call("c1", "a")],
                skipped=[CUSTOM],
            ),
        ),
        # Claude takes its thinking back only with the calls it led to.
        (
            "",
            Message(tool_calls=[_call("c0", "a")], thinking_blocks=[HIDDEN, THOUGHT]),
            Turn(
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [_kept("c0", "a")],
                    "thinking_blocks": [HIDDEN, THOUGHT],
                },
                tool_calls=[_call("c0", "a")],
            ),
        ),
        (
            "Hello",
            Message(content="Hello", thinking_blocks=[THOUGHT]),
            Turn({"role": "assistant", "content": "Hello"}),
        ),
    ],
)
def test_read_turn(text: str, response_message: Message | None, expected: Turn):
    assert read_turn(text, response_message) == expected


@pytest.mark.parametrize(
    ("messages", "expected"),
    [
        ([], []),
        (
            [
                {"role": "assistant", "content": "Hm", "thinking_blocks": [THOUGHT]},
                {"role": "tool", "tool_call_id": "c0", "content": "Noon."},
                {"role": "assistant", "content": "Hello"},
            ],
            [
                {"role": "assistant", "content": "Hm"},
                {"role": "tool", "tool_call_id": "c0", "content": "Noon."},
                {"role": "assistant", "content": "Hello"},
            ],
        ),
    ],
)
def test_without_thinking(messages: list[dict], expected: list[dict]):
    assert without_thinking(messages) == expected


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (None, None),
        (TextCompletionResponse(), None),
        (ModelResponse(choices=[]), None),
        (
            ModelResponse(choices=[Choices(message=Message(content="Hello"))]),
            Message(content="Hello"),
        ),
        # What LiteLLM puts together from a stream, ended or cut.
        (
            litellm.stream_chunk_builder(
                [
                    _chunk(Delta(role="assistant", content="a")),
                    _chunk(Delta(content=" b")),
                    _chunk(Delta(content="")),
                    _chunk(Delta(content="日本\n")),
                    _chunk(Delta(), "stop"),
                ]
            ),
            Message(content="a b日本\n"),
        ),
        (
            litellm.stream_chunk_builder(
                [_chunk(Delta(role="assistant", content="a"))]
            ),
            Message(content="a"),
        ),
        (litellm.stream_chunk_builder([]), None),
    ],
)
def test_message_of(
    response: ModelResponse | TextCompletionResponse | None, expected: Message | None
):
    assert message_of(response) == expected


# --- how a turn ended ---------------------------------------------------------


@pytest.mark.parametrize(
    ("turn", "finished", "expected"),
    [
        (Turn({"role": "assistant", "content": ""}), False, True),
        (Turn({"role": "assistant", "content": None}), False, True),
        (Turn({"role": "assistant"}), False, True),
        # A model that chose to say nothing says that it finished.
        (Turn({"role": "assistant", "content": ""}), True, False),
        (Turn({"role": "assistant", "content": "Hello"}), False, False),
        (Turn({"role": "assistant", "content": "Hello"}), True, False),
        (
            Turn({"role": "assistant", "content": ""}, tool_calls=[_call("c0", "a")]),
            False,
            False,
        ),
        (Turn({"role": "assistant", "content": ""}, skipped=[CUSTOM]), False, False),
    ],
)
def test_is_unanswered(turn: Turn, finished: bool, expected: bool):
    assert is_unanswered(turn, finished=finished) is expected


@pytest.mark.parametrize(
    ("chunks", "expected"),
    [
        ([], None),
        ([_chunk(Delta(content="Hello"))], None),
        ([_chunk(Delta(content="Hello")), _chunk(Delta(), "stop")], "stop"),
        ([_chunk(Delta(content="Hello"), "length")], "length"),
        # The usage and nothing can follow the end.
        ([_chunk(Delta(), "tool_calls"), NO_DELTA, NO_CHOICES], "tool_calls"),
        ([NO_CHOICES, NO_DELTA], None),
    ],
)
def test_read_finish_reason(chunks: list[ModelResponse], expected: str | None):
    assert read_finish_reason(chunks) == expected


BLANK = {"role": "assistant", "content": " \n"}
USED = {"role": "tool", "tool_call_id": "c0", "content": "It is noon."}
SPOKEN = {"role": "assistant", "content": "Let me look."}


@pytest.mark.parametrize(
    ("turn", "sent_file", "finish_reason", "asked", "expected"),
    [
        # The model may have chosen silence, but not to who asked it.
        ([BLANK], False, "stop", False, False),
        ([BLANK], False, "stop", True, True),
        # Any other end is no choice of the model's.
        ([BLANK], False, "length", False, True),
        ([BLANK], False, "content_filter", False, True),
        ([BLANK], False, "tool_calls", False, True),
        ([BLANK], False, None, False, True),
        # A file answers as text does.
        ([BLANK], True, "stop", True, False),
        ([BLANK], True, "length", False, False),
        ([SPOKEN], False, "stop", True, False),
        ([SPOKEN], False, "length", True, False),
        ([SPOKEN, USED, BLANK], False, "length", True, False),
        ([BLANK, USED, SPOKEN], False, "length", True, False),
        # A tool's answer is not shown in the thread.
        ([BLANK, USED, BLANK], False, "stop", True, True),
        ([], False, "stop", True, True),
        ([{}], False, "stop", True, True),
        ([{"content": "Hello"}], False, "stop", True, True),
        ([{"role": "assistant"}], False, "stop", True, True),
        ([{"role": "assistant", "content": None}], False, "stop", True, True),
        ([{"role": "assistant", "content": 1}], False, "stop", True, True),
        ([{"role": "assistant", "content": ""}], False, "stop", True, True),
    ],
)
def test_needs_empty_reply_note(
    turn: list[dict],
    sent_file: bool,
    finish_reason: str | None,
    asked: bool,
    expected: bool,
):
    noted = needs_empty_reply_note(
        turn, sent_file=sent_file, finish_reason=finish_reason, asked=asked
    )

    assert noted is expected


@pytest.mark.parametrize(
    ("received_any", "received", "expected"),
    [
        (False, None, False),
        (True, None, True),
        (False, "stop", True),
        (True, "length", True),
    ],
)
def test_is_finished(received_any: bool, received: str | None, expected: bool):
    assert is_finished(received_any=received_any, received=received) is expected


@pytest.mark.parametrize(
    ("event", "before", "expected"),
    [
        (FileOutput(name="a.png", data=b"x"), False, True),
        (FileOutput(name="a.png", data=b"x"), True, True),
        (ToolUse(tool_use_id="c0", name="draw"), False, False),
        (ToolUse(tool_use_id="c0", name="draw"), True, True),
        (ToolResult(tool_use_id="c0", error=False), False, False),
        (ToolResult(tool_use_id="c0", error=False), True, True),
        (Paused(text="asks", blocks=[], metadata={}), False, False),
    ],
)
def test_has_sent_file(
    event: ToolUse | ToolResult | FileOutput | Paused, before: bool, expected: bool
):
    assert has_sent_file(event, before=before) is expected


# A stream that thinks, writes, and calls tools.
STREAM = [
    _chunk(
        Delta(
            role="assistant",
            content="",
            thinking_blocks=[THOUGHT],
        )
    ),
    _chunk(Delta(content="Hello")),
    _chunk(
        Delta(
            tool_calls=[
                ChatCompletionDeltaToolCall(
                    id="c0",
                    function=Function(name="a", arguments="{}"),
                    type="function",
                    index=0,
                )
            ]
        )
    ),
    _chunk(
        Delta(
            tool_calls=[
                ChatCompletionDeltaCustomToolCall(
                    id="c9",
                    custom=ChatCompletionDeltaCustomToolCallPayload(
                        name="note", input="hi"
                    ),
                    type="custom",
                    index=1,
                )
            ]
        )
    ),
    _chunk(Delta(), "tool_calls"),
]
# A provider may send an empty list of calls.
NO_CALLS = [
    _chunk(Delta(role="assistant", content="Hello", tool_calls=[])),
    _chunk(Delta(tool_calls=[]), "stop"),
]


@pytest.mark.parametrize(
    ("chunks", "response", "received_any", "received", "expected"),
    [
        (
            [_chunk(Delta(content="Hello"), "stop")],
            ModelResponse(choices=[Choices(message=Message(content="Hello"))]),
            True,
            None,
            TurnRead(Turn({"role": "assistant", "content": "Hello"}), "stop", True),
        ),
        (
            [_chunk(Delta(content="Hello")), _chunk(Delta(), "tool_calls")],
            ModelResponse(
                choices=[Choices(message=Message(tool_calls=[_call("c0", "a")]))]
            ),
            False,
            "tool_calls",
            TurnRead(
                Turn(
                    {
                        "role": "assistant",
                        "content": "Hello",
                        "tool_calls": [_kept("c0", "a")],
                    },
                    tool_calls=[_call("c0", "a")],
                ),
                "tool_calls",
                True,
            ),
        ),
        # What LiteLLM puts together from a stream.
        (
            STREAM,
            litellm.stream_chunk_builder(STREAM),
            True,
            None,
            TurnRead(
                Turn(
                    {
                        "role": "assistant",
                        "content": "Hello",
                        "tool_calls": [_kept("c0", "a"), CUSTOM_KEPT],
                        "thinking_blocks": [THOUGHT],
                    },
                    tool_calls=[_call("c0", "a")],
                    skipped=[CUSTOM],
                ),
                "tool_calls",
                True,
            ),
        ),
        (
            NO_CALLS,
            litellm.stream_chunk_builder(NO_CALLS),
            True,
            None,
            TurnRead(Turn({"role": "assistant", "content": "Hello"}), "stop", True),
        ),
        # A stream that was cut.
        (
            [_chunk(Delta(content="Hello"))],
            None,
            False,
            None,
            TurnRead(Turn({"role": "assistant", "content": "Hello"}), None, False),
        ),
    ],
)
def test_read_whole_turn(
    chunks: list[ModelResponse],
    response: ModelResponse | TextCompletionResponse | None,
    received_any: bool,
    received: str | None,
    expected: TurnRead,
):
    read = read_whole_turn(
        "Hello", chunks, response, received_any=received_any, received=received
    )

    assert read == expected


EMPTY = Turn({"role": "assistant", "content": ""})
CALLS = Turn({"role": "assistant", "content": ""}, tool_calls=[_call("c0", "a")])


@pytest.mark.parametrize(
    ("read", "earlier", "sent_file", "asked", "expected"),
    [
        (TurnRead(EMPTY, None, False), [], False, True, NoAnswer()),
        # Nor does what came before answer in the model's place.
        (TurnRead(EMPTY, None, False), [SPOKEN], True, True, NoAnswer()),
        (
            TurnRead(CALLS, "tool_calls", True),
            [],
            False,
            True,
            RunTools([_call("c0", "a")]),
        ),
        # Calls run whatever the turn says of its end.
        (TurnRead(CALLS, None, False), [], False, True, RunTools([_call("c0", "a")])),
        (TurnRead(CALLS, "stop", True), [], False, True, RunTools([_call("c0", "a")])),
        (
            TurnRead(Turn(SPOKEN), "stop", True),
            [],
            False,
            True,
            EndReply(None, "stop"),
        ),
        (TurnRead(Turn(SPOKEN), None, False), [], False, True, EndReply(None, None)),
        (TurnRead(EMPTY, "stop", True), [], False, True, EndReply(EMPTY_NOTE, "stop")),
        (TurnRead(EMPTY, "stop", True), [], False, False, EndReply(None, "stop")),
        (
            TurnRead(EMPTY, "length", True),
            [],
            False,
            False,
            EndReply(EMPTY_NOTE, "length"),
        ),
        (
            TurnRead(Turn(BLANK), None, False),
            [BLANK],
            False,
            False,
            EndReply(EMPTY_NOTE, None),
        ),
        # The reply wrote something before, or sent a file.
        (TurnRead(EMPTY, "stop", True), [SPOKEN], False, True, EndReply(None, "stop")),
        (TurnRead(EMPTY, "stop", True), [], True, True, EndReply(None, "stop")),
        # A call nothing can run is no text.
        (
            TurnRead(
                Turn({"role": "assistant", "content": ""}, skipped=[CUSTOM]),
                "tool_calls",
                False,
            ),
            [],
            False,
            False,
            EndReply(EMPTY_NOTE, "tool_calls"),
        ),
    ],
)
def test_decide_after_turn(
    read: TurnRead,
    earlier: list[dict],
    sent_file: bool,
    asked: bool,
    expected: RunTools | EndReply | NoAnswer,
):
    step = decide_after_turn(read, earlier=earlier, sent_file=sent_file, asked=asked)

    assert step == expected


# --- a model that did not answer in time --------------------------------------


def _wrapped(error: Exception | None) -> MidStreamFallbackError:
    """How a stream that fails after it started arrives."""
    return MidStreamFallbackError(
        "failed", model="m", llm_provider="openai", original_exception=error
    )


TIMEOUT = litellm.Timeout("timed out", model="m", llm_provider="openai")
CUT = litellm.APIConnectionError("cut", llm_provider="openai", model="m")


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (TIMEOUT, True),
        (_wrapped(TIMEOUT), True),
        (CUT, False),
        (_wrapped(CUT), False),
        # Slack's calls time out with the built-in error.
        (TimeoutError(), False),
        (_wrapped(TimeoutError()), False),
        (_wrapped(None), False),
    ],
)
def test_is_model_timeout(error: Exception, expected: bool):
    assert is_model_timeout(error) is expected


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        # Sending the conversation again helps with anything but a timeout.
        (TIMEOUT, False),
        (_wrapped(TIMEOUT), False),
        (CUT, True),
        (_wrapped(CUT), True),
        (TimeoutError(), True),
        (_wrapped(None), True),
    ],
)
def test_is_resendable(error: Exception, expected: bool):
    assert is_resendable(error) is expected
