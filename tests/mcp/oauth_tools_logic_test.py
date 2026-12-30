"""
Tests for the MCP OAuth logic module.
"""

from collections.abc import Iterator
from copy import deepcopy
from itertools import permutations, product

from mcp.types import Tool

from app.mcp.cache_logic import SHORTEST_LISTING_SECONDS, ToolListing
from app.mcp.oauth_tools_logic import (
    access_to_server,
    create_bearer_auth_headers,
    expired_servers,
    find_session,
    flatten_session_tools,
    held_tools,
    is_session_not_expired,
    needs_tool_refresh,
    reauthorization_required_error,
    session_expiry,
    sessions_to_refresh,
)
from app.mcp.tools_logic import transform_mcp_listing_to_classic_tools

SERVERS = ["desk", "mail", "日本"]


def test_a_session_is_valid_until_the_second_it_expires():
    for expires_at, passed in product([1, 1000, 9999999999], [-1000, -1, 0, 1, 1000]):
        session = {"token": "test_token", "expires_at": expires_at}
        given = deepcopy(session)
        valid = is_session_not_expired(session, expires_at + passed)
        assert valid is (passed < 0), (expires_at, passed)
        assert session == given
    # What holds no expiry is no session.
    for session, now in product([None, {}, {"token": "test_token"}], [0, 10**9]):
        assert is_session_not_expired(session, now) is False


def test_a_session_lasts_the_minutes_it_is_given():
    for start, part, minutes in product([0, 1_700_000_000], [0, 0.5, 0.999], [1, 30]):
        expires_at = session_expiry(timestamp=start + part, duration_minutes=minutes)
        session = {"expires_at": expires_at}
        # Valid to the last second, and not after it.
        assert is_session_not_expired(session, start + minutes * 60 - 1)
        assert not is_session_not_expired(session, start + minutes * 60)


def _signed_in(kinds: list[dict]) -> Iterator[dict[str, dict]]:
    """Every order of up to so many servers, one for each kind of session."""
    for size in range(len(SERVERS) + 1):
        for names in permutations(SERVERS, size):
            for picked in product(kinds, repeat=size):
                yield dict(zip(names, picked, strict=True))


def test_the_servers_named_are_those_whose_session_has_ended():
    for sessions in _signed_in([{"expires_at": at} for at in (99, 100, 101)] + [{}]):
        given = deepcopy(sessions)
        ended = expired_servers(sessions, 100)
        assert ended == [
            name for name, s in given.items() if s.get("expires_at", 0) <= 100
        ]
        assert sessions == given


def test_tools_are_fetched_again_once_due_while_the_session_lasts():
    for lasts, passed in product([True, False], [-0.5, 0.0, 0.5]):
        session = {"expires_at": 101 if lasts else 100, "tools_due_at": 7.0}
        given = deepcopy(session)
        due = needs_tool_refresh(session, timestamp=100, now=7.0 + passed)
        assert due is (lasts and passed >= 0), (lasts, passed)
        assert session == given
        # Tools that were never fetched are due.
        del session["tools_due_at"]
        assert needs_tool_refresh(session, timestamp=100, now=passed) is lasts


def test_the_sessions_to_refresh_are_the_live_ones_whose_tools_are_due():
    kinds = [
        {"token": "t", "expires_at": expires_at} | due
        for expires_at in (100, 101)
        for due in ({}, {"tools_due_at": 7.0}, {"tools_due_at": 7.5})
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
            if session["expires_at"] == 101 and session.get("tools_due_at") != 7.5
        ]
        # The session itself is given, for its tools to be put in.
        for one in due:
            assert one.session is people[one.user_id][one.server_name]
            assert one.session["token"] not in repr(one).split("'")
        assert people == given


def test_the_tools_of_the_sessions_are_given_in_a_row():
    tools = [{"function": {"name": name}} for name in ("a", "b")]
    for sessions in _signed_in([{"tools": tools[:count]} for count in range(3)]):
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
        if not extra:
            assert create_bearer_auth_headers(token, None) == headers


def test_a_person_reaches_a_server_with_their_own_token_and_cache():
    servers: list[dict] = [
        {"name": name, "url": f"https://{index}.example/mcp", **extra}
        for index, name in enumerate(["mail", "日本"])
        for extra in ({}, {"additional_headers": {"Notion-Version": "2022-06-28"}})
    ]
    for server in servers:
        given = deepcopy(server)
        partitions = set()
        for user_id, token in product(["U1", "U2"], ["t-1", "t-2"]):
            access = access_to_server(server, user_id=user_id, token=token)
            assert access.url == given["url"]
            assert access.headers == create_bearer_auth_headers(
                token, given.get("additional_headers")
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
    had = {"token": "t", "tools": [{"had": 1}], "tools_due_at": 0.0}
    for index, now in product([0, 12], [0.0, 7.5]):
        for count, lifetime in product(range(3), [60, 300, 3600]):
            listing = ToolListing(specs[:count], lifetime)
            session = had | held_tools(listing, server_index=index, now=now)
            assert session == {
                "token": "t",
                "tools": transform_mcp_listing_to_classic_tools(
                    mcp_specs=specs[:count],
                    auth_type="user_federation",
                    server_index=index,
                ),
                "tools_due_at": now + lifetime,
            }
        # Not listed: due again by the next check, which is that far off.
        session = had | held_tools(None, server_index=index, now=now)
        assert session == had | {"tools_due_at": now + SHORTEST_LISTING_SECONDS}


def test_who_must_sign_in_again_is_told_to_which_server_and_where():
    for name in ["GitHub", "日本", "a: b"]:
        told = str(reauthorization_required_error(name))
        assert f"Authentication error for {name}." in told
        assert "Home tab" in told


def test_a_session_found_is_the_persons_own_with_that_server():
    users = ["U1", "U2"]
    for held in product([False, True], repeat=4):
        pairs = list(product(users, SERVERS[:2]))
        sessions: dict[str, dict[str, dict]] = {}
        for (user, server), holds in zip(pairs, held, strict=True):
            if holds:
                sessions.setdefault(user, {})[server] = {"token": f"{user} {server}"}
        given = deepcopy(sessions)
        for (user, server), holds in zip(pairs, held, strict=True):
            session = find_session(sessions, user, server)
            assert session == ({"token": f"{user} {server}"} if holds else {})
            if holds:
                # The session itself, for its tools to be kept in it.
                assert session is sessions[user][server]
        assert find_session(sessions, "U3", SERVERS[0]) == {}
        assert sessions == given
