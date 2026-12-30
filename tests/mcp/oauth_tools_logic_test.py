"""
Tests for the MCP OAuth logic module.
"""

from collections.abc import Iterator
from copy import deepcopy
from itertools import permutations, product

from mcp.types import Tool

from app.mcp.cache_logic import SHORTEST_LISTING_SECONDS, ToolListing
from app.mcp.config_logic import OAuthServer
from app.mcp.oauth_tools_logic import (
    Session,
    access_to_server,
    create_bearer_auth_headers,
    ended,
    expired_servers,
    find_session,
    flatten_session_tools,
    is_session_not_expired,
    needs_tool_refresh,
    new_session,
    reauthorization_required_error,
    refreshed,
    session_expiry,
    sessions_of,
    sessions_to_refresh,
)
from app.mcp.tools_logic import transform_mcp_listing_to_classic_tools

SERVERS = ["desk", "mail", "日本"]


def _session(
    *,
    held: str = "t",
    expires_at: int = 101,
    tools: list[dict] | None = None,
    tools_due_at: float = 7.5,
) -> Session:
    return {
        "token": held,
        "expires_at": expires_at,
        "tools": tools or [],
        "tools_due_at": tools_due_at,
    }


def test_a_session_is_valid_until_the_second_it_expires():
    for expires_at, passed in product([1, 1000, 9999999999], [-1000, -1, 0, 1, 1000]):
        session = _session(expires_at=expires_at)
        given = deepcopy(session)
        valid = is_session_not_expired(session, expires_at + passed)
        assert valid is (passed < 0), (expires_at, passed)
        assert session == given
    for now in (0, 10**9):
        assert is_session_not_expired(None, now) is False


def test_a_session_lasts_the_minutes_it_is_given():
    for start, minutes in product([0, 1_700_000_000], [1, 30]):
        expires_at = session_expiry(timestamp=start, duration_minutes=minutes)
        session = _session(expires_at=expires_at)
        # Valid to the last second, and not after it.
        assert is_session_not_expired(session, start + minutes * 60 - 1)
        assert not is_session_not_expired(session, start + minutes * 60)


def _signed_in(kinds: list[Session]) -> Iterator[dict[str, Session]]:
    """Every order of up to so many servers, one for each kind of session."""
    for size in range(len(SERVERS) + 1):
        for names in permutations(SERVERS, size):
            for picked in product(kinds, repeat=size):
                yield dict(zip(names, picked, strict=True))


def test_the_servers_named_are_those_whose_session_has_ended():
    for sessions in _signed_in([_session(expires_at=at) for at in (0, 99, 100, 101)]):
        given = deepcopy(sessions)
        ended = expired_servers(sessions, 100)
        assert ended == [name for name, s in given.items() if s["expires_at"] <= 100]
        assert sessions == given


def test_tools_are_fetched_again_once_due_while_the_session_lasts():
    for lasts, passed in product([True, False], [-0.5, 0.0, 0.5]):
        session = _session(expires_at=101 if lasts else 100, tools_due_at=7.0)
        given = deepcopy(session)
        due = needs_tool_refresh(session, timestamp=100, now=7.0 + passed)
        assert due is (lasts and passed >= 0), (lasts, passed)
        assert session == given


def test_the_sessions_to_refresh_are_the_live_ones_whose_tools_are_due():
    kinds = [
        _session(held="s-1", expires_at=expires_at, tools_due_at=due_at)
        for expires_at in (100, 101)
        for due_at in (6.5, 7.0, 7.5)
    ]
    one_person = [
        dict(zip(SERVERS, picked, strict=False))
        for size in range(3)
        for picked in product(kinds, repeat=size)
    ]
    for of_one, of_other in product(one_person, one_person):
        people = {"U1": deepcopy(of_one), "U2": deepcopy(of_other)}
        given = deepcopy(people)
        due = sessions_to_refresh(people, timestamp=100, now=7.0)
        # Every session is either due, or has ended or fresh tools; none is
        # named twice.
        named = [(one.user_id, one.server_name) for one in due]
        assert named == [
            (user_id, server_name)
            for user_id, sessions in people.items()
            for server_name, session in sessions.items()
            if session["expires_at"] == 101 and session["tools_due_at"] != 7.5
        ]
        # The session itself is given, for its tools to be put in.
        for one in due:
            assert one.session is people[one.user_id][one.server_name]
            assert one.session["token"] not in repr(one)
        assert people == given


def test_the_tools_of_the_sessions_are_given_in_a_row():
    tools = [{"function": {"name": name}} for name in ("a", "b")]
    for sessions in _signed_in([_session(tools=tools[:count]) for count in range(3)]):
        given = deepcopy(sessions)
        row = flatten_session_tools(sessions)
        for session in given.values():
            count = len(session["tools"])
            assert row[:count] == session["tools"]
            row = row[count:]
        assert row == []
        assert sessions == given


def test_the_headers_are_the_token_and_what_the_server_adds():
    added = {
        "Notion-Version": "2022-06-28",
        "Custom-Header": "value1",
        "Another-Header": "value2",
    }
    for token, kept in product(
        ["test_token_123", "", "a b", "="], product([False, True], repeat=len(added))
    ):
        extra = {name: added[name] for name, keep in zip(added, kept) if keep}
        given = dict(extra)
        headers = create_bearer_auth_headers(token, extra)
        assert headers == {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            **given,
        }
        assert extra == given


def test_a_person_reaches_a_server_with_their_own_token_and_cache():
    added: list[dict[str, str]] = [{}, {"Notion-Version": "2022-06-28"}]
    servers: list[OAuthServer] = [
        {
            "name": name,
            "url": f"https://{index}.example/mcp",
            "upload_files": False,
            "agentcore_provider": "github",
            "scopes": [],
            "additional_headers": extra,
        }
        for index, name in enumerate(["mail", "日本"])
        for extra in added
    ]
    for server in servers:
        given = deepcopy(server)
        partitions = set()
        for user_id, token in product(["U1", "U2"], ["t-1", "t-2"]):
            access = access_to_server(server, user_id=user_id, token=token)
            assert access.url == given["url"]
            assert access.headers == create_bearer_auth_headers(
                token, given["additional_headers"]
            )
            assert token not in repr(access)
            partitions.add((user_id, access.partition))
        # A person's listings outlive a token, and are never another's.
        assert len(partitions) == len({partition for _, partition in partitions}) == 2
        assert server == given


def test_a_session_holds_the_tools_listed_or_keeps_those_it_had():
    specs = [
        Tool(name="search", description="Find", input_schema={"type": "object"}),
        Tool(name="日本", input_schema={"type": "object", "properties": {}}),
    ]
    had = _session(tools=[{"had": 1}], tools_due_at=0.0)
    given = deepcopy(had)
    for index, now in product([0, 12], [0.0, 7.5]):
        for count, lifetime in product(range(3), [60, 300, 3600]):
            listing = ToolListing(specs[:count], lifetime)
            session = refreshed(had, listing, server_index=index, now=now)
            assert session == {
                "token": "t",
                "expires_at": had["expires_at"],
                "tools": transform_mcp_listing_to_classic_tools(
                    mcp_specs=specs[:count],
                    auth_type="user_federation",
                    server_index=index,
                ),
                "tools_due_at": now + lifetime,
            }
        # Not listed: due again by the next check, which is that far off.
        session = refreshed(had, RuntimeError(), server_index=index, now=now)
        assert session == {**had, "tools_due_at": now + SHORTEST_LISTING_SECONDS}
        assert had == given


def test_who_must_sign_in_again_is_told_to_which_server_and_where():
    for name in ["GitHub", "日本", "a: b"]:
        told = str(reauthorization_required_error(name))
        assert f"Authentication error for {name}." in told
        assert "Home tab" in told


def test_a_session_found_is_the_persons_own_with_that_server():
    users = ["U1", "U2"]
    for held in product([False, True], repeat=4):
        pairs = list(product(users, SERVERS[:2]))
        sessions: dict[str, dict[str, Session]] = {}
        for (user, server), holds in zip(pairs, held, strict=True):
            if holds:
                session = _session(held=f"{user} {server}")
                sessions.setdefault(user, {})[server] = session
        given = deepcopy(sessions)
        for (user, server), holds in zip(pairs, held, strict=True):
            session = find_session(sessions, user, server)
            # The session itself, for its tools to be kept in it.
            assert session is (sessions[user][server] if holds else None)
        assert find_session(sessions, "U3", SERVERS[0]) is None
        assert sessions == given


def test_a_session_begins_with_its_token_and_the_tools_of_the_server():
    specs = [
        Tool(name="search", input_schema={"type": "object"}),
        Tool(name="日本", input_schema={"type": "object"}),
    ]
    for count, token, expires_at, index in product(
        range(3), ["t-1", "日本"], [0, 1_800_000_000], [0, 12]
    ):
        session = new_session(
            ToolListing(specs[:count], 60),
            token=token,
            expires_at=expires_at,
            server_index=index,
            now=5.0,
        )
        assert set(session) == {"token", "expires_at", "tools", "tools_due_at"}
        assert (session["token"], session["expires_at"]) == (token, expires_at)
        assert session["tools_due_at"] == 65.0
        # Each is named for this server, which is how a call finds it again.
        names = [tool["function"]["name"] for tool in session["tools"]]
        assert len(names) == count
        assert all(name.startswith(f"u_{index}_") for name in names)


def test_a_persons_sessions_are_the_ones_kept_for_them():
    kept: dict[str, dict[str, Session]] = {
        "U1": {"desk": _session(held="a")},
        "U2": {},
        "U12": {"mail": _session(held="b")},
    }
    for user_id, sessions in kept.items():
        # The sessions themselves, for one to be forgotten in them.
        assert sessions_of(kept, user_id) is sessions
    for user_id in ("", "U", "U3"):
        assert sessions_of(kept, user_id) == {}


def test_a_session_that_ended_has_expired_at_any_time_and_keeps_the_rest():
    for expires_at, now in product((1, 1_800_000_000), (0, 1, 1_900_000_000)):
        session = _session(expires_at=expires_at)
        given = deepcopy(session)
        over = ended(session)
        assert not is_session_not_expired(over, now)
        assert {**over, "expires_at": expires_at} == given
        assert session == given
