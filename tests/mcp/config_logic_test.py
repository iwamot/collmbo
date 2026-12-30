"""
Tests for the MCP configuration logic module.
"""

from datetime import date, datetime

import pytest

from app.mcp.config_logic import (
    BearerServer,
    OAuthServer,
    _shared_server,
    agentcore_provider,
    build_bearer_headers,
    header_text,
    headers_of,
    oauth_server_at,
    oauth_server_place,
    read_config,
    scopes_of,
    server_problem,
    session_minutes,
    text_of,
    uploads_files,
)

# What a configuration that gives nothing reads as.
NOTHING = {
    "no_auth_servers": [],
    "bearer_servers": [],
    "oauth_servers": [],
    "auth_session_duration_minutes": 30,
    "workload_name": "Collmbo",
    "agentcore_region": "us-west-2",
    "oauth_callback_url": "",
    "problems": [],
}
OPEN = {"name": "Open", "url": "https://open.example", "auth_type": "none"}
OPEN_READ = {"name": "Open", "url": "https://open.example", "upload_files": False}
KEYED = {"name": "Keyed", "url": "https://keyed.example", "auth_type": "bearer"}
KEYED_READ = {
    "name": "Keyed",
    "url": "https://keyed.example",
    "upload_files": False,
    "token_env": "",
}
SIGNED = {
    "name": "Signed",
    "url": "https://signed.example",
    "auth_type": "user_federation",
}
SIGNED_READ = {
    "name": "Signed",
    "url": "https://signed.example",
    "upload_files": False,
    "agentcore_provider": "",
    "scopes": [],
    "additional_headers": {},
}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Without a file, and with one that holds nothing of use.
        (None, NOTHING),
        ({}, NOTHING),
        ({"other_key": "value"}, NOTHING),
        ({"servers": []}, NOTHING),
        # YAML reads a key written without a value as None.
        (
            {
                "servers": None,
                "auth_session_duration_minutes": None,
                "workload_name": None,
                "agentcore_region": None,
                "oauth_callback_url": None,
            },
            NOTHING,
        ),
        (
            {
                "auth_session_duration_minutes": 5,
                "workload_name": "Mine",
                "agentcore_region": "ap-northeast-1",
                "oauth_callback_url": "https://example.com/callback",
            },
            {
                **NOTHING,
                "auth_session_duration_minutes": 5,
                "workload_name": "Mine",
                "agentcore_region": "ap-northeast-1",
                "oauth_callback_url": "https://example.com/callback",
            },
        ),
        # Each is read whatever becomes of the others.
        (
            {"workload_name": "Mine", "agentcore_region": None},
            {**NOTHING, "workload_name": "Mine"},
        ),
        # The servers are given by kind, each kind in the order written, and
        # names may repeat.
        (
            {
                "servers": [
                    SIGNED,
                    KEYED,
                    OPEN,
                    {**KEYED, "url": "https://2.example", "token_env": "TOKEN"},
                    {**OPEN, "url": "https://3.example", "upload_files": True},
                    {
                        **SIGNED,
                        "url": "https://4.example",
                        "upload_files": True,
                        "agentcore_provider": "github",
                        "scopes": ["repo"],
                        "additional_headers": {"Version": date(2022, 6, 28)},
                    },
                ]
            },
            {
                **NOTHING,
                "no_auth_servers": [
                    OPEN_READ,
                    {
                        "name": "Open",
                        "url": "https://3.example",
                        "upload_files": True,
                    },
                ],
                "bearer_servers": [
                    KEYED_READ,
                    {
                        "name": "Keyed",
                        "url": "https://2.example",
                        "upload_files": False,
                        "token_env": "TOKEN",
                    },
                ],
                "oauth_servers": [
                    SIGNED_READ,
                    {
                        "name": "Signed",
                        "url": "https://4.example",
                        "upload_files": True,
                        "agentcore_provider": "github",
                        "scopes": ["repo"],
                        "additional_headers": {"Version": "2022-06-28"},
                    },
                ],
            },
        ),
        # One that cannot be used is told of by its place, and the rest still
        # are used.
        (
            {"servers": ["x", OPEN, {**OPEN, "auth_type": "oauth"}, KEYED, {}]},
            {
                **NOTHING,
                "no_auth_servers": [OPEN_READ],
                "bearer_servers": [KEYED_READ],
                "problems": [
                    "Server 1 is left out: it is not a mapping",
                    (
                        "Server 3 is left out: "
                        "its auth_type is not none, bearer or user_federation"
                    ),
                    "Server 5 is left out: it has no name",
                ],
            },
        ),
        (
            {"servers": "x", "auth_session_duration_minutes": "30"},
            {
                **NOTHING,
                "problems": [
                    "servers is no list",
                    (
                        "auth_session_duration_minutes is not a whole number above "
                        "zero, so it is 30"
                    ),
                ],
            },
        ),
    ],
)
def test_read_config(raw: object, expected: dict):
    assert read_config(raw) == expected


NO_MAPPING = {**NOTHING, "problems": ["It is not a mapping"]}
NO_LIST = {**NOTHING, "problems": ["servers is no list"]}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (True, NO_MAPPING),
        (1, NO_MAPPING),
        (1.5, NO_MAPPING),
        ("x", NO_MAPPING),
        ([], NO_MAPPING),
        (["x"], NO_MAPPING),
        (date(2026, 1, 2), NO_MAPPING),
        ({"servers": True}, NO_LIST),
        ({"servers": 1}, NO_LIST),
        ({"servers": {}}, NO_LIST),
        ({"servers": {"a": 1}}, NO_LIST),
        ({"servers": date(2026, 1, 2)}, NO_LIST),
    ],
)
def test_read_config_of_another_form(raw: object, expected: dict):
    assert read_config(raw) == expected


NO_KIND = "its auth_type is not none, bearer or user_federation"


@pytest.mark.parametrize(
    ("server", "expected"),
    [
        (OPEN, None),
        (KEYED, None),
        (SIGNED, None),
        ({"url": "https://a.example", "auth_type": "none"}, "it has no name"),
        ({**OPEN, "name": ""}, "it has no name"),
        ({**OPEN, "name": None}, "it has no name"),
        # YAML reads these as something else than a text.
        ({**OPEN, "name": True}, "it has no name"),
        ({**OPEN, "name": 1}, "it has no name"),
        ({**OPEN, "name": date(2026, 1, 2)}, "it has no name"),
        ({**OPEN, "name": ["x"]}, "it has no name"),
        ({"name": "A", "auth_type": "none"}, "it has no url"),
        ({**OPEN, "url": ""}, "it has no url"),
        ({**OPEN, "url": None}, "it has no url"),
        ({**OPEN, "url": 1.5}, "it has no url"),
        ({**OPEN, "url": {"a": 1}}, "it has no url"),
        ({"name": "A", "url": "https://a.example"}, NO_KIND),
        ({**OPEN, "auth_type": ""}, NO_KIND),
        ({**OPEN, "auth_type": None}, NO_KIND),
        ({**OPEN, "auth_type": "None"}, NO_KIND),
        ({**OPEN, "auth_type": "USER_FEDERATION"}, NO_KIND),
        ({**OPEN, "auth_type": "user_federation_v2"}, NO_KIND),
        ({**OPEN, "auth_type": "oauth"}, NO_KIND),
        ({**OPEN, "auth_type": 1}, NO_KIND),
        ({**OPEN, "auth_type": []}, NO_KIND),
        ({**OPEN, "auth_type": {}}, NO_KIND),
        ({}, "it has no name"),
        (None, "it is not a mapping"),
        (True, "it is not a mapping"),
        (1, "it is not a mapping"),
        (1.5, "it is not a mapping"),
        ("x", "it is not a mapping"),
        (["x"], "it is not a mapping"),
        (date(2026, 1, 2), "it is not a mapping"),
    ],
)
def test_server_problem(server: object, expected: str | None):
    assert server_problem(server) == expected


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({"auth_session_duration_minutes": 1}, 1),
        ({"auth_session_duration_minutes": 5}, 5),
        ({"auth_session_duration_minutes": 10**6}, 10**6),
        ({}, 30),
        ({"auth_session_duration_minutes": None}, 30),
        ({"auth_session_duration_minutes": 0}, None),
        ({"auth_session_duration_minutes": -5}, None),
        # What Python counts as a number, or as 1.
        ({"auth_session_duration_minutes": True}, None),
        ({"auth_session_duration_minutes": False}, None),
        ({"auth_session_duration_minutes": 1.0}, None),
        ({"auth_session_duration_minutes": 1.5}, None),
        ({"auth_session_duration_minutes": "5"}, None),
        ({"auth_session_duration_minutes": []}, None),
        ({"auth_session_duration_minutes": [30]}, None),
        ({"auth_session_duration_minutes": {}}, None),
    ],
)
def test_session_minutes(config: dict, expected: int | None):
    assert session_minutes(config) == expected


@pytest.mark.parametrize(
    ("keys", "expected"),
    [
        ({"key": "x"}, "x"),
        ({"key": " "}, " "),
        ({"key": "日本"}, "日本"),
        ({}, "d"),
        ({"key": ""}, "d"),
        ({"key": None}, "d"),
        ({"key": True}, "d"),
        ({"key": 1}, "d"),
        ({"key": 1.5}, "d"),
        ({"key": ["x"]}, "d"),
        ({"key": {"a": 1}}, "d"),
        ({"key": date(2026, 1, 2)}, "d"),
    ],
)
def test_text_of(keys: dict, expected: str):
    assert text_of(keys, "key", "d") == expected


@pytest.mark.parametrize(
    ("keys", "expected"), [({"key": "x"}, "x"), ({}, ""), ({"key": 1}, "")]
)
def test_text_of_without_default(keys: dict, expected: str):
    assert text_of(keys, "key") == expected


@pytest.mark.parametrize(
    ("server", "expected"),
    [
        (
            {"additional_headers": {"A": "2022-06-28", "B": "日本", "C": ""}},
            {"A": "2022-06-28", "B": "日本", "C": ""},
        ),
        # YAML reads a date and a number unless they are quoted.
        (
            {
                "additional_headers": {
                    "A": date(2022, 6, 28),
                    "B": datetime(2022, 6, 28, 1, 2),
                    "C": 2,
                    "D": 1.5,
                }
            },
            {"A": "2022-06-28", "B": "2022-06-28 01:02:00", "C": "2", "D": "1.5"},
        ),
        # What no header can hold is left out, and the rest is kept.
        (
            {
                "additional_headers": {
                    "A": None,
                    "B": True,
                    "C": ["x"],
                    "D": {},
                    1: "x",
                    "E": "e",
                }
            },
            {"E": "e"},
        ),
        ({}, {}),
        ({"additional_headers": None}, {}),
        ({"additional_headers": True}, {}),
        ({"additional_headers": 1}, {}),
        ({"additional_headers": "x"}, {}),
        ({"additional_headers": ["x"]}, {}),
        ({"additional_headers": {}}, {}),
        ({"additional_headers": date(2026, 1, 2)}, {}),
    ],
)
def test_headers_of(server: dict, expected: dict[str, str]):
    assert headers_of(server) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("x", "x"),
        ("", ""),
        (2, "2"),
        (1.5, "1.5"),
        (date(2022, 6, 28), "2022-06-28"),
        (datetime(2022, 6, 28, 1, 2), "2022-06-28 01:02:00"),
        pytest.param(10**5000, None, id="more digits than Python writes"),
        (True, None),
        (None, None),
        (["x"], None),
        ({}, None),
    ],
)
def test_header_text(value: object, expected: str | None):
    assert header_text(value) == expected


@pytest.mark.parametrize(
    ("server", "expected"),
    [
        ({"upload_files": True}, True),
        ({"upload_files": False}, False),
        ({}, False),
        # Only true itself.
        ({"upload_files": "true"}, False),
        ({"upload_files": 1}, False),
        ({"upload_files": None}, False),
        ({"upload_files": []}, False),
        ({"upload_files": {}}, False),
    ],
)
def test_uploads_files(server: dict, expected: bool):
    assert uploads_files(server) is expected


@pytest.mark.parametrize(
    ("server", "expected"),
    [
        ({"scopes": ["repo", "read:user"]}, ["repo", "read:user"]),
        ({"scopes": ["b", "a", "b"]}, ["b", "a", "b"]),
        ({"scopes": ["repo", None, 1, {}, "x"]}, ["repo", "x"]),
        ({"scopes": []}, []),
        ({}, []),
        ({"scopes": None}, []),
        ({"scopes": "repo"}, []),
        ({"scopes": 1}, []),
        ({"scopes": {"repo": 1}}, []),
    ],
)
def test_scopes_of(server: dict, expected: list[str]):
    assert scopes_of(server) == expected


@pytest.mark.parametrize(
    ("server", "expected"),
    [
        (
            {"name": "日本", "url": "https://a.example/mcp", "upload_files": True},
            {"name": "日本", "url": "https://a.example/mcp", "upload_files": True},
        ),
        # The keys of one kind of server are not every kind's.
        (
            KEYED,
            {"name": "Keyed", "url": "https://keyed.example", "upload_files": False},
        ),
        ({}, {"name": "", "url": "", "upload_files": False}),
        (
            {"name": None, "url": {}, "upload_files": 1},
            {"name": "", "url": "", "upload_files": False},
        ),
        (
            {"name": ["docs"], "url": None, "upload_files": "true"},
            {"name": "", "url": "", "upload_files": False},
        ),
    ],
)
def test_shared_server(server: dict, expected: dict):
    assert _shared_server(server) == expected


def _oauth(name: str, provider: str) -> OAuthServer:
    return {
        "name": name,
        "url": "https://a.example",
        "upload_files": False,
        "agentcore_provider": provider,
        "scopes": ["repo"],
        "additional_headers": {},
    }


OAUTH = [_oauth("A", "github"), _oauth("日本", ""), _oauth("A", "x")]


@pytest.mark.parametrize(
    ("server", "expected"),
    [
        (_oauth("A", "github"), "'github'"),
        (
            _oauth("日本", ""),
            "ValueError('Invalid AgentCore provider for server: 日本')",
        ),
    ],
)
def test_agentcore_provider(server: OAuthServer, expected: str):
    assert repr(agentcore_provider(server)) == expected


@pytest.mark.parametrize(
    ("index", "expected"), [(0, OAUTH[0]), (1, OAUTH[1]), (2, OAUTH[2])]
)
def test_oauth_server_at(index: int, expected: OAuthServer):
    assert oauth_server_at(OAUTH, index) == expected


@pytest.mark.parametrize(
    ("servers", "index", "expected"),
    [
        (OAUTH, 3, "ValueError('There is no MCP server to sign in to at 3')"),
        # A negative place is not counted from the end.
        (OAUTH, -1, "ValueError('There is no MCP server to sign in to at -1')"),
        ([], 0, "ValueError('There is no MCP server to sign in to at 0')"),
    ],
)
def test_oauth_server_at_no_place(
    servers: list[OAuthServer], index: int, expected: str
):
    assert repr(oauth_server_at(servers, index)) == expected


@pytest.mark.parametrize(
    ("servers", "name", "expected"),
    [
        # The first of that name.
        (OAUTH, "A", 0),
        (OAUTH, "日本", 1),
        (OAUTH, "a", None),
        (OAUTH, "", None),
        ([], "A", None),
    ],
)
def test_oauth_server_place(
    servers: list[OAuthServer], name: str, expected: int | None
):
    assert oauth_server_place(servers, name) == expected


def _bearer(token_env: str) -> BearerServer:
    return {
        "name": "S",
        "url": "https://example.com",
        "token_env": token_env,
        "upload_files": False,
    }


@pytest.mark.parametrize(
    ("server", "env", "expected"),
    [
        (
            _bearer("MCP_TOKEN"),
            {"OTHER": "x", "MCP_TOKEN": "s-1"},
            {"Authorization": "Bearer s-1"},
        ),
        # The variable is unset, or empty.
        (_bearer("MCP_TOKEN"), {"OTHER": "x"}, None),
        (_bearer("MCP_TOKEN"), {"MCP_TOKEN": ""}, None),
        # The server names no variable.
        (_bearer(""), {"MCP_TOKEN": "s-1"}, None),
        (_bearer(""), {"": "s-1"}, None),
    ],
)
def test_build_bearer_headers(
    server: BearerServer, env: dict[str, str], expected: dict[str, str] | None
):
    assert build_bearer_headers(server, env) == expected
