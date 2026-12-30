from __future__ import annotations

import pytest
from mcp.types import Tool

from app.mcp.cache_logic import ToolListing
from app.mcp.config_logic import BearerServer, SharedServer
from app.mcp.shared_tools_logic import (
    LoadedTools,
    ServerKey,
    ServerToLoad,
    ServerWithoutToken,
    _is_due,
    list_loaded_tools,
    loaded_tools,
    no_tools_without_token,
    servers_to_load,
)


@pytest.mark.parametrize(
    ("loaded", "expected"),
    [
        # Never loaded.
        (None, True),
        (LoadedTools([], 99.5), True),
        (LoadedTools([], 100.0), True),
        (LoadedTools([], 100.5), False),
        # Whether there are tools changes nothing.
        (LoadedTools([{"type": "function"}], 100.0), True),
        (LoadedTools([{"type": "function"}], 100.5), False),
    ],
)
def test_is_due(loaded: LoadedTools | None, expected: bool):
    assert _is_due(loaded, 100.0) is expected


OPEN_0: SharedServer = {
    "name": "open 0",
    "url": "https://o0.example",
    "upload_files": False,
}
OPEN_1: SharedServer = {
    "name": "open 1",
    "url": "https://o1.example",
    "upload_files": True,
}
KEYED_0: BearerServer = {
    "name": "keyed 0",
    "url": "https://k0.example",
    "upload_files": True,
    "token_env": "TOKEN_0",
}
KEYED_1: BearerServer = {
    "name": "keyed 1",
    "url": "https://k1.example",
    "upload_files": False,
    "token_env": "TOKEN_1",
}
LOAD_OPEN_0 = ServerToLoad(("none", 0), OPEN_0, '["none", "open 0", null]')
LOAD_OPEN_1 = ServerToLoad(("none", 1), OPEN_1, '["none", "open 1", null]')
LOAD_KEYED_0 = ServerToLoad(
    ("bearer", 0),
    KEYED_0,
    '["bearer", "keyed 0", null]',
    {"Authorization": "Bearer s0"},
)
LOAD_KEYED_1 = ServerToLoad(
    ("bearer", 1),
    KEYED_1,
    '["bearer", "keyed 1", null]',
    {"Authorization": "Bearer s1"},
)
ENV = {"OTHER": "x", "TOKEN_0": "s0", "TOKEN_1": "s1"}
STALE = LoadedTools([], 100.0)
FRESH = LoadedTools([], 100.5)


@pytest.mark.parametrize(
    ("no_auth_servers", "bearer_servers", "loaded", "env", "expected"),
    [
        # Nothing is loaded yet. Each keyed server has its own token.
        (
            [OPEN_0, OPEN_1],
            [KEYED_0, KEYED_1],
            {},
            ENV,
            [LOAD_OPEN_0, LOAD_OPEN_1, LOAD_KEYED_0, LOAD_KEYED_1],
        ),
        # Only those gone stale, or never loaded.
        (
            [OPEN_0, OPEN_1],
            [KEYED_0, KEYED_1],
            {("none", 0): FRESH, ("none", 1): STALE, ("bearer", 0): FRESH},
            ENV,
            [LOAD_OPEN_1, LOAD_KEYED_1],
        ),
        # What is loaded of one kind says nothing of the other.
        ([OPEN_0], [KEYED_0], {("none", 0): FRESH}, ENV, [LOAD_KEYED_0]),
        ([OPEN_0], [KEYED_0], {("bearer", 0): FRESH}, ENV, [LOAD_OPEN_0]),
        # A token unset, or empty.
        (
            [],
            [KEYED_0, KEYED_1],
            {},
            {"OTHER": "x", "TOKEN_1": ""},
            [
                ServerWithoutToken(("bearer", 0), KEYED_0),
                ServerWithoutToken(("bearer", 1), KEYED_1),
            ],
        ),
        (
            [],
            [KEYED_0, KEYED_1],
            {},
            {"TOKEN_1": "s1"},
            [ServerWithoutToken(("bearer", 0), KEYED_0), LOAD_KEYED_1],
        ),
        # A server without its token is not due either until its time comes.
        ([], [KEYED_0], {("bearer", 0): FRESH}, {}, []),
        ([], [], {}, ENV, []),
    ],
)
def test_servers_to_load(
    no_auth_servers: list[SharedServer],
    bearer_servers: list[BearerServer],
    loaded: dict[ServerKey, LoadedTools],
    env: dict[str, str],
    expected: list[ServerToLoad | ServerWithoutToken],
):
    due = servers_to_load(
        no_auth_servers=no_auth_servers,
        bearer_servers=bearer_servers,
        loaded=loaded,
        now=100.0,
        env=env,
    )

    assert due == expected


@pytest.mark.parametrize(
    ("due", "expected"),
    [
        # The token is not shown.
        (
            ServerToLoad(("bearer", 0), OPEN_0, "p", {"Authorization": "Bearer s0"}),
            (
                "ServerToLoad(key=('bearer', 0), server={'name': 'open 0', "
                "'url': 'https://o0.example', 'upload_files': False}, partition='p')"
            ),
        ),
    ],
)
def test_server_to_load_repr(due: ServerToLoad, expected: str):
    assert repr(due) == expected


@pytest.mark.parametrize(
    ("loaded", "expected"),
    [
        # In configuration order, however they were loaded. Ten comes after
        # two, though not as text.
        (
            {
                ("bearer", 1): LoadedTools([{"n": "k1"}], 0.0),
                ("none", 10): LoadedTools([{"n": "o10 b"}, {"n": "o10 a"}], 0.0),
                ("bearer", 0): LoadedTools([{"n": "k0"}], 0.0),
                ("none", 2): LoadedTools([{"n": "o2"}], 0.0),
                ("none", 0): LoadedTools([], 0.0),
            },
            [{"n": "o2"}, {"n": "o10 b"}, {"n": "o10 a"}, {"n": "k0"}, {"n": "k1"}],
        ),
        # Any other kind comes last.
        (
            {
                ("", 0): LoadedTools([{"n": "other"}], 0.0),
                ("bearer", 1): LoadedTools([{"n": "k1"}], 0.0),
                ("none", 0): LoadedTools([{"n": "o0"}], 0.0),
            },
            [{"n": "o0"}, {"n": "k1"}, {"n": "other"}],
        ),
        ({("none", 0): LoadedTools([], 0.0)}, []),
        ({}, []),
    ],
)
def test_list_loaded_tools(loaded: dict[ServerKey, LoadedTools], expected: list[dict]):
    assert list_loaded_tools(loaded) == expected


RUN = Tool(name="run", description="Run", input_schema={})
FIND = Tool(name="find", description="Find", input_schema={})


def _classic(name: str, description: str) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": {}},
        },
    }


@pytest.mark.parametrize(
    ("key", "listing", "expected"),
    [
        (
            ("none", 2),
            ToolListing([RUN, FIND], 3600),
            LoadedTools(
                [_classic("n_2_run", "Run"), _classic("n_2_find", "Find")], 3700.0
            ),
        ),
        (
            ("bearer", 0),
            ToolListing([RUN], 60),
            LoadedTools([_classic("b_0_run", "Run")], 160.0),
        ),
        (("bearer", 0), ToolListing([], 60), LoadedTools([], 160.0)),
        # Not listed: asked again at the next check.
        (("none", 2), RuntimeError("down"), LoadedTools([], 160.0)),
        (("bearer", 0), TimeoutError(), LoadedTools([], 160.0)),
    ],
)
def test_loaded_tools(
    key: ServerKey, listing: ToolListing | Exception, expected: LoadedTools
):
    assert loaded_tools(key, listing, now=100.0) == expected


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (0.0, LoadedTools([], 3600.0)),
        (100.5, LoadedTools([], 3700.5)),
    ],
)
def test_no_tools_without_token(now: float, expected: LoadedTools):
    assert no_tools_without_token(now) == expected
