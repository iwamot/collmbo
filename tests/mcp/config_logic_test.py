"""
Tests for the MCP configuration logic module.
"""

from copy import deepcopy
from itertools import product

from app.mcp.config_logic import (
    DEFAULT_AGENTCORE_REGION,
    DEFAULT_AUTH_SESSION_DURATION_MINUTES,
    DEFAULT_WORKLOAD_NAME,
    BearerServer,
    build_bearer_headers,
    get_bearer_servers_from_config,
    get_no_auth_servers_from_config,
    get_oauth_server_from_config,
    get_oauth_server_index_from_config,
    get_oauth_servers_from_config,
    normalize_mcp_config,
)

ABSENT = object()
# Values a config may give upload_files: only true itself turns it on.
UPLOAD_FILES = [ABSENT, True, False, "true", 1]


def _with(server: dict, key: str, value: object) -> dict:
    return server if value is ABSENT else {**server, key: value}


# Each way a config may write a server, beside the kind it is.
VARIANTS: list[tuple[str, dict]] = [
    *(
        ("none", _with({"auth_type": "none"}, "upload_files", upload))
        for upload in UPLOAD_FILES
    ),
    *(
        (
            "bearer",
            _with(
                _with({"auth_type": "bearer"}, "token_env", token_env),
                "upload_files",
                upload,
            ),
        )
        for token_env, upload in product([ABSENT, "", "TOKEN"], [ABSENT, True, 1])
    ),
    (
        "user_federation",
        {"auth_type": "user_federation", "agentcore_provider": "github"},
    ),
    # Not a kind Collmbo knows: no getter returns these.
    ("other", {}),
    ("other", {"auth_type": ""}),
    ("other", {"auth_type": "USER_FEDERATION"}),
    ("other", {"auth_type": "None"}),
    ("other", {"auth_type": "oauth"}),
    ("other", {"auth_type": "user_federation_v2"}),
]
# Names repeat, so that a lookup by name meets more than one server.
NAMES = ["A", "B", "A"]


def _configs():
    """Every config of up to three servers, with each server's kind."""
    yield {}, []
    for size in range(len(NAMES) + 1):
        for picked in product(VARIANTS, repeat=size):
            servers = [
                {"name": name, "url": f"https://{i}.example.com", **server}
                for i, (name, (_, server)) in enumerate(zip(NAMES, picked))
            ]
            kinds = [kind for kind, _ in picked]
            yield {"servers": servers}, kinds


def _shared(server: dict) -> dict:
    return {
        "name": server["name"],
        "url": server["url"],
        "upload_files": server.get("upload_files", False) is True,
    }


def test_each_getter_returns_the_servers_of_its_kind_in_config_order():
    for config, kinds in _configs():
        given = deepcopy(config)
        servers = config.get("servers", [])
        of = {
            kind: [s for s, k in zip(servers, kinds, strict=True) if k == kind]
            for kind in ("none", "bearer", "user_federation")
        }
        assert get_oauth_servers_from_config(config) == of["user_federation"]
        assert get_no_auth_servers_from_config(config) == [
            _shared(s) for s in of["none"]
        ]
        assert get_bearer_servers_from_config(config) == [
            {**_shared(s), "token_env": s.get("token_env", "")} for s in of["bearer"]
        ]
        assert config == given, config


def test_a_per_user_server_is_found_by_its_place_and_by_its_name():
    for config, kinds in _configs():
        oauth = [
            s
            for s, k in zip(config.get("servers", []), kinds, strict=True)
            if k == "user_federation"
        ]
        for index in range(-2, len(oauth) + 2):
            expected = oauth[index] if 0 <= index < len(oauth) else {}
            assert get_oauth_server_from_config(config, index) == expected
        for name in ["A", "B", "C"]:
            found = get_oauth_server_index_from_config(config, name)
            places = [i for i, s in enumerate(oauth) if s["name"] == name]
            # The first of the per-user servers with that name.
            assert found == (places[0] if places else None), (config, name)


def test_a_bearer_header_needs_a_named_variable_that_holds_a_token():
    # The variable a server names, and what the environment holds in it.
    for named, held in product(["", "MCP_TOKEN"], [ABSENT, "", "s-1"]):
        server: BearerServer = {
            "name": "S",
            "url": "https://example.com",
            "token_env": named,
            "upload_files": False,
        }
        env: dict[str, str] = {"OTHER": "x"}
        if isinstance(held, str):
            env["MCP_TOKEN"] = held
        resolves = named != "" and held not in (ABSENT, "")
        expected = {"Authorization": f"Bearer {held}"} if resolves else None
        assert build_bearer_headers(server, env) == expected, (named, held)


def test_a_normalized_config_keeps_what_it_gives_and_fills_in_the_rest():
    defaults = {
        "servers": [],
        "auth_session_duration_minutes": DEFAULT_AUTH_SESSION_DURATION_MINUTES,
        "workload_name": DEFAULT_WORKLOAD_NAME,
        "agentcore_region": DEFAULT_AGENTCORE_REGION,
        "oauth_callback_url": "",
    }
    given = {
        "servers": [{"name": "Test Server", "auth_type": "none"}],
        "auth_session_duration_minutes": 5,
        "workload_name": "Mine",
        "agentcore_region": "ap-northeast-1",
        "oauth_callback_url": "https://example.com/callback",
    }
    assert normalize_mcp_config(None) == defaults
    for kept in product([False, True], repeat=len(given)):
        raw = {key: given[key] for key, keep in zip(given, kept) if keep}
        # A key the config does not know is dropped.
        raw["other_key"] = "value"
        expected = {
            key: given[key] if keep else defaults[key] for key, keep in zip(given, kept)
        }
        assert normalize_mcp_config(raw) == expected, raw
    assert (DEFAULT_AUTH_SESSION_DURATION_MINUTES, DEFAULT_WORKLOAD_NAME) == (
        30,
        "Collmbo",
    )
    assert DEFAULT_AGENTCORE_REGION == "us-west-2"
