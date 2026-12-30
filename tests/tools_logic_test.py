import itertools
import json
from copy import deepcopy
from dataclasses import replace
from itertools import product

from cobito import FileOutput, ToolResult
from litellm.types.utils import (
    ChatCompletionMessageCustomToolCall,
    ChatCompletionMessageToolCall,
    Function,
    Message,
)
from mcp.types import InputRequiredResult

from app.elicitation_logic import Paused, read_input_request, unanswerable_text
from app.mcp.config_logic import BearerServer, OAuthServer, SharedServer
from app.mcp.tools_logic import OWN_NAME_KEY, build_mcp_tool_name
from app.tools_logic import (
    AbandonReply,
    CallEnd,
    ClassicCall,
    ContinueReply,
    DecodedToolCall,
    RejectedToolCall,
    SearchCall,
    SharedServerCall,
    ToolAnswer,
    UserServerCall,
    answer_from_server,
    arguments_to_send_back,
    collect_tool_names,
    decide_after_tool_calls,
    decode_tool_call,
    end_answered_call,
    end_paused_call,
    format_rejected_tool_calls,
    is_mcp_tool_name,
    name_of,
    offered_name,
    own_name,
    route_tool_call,
    split_tool_calls,
    tool_display_name,
    tool_shown,
    tools_for_model,
    tools_owner,
    usable_classic_tools,
)
from app.vector_store_logic import VECTOR_STORE_TOOL_NAME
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


def test_only_the_classic_tools_that_would_be_misrouted_are_skipped():
    for tools, names, collides in _toolsets():
        given = deepcopy(tools)
        for reserved in ("reserved", "get_weather", "n_0_get_weather"):
            usable, skipped = usable_classic_tools(tools, reserved_name=reserved)
            fits = [
                name != "" and not collide and name != reserved
                for name, collide in zip(names, collides, strict=True)
            ]
            assert usable == [t for t, fit in zip(given, fits, strict=True) if fit]
            # The operator is told of each other one, by its name and why.
            told = [
                (repr(name), "MCP" if collide else "reserved")
                if name
                else (f"tool {place}", "no name")
                for place, (name, collide, fit) in enumerate(
                    zip(names, collides, fits, strict=True), 1
                )
                if not fit
            ]
            assert len(skipped) == len(told)
            for reason, (name, why) in zip(skipped, told, strict=True):
                assert f"{name}:" in reason
                assert why in reason.partition(":")[2]
        assert tools == given


def test_what_is_no_tool_is_skipped_and_the_rest_stay():
    tool = {"type": "function", "function": {"name": "get_weather"}}
    odd: list = [None, "x", 1, [], {}, {"function": None}, {"function": {"name": 1}}]
    for one in odd:
        for tools in ([one, tool], [tool, one], (one, tool)):
            usable, [reason] = usable_classic_tools(tools, reserved_name="reserved")
            assert usable == [tool]
            assert f"tool {list(tools).index(one) + 1}:" in reason
        if not isinstance(one, list):
            usable, skipped = usable_classic_tools(one, reserved_name="reserved")
            assert (usable, len(skipped)) == ([], 1)


def test_the_names_of_a_tool_are_read_where_there_are_any():
    for name in [*NAMES, ""]:
        assert offered_name({"type": "function", "function": {"name": name}}) == name
        for own in ("a.b", "", "日本"):
            assert own_name({OWN_NAME_KEY: own}, name) == own
        for none in ({}, {OWN_NAME_KEY: None}, {OWN_NAME_KEY: 1}):
            assert own_name(none, name) == tool_display_name(name)
    odd: list = [None, "x", 1, [], {}, {"name": None}, {"name": 1}]
    assert offered_name({}) == ""
    for function in odd:
        assert offered_name({"function": function}) == ""


def test_a_tool_is_shown_by_its_own_name_when_offered_or_as_it_reads():
    for name in NAMES:
        read = read_by_hand(name)
        assert tool_shown(name, {"other": "x"}) == (name if read is None else read[0])
        # A renamed tool does not read as the name its server gave it.
        for own in ("a.b", "", "日本"):
            assert tool_shown(name, {"other": "x", name: own}) == own


def test_only_a_users_own_dm_offers_their_tools():
    # A channel, a DM, and a private channel or group DM.
    channels = {"C0AAA0001": False, "D0AAA0001": True, "G0AAA0001": False}
    for channel, user_id in product([None, "", *channels], [None, "", "U1", "W1"]):
        owner = user_id if channels.get(channel or "", False) and user_id else None
        assert tools_owner(channel, user_id) == owner, (channel, user_id)


def test_each_name_offered_is_collected_with_the_tools_own():
    own = {"n_0_get_weather": "get_weather", "u_3_search": "search", "b_2_run": "run"}
    renamed = [
        {"type": "function", "function": {"name": offered}, OWN_NAME_KEY: name}
        for offered, name in (("n_0_a_b_1f", "a.b"), ("u_3_a_b_2e", "a/b"))
    ]
    for tools, names, _ in _toolsets():
        given = deepcopy(tools)
        collected = {name: own.get(name, name) for name in names}
        assert collect_tool_names(tools) == collected
        assert tools == given
        assert collect_tool_names([*tools, *renamed]) == {
            **collected,
            "n_0_a_b_1f": "a.b",
            "u_3_a_b_2e": "a/b",
        }


def test_the_model_is_given_the_tools_without_what_only_collmbo_reads():
    for tools, _, _ in _toolsets():
        loaded = [
            {**tool, OWN_NAME_KEY: "a.b"} if i % 2 else tool
            for i, tool in enumerate(tools)
        ]
        given = deepcopy(loaded)
        assert tools_for_model(loaded) == tools
        assert loaded == given


TOOL_NAMES = {"get_current_weather": "get_current_weather", "n_0_search": "search"}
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
    # JSON that Python does not read: a number too long, and lists too deep.
    for name, arguments in product(TOOL_NAMES, ("9" * 5000, "[" * 100_000)):
        result = decode_tool_call(name=name, arguments=arguments, tool_names=TOOL_NAMES)
        assert isinstance(result, RejectedToolCall)
        assert result.reason.startswith(f"Invalid arguments for {name}: ")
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


NO_AUTH: list[SharedServer] = [
    {"name": f"open{i}", "url": f"https://open{i}.example", "upload_files": i == 1}
    for i in range(3)
]
# The last one's token is not set. The second is named as a no-auth server is.
BEARERS: list[BearerServer] = [
    {
        "name": name,
        "url": f"https://{token_env.lower()}.example",
        "token_env": token_env,
        "upload_files": False,
    }
    for name, token_env in (("held", "T0"), ("open1", "T1"), ("bare", "T2"))
]
OAUTH: list[OAuthServer] = [
    {
        "name": f"own{i}",
        "url": f"https://own{i}.example",
        "upload_files": False,
        "agentcore_provider": "github",
        "scopes": [],
        "additional_headers": {},
    }
    for i in range(3)
]
ENV = {"T0": "secret0", "T1": "secret1", "OTHER": "secret2"}
CLASSIC_NAMES = ["get_weather", "n_x_search", "none_0_search"]
MCP_NAMES = {
    build_mcp_tool_name(spec, auth_type, index): (spec, auth_type, index)
    for spec, auth_type, index in product(
        ["search", "n_0_x"], ["none", "bearer", "user_federation"], range(3)
    )
}
# Tools offered under other names than their own.
RENAMED = {
    f"{short}_{index}_admin_tools_list_1f": ("admin.tools.list", auth_type, index)
    for (short, auth_type), index in product(
        [("n", "none"), ("b", "bearer"), ("u", "user_federation")], range(3)
    )
}
MCP_NAMES |= RENAMED
ROUTED = [*CLASSIC_NAMES, *MCP_NAMES, VECTOR_STORE_TOOL_NAME]


def _route(
    name: str,
    arguments: str = "{}",
    *,
    offered: list[str] = ROUTED,
    module: str | None = "tools",
    user: str | None = "U1",
    paused_before: bool = False,
    configured: int = 3,
):
    return route_tool_call(
        name=name,
        arguments=arguments,
        tool_names={own: MCP_NAMES.get(own, (own,))[0] for own in offered},
        no_auth_servers=NO_AUTH[:configured],
        bearer_servers=BEARERS[:configured],
        oauth_servers=OAUTH[:configured],
        tools_module_name=module,
        user_id=user,
        env=ENV,
        paused_before=paused_before,
    )


def test_a_call_goes_where_its_name_says_with_the_arguments_given():
    given = deepcopy((NO_AUTH, BEARERS, ENV))
    arguments = {"query": "hours", "n": [1, None]}
    for name in ROUTED:
        route = _route(name, json.dumps(arguments))
        if name == VECTOR_STORE_TOOL_NAME:
            assert route == SearchCall(query="hours")
            continue
        assert not isinstance(route, (RejectedToolCall, SearchCall)), name
        assert route.arguments == arguments
        if name in CLASSIC_NAMES:
            assert isinstance(route, ClassicCall)
            assert (route.module_name, route.function_name) == ("tools", name)
            continue
        spec, auth_type, index = MCP_NAMES[name]
        assert not isinstance(route, ClassicCall)
        assert route.tool_name == spec
        if auth_type == "user_federation":
            assert isinstance(route, UserServerCall)
            assert (route.server, route.user_id) == (OAUTH[index], "U1")
        else:
            assert isinstance(route, SharedServerCall)
            servers = NO_AUTH if auth_type == "none" else BEARERS
            assert route.server == servers[index]
    assert (NO_AUTH, BEARERS, ENV) == given


def test_a_token_goes_only_to_the_server_it_is_set_for():
    partitions: dict[str, str] = {}
    for name in MCP_NAMES:
        route = _route(name)
        if not isinstance(route, SharedServerCall):
            continue
        sent = {
            token for token in ENV.values() if token in json.dumps(route.headers or {})
        }
        due = {
            "https://t0.example": {"secret0"},
            "https://t1.example": {"secret1"},
        }.get(route.server["url"], set())
        assert sent == due, name
        # What is kept for one credential is never served to another.
        assert partitions.setdefault(route.server["url"], route.partition) == (
            route.partition
        )
        # Nor does a log of the call show the token.
        assert not any(token in repr(route) for token in ENV.values())
    assert len(set(partitions.values())) == len(partitions) == 6


def test_a_call_that_cannot_be_made_is_rejected_and_goes_nowhere():
    for name in ROUTED:
        unknown = RejectedToolCall(reason=f"Unknown tool: {name}")
        others = [other for other in ROUTED if other != name]
        assert _route(name, offered=others) == unknown
        for broken in ("", "{", "[]", "null"):
            route = _route(name, broken)
            assert isinstance(route, RejectedToolCall)
            assert route.reason.startswith(f"Invalid arguments for {name}: ")
        # Without a module there are no classic tools, and nobody's own server
        # is called for no one.
        assert (_route(name, module=None) == unknown) is (name in CLASSIC_NAMES)
        for user in (None, ""):
            owned = MCP_NAMES.get(name, ("", "", 0))[1] == "user_federation"
            assert (_route(name, user=user) == unknown) is owned


def test_a_call_to_a_server_no_longer_configured_goes_nowhere():
    # A reply can pause under one configuration and go on under another.
    for (name, (_, _, index)), configured, paused_before in product(
        MCP_NAMES.items(), range(4), (False, True)
    ):
        route = _route(name, configured=configured, paused_before=paused_before)
        gone = route == RejectedToolCall(reason=f"Unknown tool: {name}")
        assert gone is (index >= configured), (name, configured)


def test_a_paused_call_to_a_persons_own_server_goes_on_though_they_signed_out():
    # Their tools are offered only while they are signed in.
    others = [name for name in ROUTED if name not in MCP_NAMES]
    for name, user in product(ROUTED, ("U1", None)):
        offered = _route(name, user=user, paused_before=True)
        assert offered == _route(name, user=user), name
        gone = [other for other in others if other != name]
        route = _route(name, offered=gone, user=user, paused_before=True)
        if name in RENAMED and isinstance(offered, UserServerCall):
            # Its own name went with the listing; the call still reaches the
            # one server, which is where the sign-in is asked for again.
            assert isinstance(route, UserServerCall)
            assert replace(route, tool_name=offered.tool_name) == offered
        elif MCP_NAMES.get(name, ("", "", 0))[1] == "user_federation":
            assert route == offered, name
        else:
            assert route == RejectedToolCall(reason=f"Unknown tool: {name}")


def test_a_search_is_for_the_query_given_or_for_nothing():
    for given in ({}, *({"query": query} for query in ("", " ", "hours", "日本\n"))):
        for other, user in product(({}, {"limit": 3}), ("U1", None)):
            route = _route(VECTOR_STORE_TOOL_NAME, json.dumps(given | other), user=user)
            assert route == SearchCall(query=given.get("query", "")), given
    for query in (None, 1, True, ["hours"], {"a": "hours"}):
        route = _route(VECTOR_STORE_TOOL_NAME, json.dumps({"query": query}))
        assert route == SearchCall(query=""), query


CALL = ChatCompletionMessageToolCall(
    id="c1", function=Function(name="n_0_delete", arguments="{}")
)
FILES = [FileOutput(name="a.png", data=b"a"), FileOutput(name="b", data=b"")]


def _request(url: str) -> InputRequiredResult:
    params = {"mode": "url", "url": url, "message": "Sign in"}
    return InputRequiredResult.model_validate(
        {
            "resultType": "input_required",
            "inputRequests": {"k": {"method": "elicitation/create", "params": params}},
        }
    )


def test_what_a_server_gives_is_the_answer_as_it_is():
    for text, count in product(["", "sunny", "日本\n"], range(3)):
        files = FILES[:count]
        answer = answer_from_server(
            (text, list(files)), tool_call=CALL, server_name="Tickets"
        )
        assert answer == ToolAnswer(content=text, files=files)


def test_a_server_that_asks_pauses_the_call_or_the_model_is_told_why_not():
    for server in ("Tickets", "日本"):
        asks = _request("https://a.example/")
        paused = answer_from_server(asks, tool_call=CALL, server_name=server)
        assert paused == read_input_request(asks, tool_call=CALL, server_name=server)
        assert not isinstance(paused, ToolAnswer)

        answer = answer_from_server(
            _request("javascript:alert(1)"), tool_call=CALL, server_name=server
        )
        reason = "it asks to open a URL that is not a web address"
        assert answer == ToolAnswer(
            content=unanswerable_text(reason), not_asked=f"{server}'s input: {reason}"
        )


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
            answered = CallEnd(events=(), message={"role": "tool"})
            # Calls that were answered stand between those that were rejected.
            ends = [answered]
            for reason in reasons:
                ends += [replace(answered, rejection=reason), answered]
            given = list(ends)
            result = decide_after_tool_calls(ends, rounds)
            assert ends == given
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


def test_arguments_go_back_as_a_json_object_that_keeps_what_the_model_wrote():
    objects = ["{}", ' {"city": "東京"}\n', '{"a": {"b": [1, null]}}']
    # The other JSON values, and objects cut short at every length.
    others = ["[1]", '"text"', "17", "true", "null", "\\", 'say "hi"']
    cut = [whole.strip()[:size] for whole in objects for size in range(1, 6)]
    for arguments in objects:
        assert arguments_to_send_back(arguments) == arguments
    unread = ["9" * 5000, "[" * 100_000]
    for arguments in others + unread + [text for text in cut if text != "{}"]:
        sent = json.loads(arguments_to_send_back(arguments))
        assert isinstance(sent, dict)
        assert list(sent.values()) == [arguments]


def test_an_answered_call_gives_its_files_and_then_ends():
    for call_id, name, text, count, rejected in itertools.product(
        ["c1", "toolu_日本"],
        ["none_0_run", None],
        ["", "sunny", "日本\n"],
        range(3),
        [False, True],
    ):
        tool_call = ChatCompletionMessageToolCall(
            id=call_id, function=Function(name=name, arguments="{}")
        )
        given = tool_call.model_dump()
        answer = ToolAnswer(content=text, files=FILES[:count], rejected=rejected)
        end = end_answered_call(tool_call, answer)
        # Shown as an error only when no tool was called.
        assert list(end.events) == [
            *FILES[:count],
            ToolResult(tool_use_id=call_id, error=rejected),
        ]
        assert end.rejection == (text if rejected else None)
        # Every tool call is to be answered by its ID.
        assert end.message == {
            "tool_call_id": call_id,
            "role": "tool",
            "name": name or "",
            "content": text,
        }
        assert tool_call.model_dump() == given


def test_a_paused_call_waits_or_is_answered_with_why_nobody_was_asked():
    question = Paused(text="May I?", blocks=[{"type": "divider"}], metadata={"a": 1})
    for call_id, name, paused in itertools.product(
        ["c1", "toolu_日本"], ["none_0_run", None], [question, None]
    ):
        tool_call = ChatCompletionMessageToolCall(
            id=call_id, function=Function(name=name, arguments="{}")
        )
        given = tool_call.model_dump()
        end = end_paused_call(tool_call, paused)
        # The call ends in Slack's timeline either way, and first.
        shown, *rest = end.events
        assert isinstance(shown, ToolResult)
        assert shown.tool_use_id == call_id
        assert shown.error is (paused is None)
        # Either someone is asked or the model is told, never both.
        assert rest == ([] if paused is None else [paused])
        assert (end.message is None) is (paused is not None)
        if end.message is not None:
            # Every tool call is to be answered by its ID.
            assert end.message == {
                "tool_call_id": call_id,
                "role": "tool",
                "name": name or "",
                "content": unanswerable_text("the paused reply could not be kept"),
            }
        assert tool_call.model_dump() == given


def test_the_name_of_a_call_is_the_one_the_model_wrote():
    for name in [*NAMES, "", None]:
        call = ChatCompletionMessageToolCall(
            id="c0", function=Function(name=name, arguments="{}")
        )
        assert name_of(call) == (name or "")
