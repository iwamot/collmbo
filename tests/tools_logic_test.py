import pytest
from cobito import FileOutput, ToolResult
from litellm.types.utils import (
    ChatCompletionMessageCustomToolCall,
    ChatCompletionMessageToolCall,
    Function,
    Message,
)
from mcp.types import InputRequiredResult

from app.elicitation_logic import Paused, PausedCall, Question
from app.mcp.config_logic import BearerServer, OAuthServer, SharedServer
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
    tools_together,
    usable_classic_tools,
)

Route = RejectedToolCall | SearchCall | ClassicCall | UserServerCall | SharedServerCall


def _call(id_: str, name: str | None) -> ChatCompletionMessageToolCall:
    return ChatCompletionMessageToolCall(
        id=id_, function=Function(name=name, arguments="{}")
    )


CALL = _call("c1", "n_0_delete")
NAMELESS = _call("toolu_日本", None)

# --- the names of tools -------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("n_0_search", True),
        ("u_3_get_user_info", True),
        ("b_12_run", True),
        ("n_1_0_x", True),
        ("n_0_日本", True),
        ("n_0_", True),
        ("n_999999999_search", True),
        ("search", False),
        ("get_weather", False),
        ("get_user_info", False),
        ("n_0", False),
        ("", False),
        # No kind of server is written so.
        ("x_0_search", False),
        ("N_0_search", False),
        ("none_0_search", False),
        ("_0_search", False),
        # Nor is an index, though Python reads some of these as numbers.
        ("n_x_search", False),
        ("n__search", False),
        ("n_01_search", False),
        ("n_-1_search", False),
        ("n_+1_search", False),
        ("n_ 1_search", False),
        ("n_²_search", False),
        ("n_١_search", False),
        ("n_1000000000_search", False),
        pytest.param("n_" + "9" * 5000 + "_search", False, id="5000 digits"),
    ],
)
def test_is_mcp_tool_name(name: str, expected: bool):
    assert is_mcp_tool_name(name) is expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("n_0_search", "search"),
        ("u_3_get_user_info", "get_user_info"),
        ("b_12_n_0_x", "n_0_x"),
        ("n_0_", ""),
        ("get_weather", "get_weather"),
        ("n_01_search", "n_01_search"),
        ("x_0_search", "x_0_search"),
        ("", ""),
    ],
)
def test_tool_display_name(name: str, expected: str):
    assert tool_display_name(name) == expected


@pytest.mark.parametrize(
    ("tool_call", "expected"),
    [
        (_call("c0", "n_0_search"), "n_0_search"),
        (_call("c0", "日本"), "日本"),
        (_call("c0", ""), ""),
        (_call("c0", None), ""),
    ],
)
def test_name_of(tool_call: ChatCompletionMessageToolCall, expected: str):
    assert name_of(tool_call) == expected


@pytest.mark.parametrize(
    ("name", "tool_names", "expected"),
    [
        ("get_weather", {"get_weather": "get_weather"}, "get_weather"),
        # A renamed tool does not read as the name its server gave it.
        ("n_0_a_b_1f", {"n_0_a_b_1f": "a.b"}, "a.b"),
        ("n_0_x", {"n_0_x": ""}, ""),
        # A tool that was not offered.
        ("n_0_search", {"other": "x"}, "search"),
        ("get_weather", {}, "get_weather"),
    ],
)
def test_tool_shown(name: str, tool_names: dict[str, str], expected: str):
    assert tool_shown(name, tool_names) == expected


@pytest.mark.parametrize(
    ("tool", "expected"),
    [
        ({"type": "function", "function": {"name": "get_weather"}}, "get_weather"),
        ({"function": {"name": ""}}, ""),
        ({"function": {"name": None}}, ""),
        ({"function": {"name": 1}}, ""),
        ({"function": {}}, ""),
        ({"function": None}, ""),
        ({"function": "x"}, ""),
        ({"function": 1}, ""),
        ({"function": []}, ""),
        ({}, ""),
    ],
)
def test_offered_name(tool: dict, expected: str):
    assert offered_name(tool) == expected


@pytest.mark.parametrize(
    ("tool", "name", "expected"),
    [
        ({"mcp_name": "a.b"}, "n_0_a_b_1f", "a.b"),
        ({"mcp_name": ""}, "n_0_search", ""),
        # Without one, the name it is offered under as it reads.
        ({}, "n_0_search", "search"),
        ({}, "get_weather", "get_weather"),
        ({"mcp_name": None}, "n_0_search", "search"),
        ({"mcp_name": 1}, "n_0_search", "search"),
    ],
)
def test_own_name(tool: dict, name: str, expected: str):
    assert own_name(tool, name) == expected


def _tool(name: str, **more: str) -> dict:
    return {"type": "function", "function": {"name": name}, **more}


NO_NAME = "it has no name."
MISROUTED = (
    "its name collides with the MCP tool naming scheme and would be misrouted "
    "to an MCP server."
)
RESERVED = "its name is reserved for the vector store search tool."
NO_LIST = "Skipping the classic tools: they are not a list."


@pytest.mark.parametrize(
    ("tools", "expected"),
    [
        ([], ([], [])),
        # Two tools of one name are both kept.
        (
            [_tool("get_weather", place="1"), _tool("run"), _tool("get_weather")],
            ([_tool("get_weather", place="1"), _tool("run"), _tool("get_weather")], []),
        ),
        ((_tool("get_weather"),), ([_tool("get_weather")], [])),
        # A name near an MCP tool's is not one.
        ([_tool("none_0_search")], ([_tool("none_0_search")], [])),
        (
            [_tool("n_0_search"), _tool("get_weather"), _tool("u_3_run")],
            (
                [_tool("get_weather")],
                [
                    f"Skipping classic tool 'n_0_search': {MISROUTED}",
                    f"Skipping classic tool 'u_3_run': {MISROUTED}",
                ],
            ),
        ),
        (
            [_tool("reserved"), _tool("get_weather")],
            (
                [_tool("get_weather")],
                [f"Skipping classic tool 'reserved': {RESERVED}"],
            ),
        ),
        # What has no name is told of by its place.
        (
            [_tool("get_weather"), {"function": {}}, _tool("run"), {}],
            (
                [_tool("get_weather"), _tool("run")],
                [
                    f"Skipping classic tool 2: {NO_NAME}",
                    f"Skipping classic tool 4: {NO_NAME}",
                ],
            ),
        ),
        (
            [None, "x", 1, [], {"function": None}, {"function": {"name": 1}}],
            (
                [],
                [
                    f"Skipping classic tool 1: {NO_NAME}",
                    f"Skipping classic tool 2: {NO_NAME}",
                    f"Skipping classic tool 3: {NO_NAME}",
                    f"Skipping classic tool 4: {NO_NAME}",
                    f"Skipping classic tool 5: {NO_NAME}",
                    f"Skipping classic tool 6: {NO_NAME}",
                ],
            ),
        ),
        # What the module names as its tools is no list.
        (None, ([], [NO_LIST])),
        ("x", ([], [NO_LIST])),
        (1, ([], [NO_LIST])),
        (_tool("get_weather"), ([], [NO_LIST])),
    ],
)
def test_usable_classic_tools(tools: object, expected: tuple[list[dict], list[str]]):
    assert usable_classic_tools(tools, reserved_name="reserved") == expected


@pytest.mark.parametrize(
    ("groups", "expected"),
    [
        (
            ([_tool("b"), _tool("a")], [_tool("d")], [], [_tool("c")]),
            [_tool("b"), _tool("a"), _tool("d"), _tool("c")],
        ),
        # A kind that is not offered leaves the others.
        ((None, [_tool("a")], [], None), [_tool("a")]),
        ((None, None), []),
        (([], []), []),
        ((), []),
        # The same tool in two kinds stays twice.
        (([_tool("a")], [_tool("a")]), [_tool("a"), _tool("a")]),
    ],
)
def test_tools_together(groups: tuple[list[dict] | None, ...], expected: list[dict]):
    assert tools_together(*groups) == expected


@pytest.mark.parametrize(
    ("tools", "expected"),
    [
        ([], {}),
        (
            [
                _tool("get_weather"),
                _tool("n_0_search"),
                _tool("n_0_a_b_1f", mcp_name="a.b"),
            ],
            {"get_weather": "get_weather", "n_0_search": "search", "n_0_a_b_1f": "a.b"},
        ),
        ([{}], {"": ""}),
    ],
)
def test_collect_tool_names(tools: list[dict], expected: dict[str, str]):
    assert collect_tool_names(tools) == expected


@pytest.mark.parametrize(
    ("tools", "expected"),
    [
        ([], []),
        (
            [_tool("n_0_a_b_1f", mcp_name="a.b"), _tool("get_weather"), {}],
            [_tool("n_0_a_b_1f"), _tool("get_weather"), {}],
        ),
    ],
)
def test_tools_for_model(tools: list[dict], expected: list[dict]):
    assert tools_for_model(tools) == expected


@pytest.mark.parametrize(
    ("channel", "user_id", "expected"),
    [
        ("D0AAA0001", "U1", "U1"),
        ("D0AAA0001", None, None),
        ("D0AAA0001", "", None),
        # A channel, and a private channel or group DM.
        ("C0AAA0001", "U1", None),
        ("G0AAA0001", "U1", None),
        ("", "U1", None),
        (None, "U1", None),
        (None, None, None),
    ],
)
def test_tools_owner(channel: str | None, user_id: str | None, expected: str | None):
    assert tools_owner(channel, user_id) == expected


# --- the arguments of a call --------------------------------------------------

SEARCH_ONLY = {"n_0_search": "search"}
NOT_AN_OBJECT = "Invalid arguments for n_0_search: expected a JSON object"
INVALID = "Invalid arguments for n_0_search: "


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ("{}", "DecodedToolCall(arguments={})"),
        (
            '{"location": "Tokyo 日本語\\n"}',
            r"DecodedToolCall(arguments={'location': 'Tokyo 日本語\n'})",
        ),
        (
            r'{"location": "\u65e5\u672c"}',
            "DecodedToolCall(arguments={'location': '日本'})",
        ),
        # JSON tells true and 1 apart, which Python calls equal.
        (
            '{"a": true, "b": 1, "c": false, "d": 0, "e": null}',
            (
                "DecodedToolCall(arguments="
                "{'a': True, 'b': 1, 'c': False, 'd': 0, 'e': None})"
            ),
        ),
        (
            ' {"a": ["x", null], "b": {"c": [true, 1.5]}}\n',
            "DecodedToolCall(arguments={'a': ['x', None], 'b': {'c': [True, 1.5]}})",
        ),
    ],
)
def test_decode_tool_call(arguments: str, expected: str):
    decoded = decode_tool_call(
        name="n_0_search", arguments=arguments, tool_names=SEARCH_ONLY
    )

    assert isinstance(decoded, DecodedToolCall)
    assert repr(decoded) == expected


@pytest.mark.parametrize(
    ("name", "arguments", "expected"),
    [
        # A tool that was not offered, whatever it is called with.
        ("get_weather", "{}", RejectedToolCall("Unknown tool: get_weather")),
        ("get_weather", "{", RejectedToolCall("Unknown tool: get_weather")),
        ("search", "{}", RejectedToolCall("Unknown tool: search")),
        ("N_0_SEARCH", "{}", RejectedToolCall("Unknown tool: N_0_SEARCH")),
        ("n_0_search ", "{}", RejectedToolCall("Unknown tool: n_0_search ")),
        ("", "{}", RejectedToolCall("Unknown tool: ")),
        # Arguments cut short tell the model where they break.
        (
            "n_0_search",
            "",
            RejectedToolCall(f"{INVALID}Expecting value: line 1 column 1 (char 0)"),
        ),
        (
            "n_0_search",
            '{"location"',
            RejectedToolCall(
                f"{INVALID}Expecting ':' delimiter: line 1 column 12 (char 11)"
            ),
        ),
        (
            "n_0_search",
            '{"location": "To',
            RejectedToolCall(
                f"{INVALID}Unterminated string starting at: line 1 column 14 (char 13)"
            ),
        ),
        (
            "n_0_search",
            '{"location": "Tokyo"',
            RejectedToolCall(
                f"{INVALID}Expecting ',' delimiter: line 1 column 21 (char 20)"
            ),
        ),
        (
            "n_0_search",
            "{}}",
            RejectedToolCall(f"{INVALID}Extra data: line 1 column 3 (char 2)"),
        ),
        (
            "n_0_search",
            "Tokyo",
            RejectedToolCall(f"{INVALID}Expecting value: line 1 column 1 (char 0)"),
        ),
        # JSON, but no object.
        ("n_0_search", "null", RejectedToolCall(NOT_AN_OBJECT)),
        ("n_0_search", "true", RejectedToolCall(NOT_AN_OBJECT)),
        ("n_0_search", "42", RejectedToolCall(NOT_AN_OBJECT)),
        ("n_0_search", '"Tokyo"', RejectedToolCall(NOT_AN_OBJECT)),
        ("n_0_search", '["Tokyo"]', RejectedToolCall(NOT_AN_OBJECT)),
    ],
)
def test_decode_tool_call_rejected(
    name: str, arguments: str, expected: RejectedToolCall
):
    decoded = decode_tool_call(name=name, arguments=arguments, tool_names=SEARCH_ONLY)

    assert decoded == expected


@pytest.mark.parametrize(
    "arguments", ["9" * 5000, "[" * 100_000], ids=["5000 digits", "100000 lists"]
)
def test_decode_tool_call_of_json_python_does_not_read(arguments: str):
    decoded = decode_tool_call(
        name="n_0_search", arguments=arguments, tool_names=SEARCH_ONLY
    )

    assert isinstance(decoded, RejectedToolCall)
    assert decoded.reason.startswith(INVALID)


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        # A JSON object goes back as it is.
        ("{}", "{}"),
        (' {"city": "東京"}\n', ' {"city": "東京"}\n'),
        ('{"a": {"b": [1, null]}}', '{"a": {"b": [1, null]}}'),
        # Anything else goes back in one.
        ("[1]", '{"INVALID_JSON": "[1]"}'),
        ('"text"', r'{"INVALID_JSON": "\"text\""}'),
        ("17", '{"INVALID_JSON": "17"}'),
        ("true", '{"INVALID_JSON": "true"}'),
        ("null", '{"INVALID_JSON": "null"}'),
        ("", '{"INVALID_JSON": ""}'),
        ("{", '{"INVALID_JSON": "{"}'),
        ('{"city": "東', r'{"INVALID_JSON": "{\"city\": \"東"}'),
        ("\\", r'{"INVALID_JSON": "\\"}'),
        ("Tokyo", '{"INVALID_JSON": "Tokyo"}'),
        pytest.param(
            "9" * 5000, '{"INVALID_JSON": "' + "9" * 5000 + '"}', id="5000 digits"
        ),
        pytest.param(
            "[" * 100_000,
            '{"INVALID_JSON": "' + "[" * 100_000 + '"}',
            id="100000 lists",
        ),
    ],
)
def test_arguments_to_send_back(arguments: str, expected: str):
    assert arguments_to_send_back(arguments) == expected


# --- where a call goes --------------------------------------------------------


def _bearer(name: str, url: str, token_env: str) -> BearerServer:
    return {"name": name, "url": url, "upload_files": False, "token_env": token_env}


def _oauth(name: str) -> OAuthServer:
    return {
        "name": name,
        "url": f"https://{name}.example",
        "upload_files": False,
        "agentcore_provider": "github",
        "scopes": [],
        "additional_headers": {},
    }


OPEN0: SharedServer = {
    "name": "open0",
    "url": "https://open0.example",
    "upload_files": False,
}
OPEN1: SharedServer = {
    "name": "open1",
    "url": "https://open1.example",
    "upload_files": True,
}
HELD = _bearer("held", "https://held.example", "T0")
# It is named as a no-auth server is.
HELD_OPEN1 = _bearer("open1", "https://t1.example", "T1")
# Its token is not set.
BARE = _bearer("bare", "https://bare.example", "T2")
OWN0 = _oauth("own0")
OWN1 = _oauth("own1")
NO_AUTH_SERVERS = [OPEN0, OPEN1]
BEARER_SERVERS = [HELD, HELD_OPEN1, BARE]
OAUTH_SERVERS = [OWN0, OWN1]
ENV = {"T0": "secret0", "T1": "secret1", "OTHER": "secret2"}
SEARCH = "collmbo_search_knowledge_base"
OFFERED = {
    "get_weather": "get_weather",
    "none_0_search": "none_0_search",
    "n_0_search": "search",
    "n_1_n_0_x": "n_0_x",
    "n_2_search": "search",
    "n_0_admin_tools_list_1f": "admin.tools.list",
    "b_0_search": "search",
    "b_1_search": "search",
    "b_2_search": "search",
    "b_3_search": "search",
    "u_0_search": "search",
    "u_1_admin_tools_list_1f": "admin.tools.list",
    "u_2_search": "search",
    SEARCH: SEARCH,
}


@pytest.mark.parametrize(
    ("name", "arguments", "expected"),
    [
        (
            "get_weather",
            '{"n": [1, null]}',
            ClassicCall("tools", "get_weather", {"n": [1, None]}),
        ),
        ("none_0_search", "{}", ClassicCall("tools", "none_0_search", {})),
        # What is kept for one credential is never served to another, so each
        # server has a partition of its own.
        (
            "n_0_search",
            '{"q": "hours"}',
            SharedServerCall(
                OPEN0, '["none", "open0", null]', "search", {"q": "hours"}
            ),
        ),
        (
            "n_1_n_0_x",
            "{}",
            SharedServerCall(OPEN1, '["none", "open1", null]', "n_0_x", {}),
        ),
        # A tool offered under another name than its own.
        (
            "n_0_admin_tools_list_1f",
            "{}",
            SharedServerCall(OPEN0, '["none", "open0", null]', "admin.tools.list", {}),
        ),
        # A token goes only to the server it is set for.
        (
            "b_0_search",
            '{"q": "hours"}',
            SharedServerCall(
                HELD,
                '["bearer", "held", null]',
                "search",
                {"q": "hours"},
                {"Authorization": "Bearer secret0"},
            ),
        ),
        (
            "b_1_search",
            "{}",
            SharedServerCall(
                HELD_OPEN1,
                '["bearer", "open1", null]',
                "search",
                {},
                {"Authorization": "Bearer secret1"},
            ),
        ),
        (
            "b_2_search",
            "{}",
            SharedServerCall(BARE, '["bearer", "bare", null]', "search", {}, None),
        ),
        (
            "u_0_search",
            '{"q": "hours"}',
            UserServerCall(OWN0, "U1", "search", {"q": "hours"}),
        ),
        (
            "u_1_admin_tools_list_1f",
            "{}",
            UserServerCall(OWN1, "U1", "admin.tools.list", {}),
        ),
        # A search is for the query given, or for nothing.
        (SEARCH, '{"query": "hours", "limit": 3}', SearchCall("hours")),
        (SEARCH, '{"query": "日本\\n"}', SearchCall("日本\n")),
        (SEARCH, '{"query": " "}', SearchCall(" ")),
        (SEARCH, "{}", SearchCall("")),
        (SEARCH, '{"query": null}', SearchCall("")),
        (SEARCH, '{"query": 1}', SearchCall("")),
        (SEARCH, '{"query": true}', SearchCall("")),
        (SEARCH, '{"query": ["hours"]}', SearchCall("")),
        (SEARCH, '{"query": {"a": "hours"}}', SearchCall("")),
        # Servers that are no longer configured.
        ("n_2_search", "{}", RejectedToolCall("Unknown tool: n_2_search")),
        ("b_3_search", "{}", RejectedToolCall("Unknown tool: b_3_search")),
        ("u_2_search", "{}", RejectedToolCall("Unknown tool: u_2_search")),
        # Tools that were not offered.
        ("n_1_other", "{}", RejectedToolCall("Unknown tool: n_1_other")),
        ("u_0_other", "{}", RejectedToolCall("Unknown tool: u_0_other")),
        ("other", "{}", RejectedToolCall("Unknown tool: other")),
        (
            "b_0_search",
            "[]",
            RejectedToolCall(
                "Invalid arguments for b_0_search: expected a JSON object"
            ),
        ),
        (
            SEARCH,
            "",
            RejectedToolCall(
                "Invalid arguments for collmbo_search_knowledge_base: "
                "Expecting value: line 1 column 1 (char 0)"
            ),
        ),
    ],
)
def test_route_tool_call(name: str, arguments: str, expected: Route):
    route = route_tool_call(
        name=name,
        arguments=arguments,
        tool_names=OFFERED,
        no_auth_servers=NO_AUTH_SERVERS,
        bearer_servers=BEARER_SERVERS,
        oauth_servers=OAUTH_SERVERS,
        tools_module_name="tools",
        user_id="U1",
        env=ENV,
        paused_before=False,
    )

    assert route == expected


@pytest.mark.parametrize(
    ("name", "tools_module_name", "user_id", "expected"),
    [
        # Without a module there are no classic tools.
        ("get_weather", None, "U1", RejectedToolCall("Unknown tool: get_weather")),
        ("u_0_search", None, "U1", UserServerCall(OWN0, "U1", "search", {})),
        # Nobody's own server is called for no one.
        ("u_0_search", "tools", None, RejectedToolCall("Unknown tool: u_0_search")),
        ("u_0_search", "tools", "", RejectedToolCall("Unknown tool: u_0_search")),
        ("get_weather", "tools", None, ClassicCall("tools", "get_weather", {})),
        (
            "n_0_search",
            None,
            None,
            SharedServerCall(OPEN0, '["none", "open0", null]', "search", {}),
        ),
        (SEARCH, None, None, SearchCall("")),
    ],
)
def test_route_tool_call_without_a_module_or_a_user(
    name: str, tools_module_name: str | None, user_id: str | None, expected: Route
):
    route = route_tool_call(
        name=name,
        arguments="{}",
        tool_names=OFFERED,
        no_auth_servers=NO_AUTH_SERVERS,
        bearer_servers=BEARER_SERVERS,
        oauth_servers=OAUTH_SERVERS,
        tools_module_name=tools_module_name,
        user_id=user_id,
        env=ENV,
        paused_before=False,
    )

    assert route == expected


@pytest.mark.parametrize(
    ("name", "tool_names", "user_id", "expected"),
    [
        # A person's own tools are offered only while they are signed in, and
        # the call is what asks them to sign in again.
        ("u_0_search", {}, "U1", UserServerCall(OWN0, "U1", "search", {})),
        ("u_0_search", OFFERED, "U1", UserServerCall(OWN0, "U1", "search", {})),
        # The own name of a renamed tool goes with the listing.
        (
            "u_1_admin_tools_list_1f",
            OFFERED,
            "U1",
            UserServerCall(OWN1, "U1", "admin.tools.list", {}),
        ),
        (
            "u_1_admin_tools_list_1f",
            {},
            "U1",
            UserServerCall(OWN1, "U1", "admin_tools_list_1f", {}),
        ),
        ("u_0_search", {}, None, RejectedToolCall("Unknown tool: u_0_search")),
        # A reply can go on under another configuration than it paused under.
        ("u_2_search", {}, "U1", RejectedToolCall("Unknown tool: u_2_search")),
        ("n_2_search", OFFERED, "U1", RejectedToolCall("Unknown tool: n_2_search")),
        # Any other tool has to be offered still.
        ("n_0_search", {}, "U1", RejectedToolCall("Unknown tool: n_0_search")),
        ("b_0_search", {}, "U1", RejectedToolCall("Unknown tool: b_0_search")),
        ("get_weather", {}, "U1", RejectedToolCall("Unknown tool: get_weather")),
        (
            "n_0_search",
            OFFERED,
            "U1",
            SharedServerCall(OPEN0, '["none", "open0", null]', "search", {}),
        ),
    ],
)
def test_route_tool_call_that_paused_before(
    name: str, tool_names: dict[str, str], user_id: str | None, expected: Route
):
    route = route_tool_call(
        name=name,
        arguments="{}",
        tool_names=tool_names,
        no_auth_servers=NO_AUTH_SERVERS,
        bearer_servers=BEARER_SERVERS,
        oauth_servers=OAUTH_SERVERS,
        tools_module_name="tools",
        user_id=user_id,
        env=ENV,
        paused_before=True,
    )

    assert route == expected


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        # Without its headers, which hold a token.
        (
            SharedServerCall(
                OPEN0, "p", "search", {"q": 1}, {"Authorization": "Bearer secret0"}
            ),
            (
                "SharedServerCall(server={'name': 'open0', "
                "'url': 'https://open0.example', 'upload_files': False}, "
                "partition='p', tool_name='search', arguments={'q': 1})"
            ),
        )
    ],
)
def test_the_repr_of_a_shared_server_call(call: SharedServerCall, expected: str):
    assert repr(call) == expected


# --- how a call ends ----------------------------------------------------------

IMAGE = FileOutput(name="a.png", data=b"a")
BLANK = FileOutput(name="b", data=b"")


def _request(url: str) -> dict:
    return {
        "inputRequests": {
            "k": {
                "method": "elicitation/create",
                "params": {"mode": "url", "url": url, "message": "Sign in"},
            }
        }
    }


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (("sunny", []), ToolAnswer("sunny", [])),
        (("日本\n", [IMAGE, BLANK]), ToolAnswer("日本\n", [IMAGE, BLANK])),
        (("", [IMAGE]), ToolAnswer("", [IMAGE])),
        (
            InputRequiredResult.model_validate(_request("https://a.example/")),
            PausedCall(
                tool_calls=(
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "n_0_delete", "arguments": "{}"},
                    },
                ),
                server_name="Tickets",
                result=_request("https://a.example/"),
                questions=(Question("k", "Sign in", url="https://a.example/"),),
                blocks=[
                    {
                        "type": "section",
                        "block_id": "elicitation.head",
                        "text": {"type": "mrkdwn", "text": "*Tickets* asks:"},
                    },
                    {
                        "type": "section",
                        "block_id": "message.0",
                        "text": {"type": "plain_text", "text": "Sign in"},
                    },
                    {
                        "type": "section",
                        "block_id": "url.0",
                        "text": {
                            "type": "mrkdwn",
                            "text": "<https://a.example/|https://a.example/>\n"
                            "Opens *a.example*",
                        },
                    },
                    {
                        "type": "actions",
                        "block_id": "elicitation.actions",
                        "elements": [
                            {
                                "type": "button",
                                "action_id": "collmbo_elicitation_accept",
                                "text": {"type": "plain_text", "text": "Approve"},
                                "value": "accept",
                                "style": "primary",
                            },
                            {
                                "type": "button",
                                "action_id": "collmbo_elicitation_decline",
                                "text": {"type": "plain_text", "text": "Reject"},
                                "value": "decline",
                                "style": "danger",
                            },
                            {
                                "type": "button",
                                "action_id": "collmbo_elicitation_cancel",
                                "text": {"type": "plain_text", "text": "Cancel"},
                                "value": "cancel",
                            },
                        ],
                    },
                ],
            ),
        ),
        # The model is told why the user was not asked.
        (
            InputRequiredResult.model_validate(_request("javascript:alert(1)")),
            ToolAnswer(
                content=(
                    "The tool asked for the user's input, which Collmbo did not ask "
                    "for: it asks to open a URL that is not a web address. "
                    "The tool did not run."
                ),
                not_asked=(
                    "Tickets's input: it asks to open a URL that is not a web address"
                ),
            ),
        ),
    ],
)
def test_answer_from_server(
    outcome: tuple[str, list[FileOutput]] | InputRequiredResult,
    expected: ToolAnswer | PausedCall,
):
    answer = answer_from_server(outcome, tool_call=CALL, server_name="Tickets")

    assert answer == expected


@pytest.mark.parametrize(
    ("reasons", "expected"),
    [
        (
            ["Unknown tool: a"],
            "The model kept calling tools it cannot use. Unknown tool: a",
        ),
        (
            ["Unknown tool: b", "no; tool", "Unknown tool: a"],
            (
                "The model kept calling tools it cannot use. "
                "Unknown tool: b; no; tool; Unknown tool: a"
            ),
        ),
    ],
)
def test_format_rejected_tool_calls(reasons: list[str], expected: str):
    assert format_rejected_tool_calls(reasons) == expected


ANSWERED = CallEnd(events=(), message={"role": "tool"})
REJECTED_A = CallEnd((), {"role": "tool"}, rejection="Unknown tool: a")
REJECTED_B = CallEnd((), {"role": "tool"}, rejection="Unknown tool: b")


@pytest.mark.parametrize(
    ("ends", "rejected_tool_rounds", "expected"),
    [
        ([ANSWERED], 0, ContinueReply(0)),
        # A clean round keeps the count, so a later rejection still ends the
        # reply.
        ([ANSWERED], 1, ContinueReply(1)),
        ([], 1, ContinueReply(1)),
        ([ANSWERED, REJECTED_A, REJECTED_B], 0, ContinueReply(1)),
        (
            [REJECTED_A],
            1,
            AbandonReply("The model kept calling tools it cannot use. Unknown tool: a"),
        ),
        (
            [REJECTED_B, ANSWERED, REJECTED_A],
            3,
            AbandonReply(
                "The model kept calling tools it cannot use. "
                "Unknown tool: b; Unknown tool: a"
            ),
        ),
    ],
)
def test_decide_after_tool_calls(
    ends: list[CallEnd],
    rejected_tool_rounds: int,
    expected: ContinueReply | AbandonReply,
):
    assert decide_after_tool_calls(ends, rejected_tool_rounds) == expected


CUSTOM = ChatCompletionMessageCustomToolCall.model_validate(
    {"id": "c9", "type": "custom", "custom": {"name": "note", "input": "hi"}}
)


@pytest.mark.parametrize(
    ("response_message", "expected"),
    [
        (Message(content="hi"), ([], [])),
        (Message(tool_calls=[CALL, NAMELESS]), ([CALL, NAMELESS], [])),
        (Message(tool_calls=[CUSTOM]), ([], [CUSTOM])),
        (Message(tool_calls=[CALL, CUSTOM, NAMELESS]), ([CALL, NAMELESS], [CUSTOM])),
    ],
)
def test_split_tool_calls(
    response_message: Message,
    expected: tuple[
        list[ChatCompletionMessageToolCall], list[ChatCompletionMessageCustomToolCall]
    ],
):
    assert split_tool_calls(response_message) == expected


@pytest.mark.parametrize(
    ("tool_call", "answer", "expected"),
    [
        (
            CALL,
            ToolAnswer("sunny"),
            CallEnd(
                [ToolResult(tool_use_id="c1", error=False)],
                {
                    "tool_call_id": "c1",
                    "role": "tool",
                    "name": "n_0_delete",
                    "content": "sunny",
                },
            ),
        ),
        # The files go first.
        (
            NAMELESS,
            ToolAnswer("", [IMAGE, BLANK]),
            CallEnd(
                [IMAGE, BLANK, ToolResult(tool_use_id="toolu_日本", error=False)],
                {
                    "tool_call_id": "toolu_日本",
                    "role": "tool",
                    "name": "",
                    "content": "",
                },
            ),
        ),
        # An error shows only when no tool was called.
        (
            CALL,
            ToolAnswer("Unknown tool: x", rejected=True),
            CallEnd(
                [ToolResult(tool_use_id="c1", error=True)],
                {
                    "tool_call_id": "c1",
                    "role": "tool",
                    "name": "n_0_delete",
                    "content": "Unknown tool: x",
                },
                rejection="Unknown tool: x",
            ),
        ),
    ],
)
def test_end_answered_call(
    tool_call: ChatCompletionMessageToolCall, answer: ToolAnswer, expected: CallEnd
):
    assert end_answered_call(tool_call, answer) == expected


QUESTION = Paused(text="May I?", blocks=[{"type": "divider"}], metadata={"a": 1})
NOT_KEPT = (
    "The tool asked for the user's input, which Collmbo did not ask for: "
    "the paused reply could not be kept. The tool did not run."
)


@pytest.mark.parametrize(
    ("tool_call", "paused", "expected"),
    [
        # Either someone is asked or the model is told, never both.
        (
            CALL,
            QUESTION,
            CallEnd((ToolResult(tool_use_id="c1", error=False), QUESTION), None),
        ),
        (
            CALL,
            None,
            CallEnd(
                (ToolResult(tool_use_id="c1", error=True),),
                {
                    "tool_call_id": "c1",
                    "role": "tool",
                    "name": "n_0_delete",
                    "content": NOT_KEPT,
                },
            ),
        ),
        (
            NAMELESS,
            None,
            CallEnd(
                (ToolResult(tool_use_id="toolu_日本", error=True),),
                {
                    "tool_call_id": "toolu_日本",
                    "role": "tool",
                    "name": "",
                    "content": NOT_KEPT,
                },
            ),
        ),
    ],
)
def test_end_paused_call(
    tool_call: ChatCompletionMessageToolCall, paused: Paused | None, expected: CallEnd
):
    assert end_paused_call(tool_call, paused) == expected
