"""
Tests for the MCP configuration logic module.
"""

from copy import deepcopy
from datetime import date, datetime
from itertools import product

from app.mcp.config_logic import (
    DEFAULT_AGENTCORE_REGION,
    DEFAULT_AUTH_SESSION_DURATION_MINUTES,
    DEFAULT_WORKLOAD_NAME,
    BearerServer,
    OAuthServer,
    _shared_server,
    agentcore_provider,
    build_bearer_headers,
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
    # Not a kind Collmbo knows.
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


def _user_server(server: dict) -> dict:
    return {
        **_shared(server),
        "agentcore_provider": server["agentcore_provider"],
        "scopes": [],
        "additional_headers": {},
    }


def test_the_servers_are_given_by_kind_in_order_and_the_others_told_of():
    for raw, kinds in _configs():
        given = deepcopy(raw)
        config = read_config(raw)
        assert config["no_auth_servers"] == [
            _shared(server) for server in _of_kind(raw, kinds, "none")
        ]
        assert config["bearer_servers"] == [
            {**_shared(server), "token_env": server.get("token_env", "")}
            for server in _of_kind(raw, kinds, "bearer")
        ]
        assert config["oauth_servers"] == [
            _user_server(server) for server in _of_kind(raw, kinds, "user_federation")
        ]
        # The operator is told of each other one, by its place.
        assert [problem.split(":")[0] for problem in config["problems"]] == [
            f"Server {place} is left out"
            for place, kind in enumerate(kinds, 1)
            if kind == "other"
        ]
        assert raw == given


OAUTH: list[OAuthServer] = [
    {
        "name": name,
        "url": f"https://{i}.example.com",
        "upload_files": False,
        "agentcore_provider": provider,
        "scopes": ["repo"],
        "additional_headers": {},
    }
    for i, (name, provider) in enumerate([("A", "github"), ("日本", ""), ("A", "x")])
]


def test_a_per_user_server_is_found_by_its_place():
    for size in range(4):
        for index in range(-2, 6):
            found = oauth_server_at(OAUTH[:size], index)
            if 0 <= index < size:
                assert found is OAUTH[index]
            else:
                assert isinstance(found, ValueError)
                assert str(index) in str(found)


def test_a_name_finds_the_first_per_user_server_that_has_it():
    for size, name in product(range(4), ["A", "日本", "C", ""]):
        places = [i for i, server in enumerate(OAUTH[:size]) if server["name"] == name]
        found = oauth_server_place(OAUTH[:size], name)
        assert found == (places[0] if places else None), (size, name)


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


def test_a_config_keeps_what_it_gives_and_fills_in_the_rest():
    defaults = {
        "auth_session_duration_minutes": DEFAULT_AUTH_SESSION_DURATION_MINUTES,
        "workload_name": DEFAULT_WORKLOAD_NAME,
        "agentcore_region": DEFAULT_AGENTCORE_REGION,
        "oauth_callback_url": "",
    }
    given = {
        "auth_session_duration_minutes": 5,
        "workload_name": "Mine",
        "agentcore_region": "ap-northeast-1",
        "oauth_callback_url": "https://example.com/callback",
    }
    nothing = {
        "no_auth_servers": [],
        "bearer_servers": [],
        "oauth_servers": [],
        "problems": [],
    }
    assert read_config(None) == {**nothing, **defaults}
    # YAML reads a key written without a value as None.
    for written in product(["left out", "no value", "value"], repeat=len(given)):
        for servers in ({}, {"servers": None}, {"servers": []}):
            raw: dict[str, object] = {
                key: given[key] if how == "value" else None
                for key, how in zip(given, written, strict=True)
                if how != "left out"
            }
            # A key the config does not know is dropped.
            raw |= {"other_key": "value", **servers}
            before = deepcopy(raw)
            assert read_config(raw) == nothing | {
                key: given[key] if how == "value" else defaults[key]
                for key, how in zip(given, written, strict=True)
            }, raw
            assert raw == before
    assert (DEFAULT_AUTH_SESSION_DURATION_MINUTES, DEFAULT_WORKLOAD_NAME) == (
        30,
        "Collmbo",
    )
    assert DEFAULT_AGENTCORE_REGION == "us-west-2"


# What YAML may read where something else was meant.
ODD: list = [None, True, 1, 1.5, "x", [], ["x"], {}, {"a": 1}, date(2026, 1, 2)]


def test_what_cannot_be_used_is_told_of_and_the_rest_still_is():
    usable = {"name": "A", "url": "https://a.example", "auth_type": "none"}
    for raw in ODD:
        config = read_config(raw)
        assert config["workload_name"] == DEFAULT_WORKLOAD_NAME
        assert (config["problems"] == []) is (raw is None or isinstance(raw, dict))
    for servers in ODD:
        config = read_config({"servers": servers})
        fits = servers is None or servers == []
        assert (config["problems"] == []) is fits, servers
    for odd in ODD:
        for entries in ([odd, usable], [usable, odd]):
            config = read_config({"servers": entries})
            assert config["no_auth_servers"] == [_shared(usable)]
            [problem] = config["problems"]
            assert problem.startswith(f"Server {entries.index(odd) + 1} is left out: ")
    for odd in (0, -1, 1.5, True, "30", [30]):
        config = read_config({"auth_session_duration_minutes": odd})
        assert config["auth_session_duration_minutes"] == 30
        [problem] = config["problems"]
        assert "auth_session_duration_minutes" in problem


def test_a_server_needs_a_name_an_address_and_a_kind_collmbo_knows():
    for auth_type in ("none", "bearer", "user_federation"):
        server = {"name": "A", "url": "https://a.example", "auth_type": auth_type}
        assert server_problem(server) is None
        for key, odd in product(server, [ABSENT, "", *ODD]):
            if key == "auth_type" or not isinstance(odd, str) or not odd:
                rest = {k: v for k, v in server.items() if k != key}
                problem = server_problem(_with(rest, key, odd))
                assert problem is not None, (key, odd)
                assert key in problem
    for odd in ODD:
        assert server_problem(odd) is not None


def test_a_session_lasts_whole_minutes_above_zero_or_the_default():
    for minutes in (1, 5, 30, 10**6):
        assert session_minutes({"auth_session_duration_minutes": minutes}) == minutes
    for none in ({}, {"auth_session_duration_minutes": None}):
        assert session_minutes(none) == DEFAULT_AUTH_SESSION_DURATION_MINUTES
    for odd in (0, -5, True, False, 1.0, "5", [], {}):
        assert session_minutes({"auth_session_duration_minutes": odd}) is None


def test_a_text_is_the_one_given_or_its_default():
    for text, default in product(["x", " ", "日本"], ["", "d"]):
        assert text_of({"key": text}, "key", default) == text
        for none in ({}, *({"key": odd} for odd in ("", *ODD) if odd != "x")):
            assert text_of(none, "key", default) == default
            assert text_of(none, "key") == ""


def test_the_headers_are_those_whose_value_can_be_written_as_text():
    # YAML reads a date and a number unless they are quoted.
    written = {
        "2022-06-28": "2022-06-28",
        date(2022, 6, 28): "2022-06-28",
        datetime(2022, 6, 28, 1, 2): "2022-06-28 01:02:00",
        2: "2",
        1.5: "1.5",
        "": "",
    }
    for (value, text), other in product(written.items(), [None, True, [], {}]):
        server = {"additional_headers": {"A": value, "B": other, 1: "x", "C": "c"}}
        given = deepcopy(server)
        assert headers_of(server) == {"A": text, "C": "c"}
        assert server == given
    for server in ({}, *({"additional_headers": odd} for odd in ODD)):
        if server.get("additional_headers") != {"a": 1}:
            assert headers_of(server) == {}


def test_only_true_itself_sends_the_files_to_the_thread():
    for (_, server), upload in product(VARIANTS, [*UPLOAD_FILES, None, [], {}]):
        given = _with(
            {k: v for k, v in server.items() if k != "upload_files"},
            "upload_files",
            upload,
        )
        assert uploads_files(given) is (upload is True), given


def test_a_sign_in_goes_through_the_provider_named_or_the_server_is_told_of():
    for server in OAUTH:
        provider = agentcore_provider(server)
        if server["agentcore_provider"]:
            assert provider == server["agentcore_provider"]
        else:
            assert isinstance(provider, ValueError)
            assert server["name"] in str(provider)


def test_a_sign_in_asks_for_the_scopes_named_in_order():
    for scopes in ([], ["repo"], ["repo", "read:user"], ["b", "a", "b"]):
        assert scopes_of({"name": "A", "scopes": scopes}) == scopes
    assert scopes_of({"scopes": ["repo", None, 1, {}, "x"]}) == ["repo", "x"]
    for server in ({}, *({"scopes": odd} for odd in (None, "repo", 1, {"repo": 1}))):
        assert scopes_of(server) == []


def test_a_shared_server_is_its_name_its_url_and_whether_files_go_up():
    for name, url, upload in product(
        ("docs", "日本", "", ABSENT, None, 1, ["docs"]),
        ("https://a.example/mcp", ABSENT, None, {}),
        UPLOAD_FILES,
    ):
        server = _with(
            _with(_with({}, "name", name), "url", url), "upload_files", upload
        )
        given = dict(server)
        assert _shared_server(server) == {
            "name": name if isinstance(name, str) else "",
            "url": url if isinstance(url, str) else "",
            "upload_files": upload is True,
        }
        assert server == given
