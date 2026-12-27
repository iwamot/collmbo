import json
from copy import deepcopy
from itertools import product

from litellm.types.utils import (
    ChatCompletionMessageCustomToolCall,
    ChatCompletionMessageToolCall,
    Message,
)

from app.tools_logic import (
    AbandonReply,
    ContinueReply,
    DecodedToolCall,
    RejectedToolCall,
    collect_tool_names,
    decide_after_tool_calls,
    decode_tool_call,
    format_rejected_tool_calls,
    is_mcp_tool_name,
    split_classic_tools_by_mcp_collision,
    split_classic_tools_by_reserved_name,
    split_tool_calls,
    tool_display_name,
)
from tests.mcp.tools_logic_test import NAMES, read_by_hand


def test_a_name_is_an_mcp_tools_when_it_is_written_as_one():
    for name in NAMES:
        assert is_mcp_tool_name(name) is (read_by_hand(name) is not None), name


def test_a_tool_is_shown_by_the_name_its_server_or_module_gave_it():
    for name in NAMES:
        read = read_by_hand(name)
        assert tool_display_name(name) == (name if read is None else read[0]), name


# A tool as a module may define it, with its name and whether the name is
# written as an MCP tool's.
KINDS: list[tuple[dict, str, bool]] = [
    ({"function": {"name": "get_weather"}}, "get_weather", False),
    ({"function": {"name": "reserved"}}, "reserved", False),
    ({"function": {"name": "n_0_get_weather"}}, "n_0_get_weather", True),
    ({"function": {"name": "u_3_search"}}, "u_3_search", True),
    ({"function": {"name": "b_2_run"}}, "b_2_run", True),
    ({"function": {}}, "", False),
    ({}, "", False),
]


def _toolsets():
    """Every list of up to three tools, each with its name and its kind."""
    for size in range(4):
        for picked in product(KINDS, repeat=size):
            tools: list[dict] = []
            for i, (definition, _, _) in enumerate(picked):
                tool: dict = deepcopy(definition) | {"type": "function"}
                if "function" in tool:
                    # Two tools of one name are told apart by it.
                    tool["function"]["description"] = f"definition {i}"
                tools.append(tool)
            names = [name for _, name, _ in picked]
            yield tools, names, [collides for *_, collides in picked]


def _parted(tools: list[dict], apart: list[bool]) -> tuple[list[dict], list[dict]]:
    return (
        [tool for tool, is_apart in zip(tools, apart, strict=True) if not is_apart],
        [tool for tool, is_apart in zip(tools, apart, strict=True) if is_apart],
    )


def test_the_tools_named_as_an_mcp_tool_are_set_apart_in_order():
    for tools, _, collides in _toolsets():
        given = deepcopy(tools)
        assert split_classic_tools_by_mcp_collision(tools) == _parted(tools, collides)
        assert tools == given


def test_the_tools_of_the_reserved_name_are_set_apart_in_order():
    for tools, names, _ in _toolsets():
        given = deepcopy(tools)
        for reserved in ("reserved", "get_weather", "n_0_get_weather"):
            apart = [name == reserved for name in names]
            assert split_classic_tools_by_reserved_name(tools, reserved) == _parted(
                tools, apart
            )
        assert tools == given


def test_the_names_collected_are_those_of_the_tools():
    for tools, names, _ in _toolsets():
        given = deepcopy(tools)
        assert collect_tool_names(tools) == set(names)
        assert tools == given


TOOL_NAMES = frozenset({"get_current_weather", "n_0_search"})
# Values JSON tells apart, though Python may call two of them equal.
VALUES = [
    None,
    True,
    False,
    0,
    1,
    42,
    "",
    "Tokyo 日本語\n",
    ["a", None],
    {"nested": [True, 1]},
]


def test_a_call_is_decoded_only_when_offered_and_given_an_object():
    for name, first, second, ascii_only in product(
        TOOL_NAMES, VALUES, VALUES, (False, True)
    ):
        for arguments in ({}, {"first": first, "second": second}):
            encoded = json.dumps(arguments, ensure_ascii=ascii_only)
            result = decode_tool_call(
                name=name, arguments=encoded, tool_names=TOOL_NAMES
            )
            assert isinstance(result, DecodedToolCall)
            assert json.dumps(result.arguments) == json.dumps(arguments)

    whole = '{"location": "Tokyo"}'
    # Cut short anywhere, it is no JSON; the rest is JSON, but no object.
    broken = [whole[:end] for end in range(len(whole))] + [whole + "}", "Tokyo"]
    others = [
        json.dumps(value) for value in [*VALUES, ["Tokyo"]] if value != VALUES[-1]
    ]
    for name in TOOL_NAMES:
        for arguments in broken:
            result = decode_tool_call(
                name=name, arguments=arguments, tool_names=TOOL_NAMES
            )
            assert isinstance(result, RejectedToolCall), arguments
            # The model is told where the JSON breaks.
            assert result.reason.startswith(f"Invalid arguments for {name}: ")
            assert "(char " in result.reason
        for arguments in others:
            assert decode_tool_call(
                name=name, arguments=arguments, tool_names=TOOL_NAMES
            ) == RejectedToolCall(
                reason=f"Invalid arguments for {name}: expected a JSON object"
            )
    for name in ("", "get_weather", "search", "N_0_SEARCH", "n_0_search "):
        for arguments in [whole, "{}", *broken, *others]:
            assert decode_tool_call(
                name=name, arguments=arguments, tool_names=TOOL_NAMES
            ) == RejectedToolCall(reason=f"Unknown tool: {name}")


REASONS = [
    "Unknown tool: get_weather",
    "Unknown tool: a",
    "Invalid arguments for b: expected a JSON object",
    "no; tool",
]


def test_an_abandoned_reply_gives_every_reason_in_order():
    for size in range(1, 4):
        for reasons in product(REASONS, repeat=size):
            given = list(reasons)
            told = format_rejected_tool_calls(given)
            opening = "The model kept calling tools it cannot use. "
            assert told.startswith(opening)
            rest = told.removeprefix(opening)
            for i, reason in enumerate(reasons):
                assert rest.startswith(reason), told
                rest = rest.removeprefix(reason)
                if i < size - 1:
                    assert rest.startswith("; "), told
                    rest = rest.removeprefix("; ")
            assert rest == ""
            assert given == list(reasons)


def test_a_reply_is_abandoned_at_the_second_round_with_a_rejected_call():
    for size, rounds in product(range(3), range(4)):
        for reasons in product(REASONS, repeat=size):
            given = list(reasons)
            result = decide_after_tool_calls(given, rounds)
            assert given == list(reasons)
            if not reasons:
                # A clean round keeps the count, so a later rejection still
                # ends the reply.
                assert result == ContinueReply(rejected_tool_rounds=rounds)
            elif rounds == 0:
                assert result == ContinueReply(rejected_tool_rounds=1)
            else:
                assert isinstance(result, AbandonReply)
                assert all(reason in result.message for reason in reasons)


def test_the_function_calls_of_a_message_are_set_apart_in_order():
    assert split_tool_calls(Message(content="hi")) == ([], [])
    for size in range(1, 5):
        for kinds in product(["function", "custom"], repeat=size):
            calls = [
                {"id": f"c{i}", "type": kind, kind: {"name": "f", rest: "{}"}}
                for i, kind in enumerate(kinds)
                for rest in ["arguments" if kind == "function" else "input"]
            ]
            message = Message(tool_calls=calls)
            given = message.model_dump()
            functions, others = split_tool_calls(message)
            assert all(isinstance(c, ChatCompletionMessageToolCall) for c in functions)
            assert all(
                isinstance(c, ChatCompletionMessageCustomToolCall) for c in others
            )
            for parted, wanted in ((functions, "function"), (others, "custom")):
                ids = [f"c{i}" for i, kind in enumerate(kinds) if kind == wanted]
                assert [call.id for call in parted] == ids, kinds
            assert message.model_dump() == given
