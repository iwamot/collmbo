"""
Tests for the MCP configuration logic module.
"""

from copy import deepcopy
from itertools import product

import pytest

from app.mcp.config_logic import (
    DEFAULT_AGENTCORE_REGION,
    DEFAULT_AUTH_SESSION_DURATION_MINUTES,
    DEFAULT_WORKLOAD_NAME,
    BearerServer,
    _with_values,
    agentcore_provider,
    build_bearer_headers,
    get_bearer_servers_from_config,
    get_no_auth_servers_from_config,
    get_oauth_server_from_config,
    get_oauth_server_index_from_config,
    get_oauth_servers_from_config,
    normalize_mcp_config,
    uploads_files,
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


def _of_kind(config: dict, kinds: list[str], wanted: str) -> list[dict]:
    servers = zip(config.get("servers", []), kinds, strict=True)
    return [server for server, kind in servers if kind == wanted]


def test_the_servers_a_person_signs_in_to_are_given_as_written_in_order():
    for config, kinds in _configs():
        given = deepcopy(config)
        assert get_oauth_servers_from_config(config) == _of_kind(
            config, kinds, "user_federation"
        )
        assert config == given


def test_the_servers_without_auth_are_given_in_order():
    for config, kinds in _configs():
        given = deepcopy(config)
        assert get_no_auth_servers_from_config(config) == [
            _shared(server) for server in _of_kind(config, kinds, "none")
        ]
        assert config == given


def test_the_servers_with_a_token_are_given_in_order_with_its_variable():
    for config, kinds in _configs():
        given = deepcopy(config)
        assert get_bearer_servers_from_config(config) == [
            {**_shared(server), "token_env": server.get("token_env", "")}
            for server in _of_kind(config, kinds, "bearer")
        ]
        assert config == given


def test_a_per_user_server_is_found_by_its_place():
    for config, kinds in _configs():
        oauth = _of_kind(config, kinds, "user_federation")
        for index in range(-2, len(oauth) + 2):
            expected = oauth[index] if 0 <= index < len(oauth) else {}
            assert get_oauth_server_from_config(config, index) == expected


def test_a_name_finds_the_first_per_user_server_that_has_it():
    for config, kinds in _configs():
        oauth = _of_kind(config, kinds, "user_federation")
        for name in ["A", "B", "C"]:
            found = get_oauth_server_index_from_config(config, name)
            places = [i for i, server in enumerate(oauth) if server["name"] == name]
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
    # YAML reads a key written without a value as None.
    for written in product(["left out", "no value", "value"], repeat=len(given)):
        raw = {
            key: given[key] if how == "value" else None
            for key, how in zip(given, written, strict=True)
            if how != "left out"
        }
        # A key the config does not know is dropped.
        raw["other_key"] = "value"
        before = deepcopy(raw)
        expected = {
            key: given[key] if how == "value" else defaults[key]
            for key, how in zip(given, written, strict=True)
        }
        assert normalize_mcp_config(raw) == expected, raw
        assert raw == before
    assert (DEFAULT_AUTH_SESSION_DURATION_MINUTES, DEFAULT_WORKLOAD_NAME) == (
        30,
        "Collmbo",
    )
    assert DEFAULT_AGENTCORE_REGION == "us-west-2"


def test_a_servers_key_with_no_value_is_the_same_as_one_left_out():
    server = {
        "name": "GitHub",
        "url": "https://example.com",
        "auth_type": "user_federation",
        "agentcore_provider": "github",
        "scopes": ["repo"],
        "additional_headers": {"X-Team": "a"},
        "token_env": "TOKEN",
        "upload_files": True,
    }
    optional = list(server)[2:]
    for given in product([False, True], repeat=len(optional)):
        empty = [key for key, keep in zip(optional, given, strict=True) if not keep]
        left_out = {key: value for key, value in server.items() if key not in empty}
        no_value = {**server, **dict.fromkeys(empty)}
        # The one beside it is not touched.
        assert normalize_mcp_config({"servers": [no_value, server]})["servers"] == [
            left_out,
            server,
        ]


def test_only_the_keys_written_without_a_value_are_left_out():
    # What YAML reads a value as. Only null says that none was written: an empty
    # one, a zero and a false were, and so was what holds a null.
    null = (None, False)
    given = ["", 0, False, [], {}, "x", [None], {"key": None}]
    values = [null, *((value, True) for value in given)]
    names = ("url", "日本", "")
    for size in range(len(names) + 1):
        for written in product(values, repeat=size):
            keys = {name: value for name, (value, _) in zip(names, written)}
            before = deepcopy(keys)
            stays = [
                (name, value) for name, (value, kept) in zip(names, written) if kept
            ]
            # As text, so that False and 0 are told apart.
            assert repr(list(_with_values(keys).items())) == repr(stays)
            assert keys == before


def test_only_true_itself_sends_the_files_to_the_thread():
    for (_, server), upload in product(VARIANTS, UPLOAD_FILES):
        given = _with(
            {k: v for k, v in server.items() if k != "upload_files"},
            "upload_files",
            upload,
        )
        assert uploads_files(given) is (upload is True), given


def test_a_sign_in_goes_through_the_provider_named_or_the_server_is_told_of():
    for name, provider in product(["A", "日本"], [ABSENT, None, "", "github"]):
        server = _with({"name": name}, "agentcore_provider", provider)
        if provider == "github":
            assert agentcore_provider(server) == provider
        else:
            with pytest.raises(ValueError, match=name):
                agentcore_provider(server)
