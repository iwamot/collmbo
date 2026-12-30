from __future__ import annotations

from copy import deepcopy
from itertools import permutations, product

from mcp.types import Tool

from app.mcp.cache_logic import (
    SHORTEST_LISTING_SECONDS,
    UNHINTED_LISTING_SECONDS,
    ToolListing,
)
from app.mcp.config_logic import BearerServer, SharedServer
from app.mcp.shared_tools_logic import (
    LoadedTools,
    ServerKey,
    ServerToLoad,
    ServerWithoutToken,
    _is_due,
    list_loaded_tools,
    loaded_tools,
    servers_to_load,
)
from app.mcp.tools_logic import transform_mcp_listing_to_classic_tools

NOW = 100.0
# When a server's tools are due, if they were loaded, and whether that is now.
DUES: list[tuple[float | None, bool]] = [
    (None, True),
    (99.5, True),
    (100.0, True),
    (100.5, False),
]


def _no_auth(index: int) -> SharedServer:
    return {
        "name": f"open {index}",
        "url": f"https://o{index}.example",
        "upload_files": False,
    }


def _bearer(index: int) -> BearerServer:
    return {
        "name": f"keyed {index}",
        "url": f"https://k{index}.example",
        "upload_files": True,
        "token_env": f"TOKEN_{index}",
    }


def test_tools_are_due_once_their_time_has_come_or_when_never_loaded():
    for due_at, due in DUES:
        for tools in ([], [{"type": "function"}]):
            loaded = None if due_at is None else LoadedTools(tools, due_at)
            assert _is_due(loaded, NOW) is due, due_at


def test_the_servers_due_are_loaded_in_order_with_their_own_token():
    for no_auth, bearer in product(
        [picked for size in range(3) for picked in product(DUES, repeat=size)],
        [
            picked
            for size in range(3)
            for picked in product(product(DUES, [None, "", "s"]), repeat=size)
        ],
    ):
        loaded: dict[ServerKey, LoadedTools] = {}
        env: dict[str, str] = {"OTHER": "x"}
        expected: list[ServerToLoad | ServerWithoutToken] = []
        for i, (due_at, due) in enumerate(no_auth):
            if due_at is not None:
                loaded["none", i] = LoadedTools([], due_at)
            if due:
                expected.append(ServerToLoad(("none", i), _no_auth(i)))
        for i, ((due_at, due), token) in enumerate(bearer):
            if due_at is not None:
                loaded["bearer", i] = LoadedTools([], due_at)
            if token is not None:
                env[f"TOKEN_{i}"] = f"{token}{i}" if token else ""
            if due and token:
                headers = {"Authorization": f"Bearer {token}{i}"}
                expected.append(ServerToLoad(("bearer", i), _bearer(i), headers))
            elif due:
                expected.append(ServerWithoutToken(("bearer", i), _bearer(i)))
        given = deepcopy((loaded, env))
        assert (
            servers_to_load(
                no_auth_servers=[_no_auth(i) for i in range(len(no_auth))],
                bearer_servers=[_bearer(i) for i in range(len(bearer))],
                loaded=loaded,
                now=NOW,
                env=env,
            )
            == expected
        )
        assert (loaded, env) == given


def test_a_token_is_not_shown_with_the_server():
    for token in ("s-1", "日本"):
        due = ServerToLoad(("bearer", 0), _bearer(0), {"Authorization": token})
        assert token not in repr(due)


def test_the_tools_are_listed_in_configuration_order_however_they_were_loaded():
    # Ten comes after two, though not as text.
    keys: list[ServerKey] = [("none", 0), ("none", 2), ("none", 10), ("bearer", 0)]
    for size in range(5):
        for order in permutations([*keys, ("bearer", 1)], size):
            loaded = {
                key: LoadedTools(
                    # Some servers give one tool, some two, and some none.
                    [{"of": key, "n": n} for n in range((key[1] + 1) % 3)],
                    NOW,
                )
                for key in order
            }
            given = deepcopy(loaded)
            tools = list_loaded_tools(loaded)
            assert tools == [
                tool
                for key in [*keys, ("bearer", 1)]
                if key in loaded
                for tool in loaded[key].tools
            ]
            assert loaded == given


def test_a_server_gives_its_tools_until_they_go_stale_or_none_for_a_while():
    dues: list[ServerToLoad | ServerWithoutToken] = [
        ServerToLoad(("none", 2), _no_auth(2)),
        ServerToLoad(("bearer", 0), _bearer(0), {"Authorization": "Bearer s"}),
        ServerWithoutToken(("bearer", 1), _bearer(1)),
    ]
    tools = [Tool(name=name, input_schema={}) for name in ("run", "find")]
    for due, size, lifetime in product(dues, [None, 0, 1, 2], [30, 3600]):
        listing = None if size is None else ToolListing(tools[:size], lifetime)
        loaded = loaded_tools(due, listing, now=NOW)
        if isinstance(due, ServerWithoutToken):
            # Its token does not come while Collmbo runs.
            assert loaded == LoadedTools([], NOW + UNHINTED_LISTING_SECONDS)
        elif size is None:
            assert loaded == LoadedTools([], NOW + SHORTEST_LISTING_SECONDS)
        else:
            assert loaded.due_at == NOW + lifetime
            assert loaded.tools == transform_mcp_listing_to_classic_tools(
                mcp_specs=tools[:size], auth_type=due.key[0], server_index=due.key[1]
            )
