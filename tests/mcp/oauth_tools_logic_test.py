"""
Tests for the MCP OAuth logic module.
"""

from collections.abc import Iterator
from copy import deepcopy
from itertools import permutations, product

from app.mcp.oauth_tools_logic import (
    create_bearer_auth_headers,
    expired_servers,
    flatten_session_tools,
    is_session_not_expired,
    needs_tool_refresh,
    reauthorization_required_error,
    session_tools_by_server,
)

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


def test_the_tools_of_the_sessions_are_given_by_server_and_in_a_row():
    tools = [{"function": {"name": name}} for name in ("a", "b")]
    kinds = [{}, {"tools": []}, {"tools": tools[:1]}, {"tools": tools}]
    for sessions in _signed_in(kinds):
        given = deepcopy(sessions)
        by_server = session_tools_by_server(sessions)
        # Tools not listed yet are not the same as no tools.
        assert by_server == {
            name: session["tools"]
            for name, session in given.items()
            if "tools" in session
        }
        row = flatten_session_tools(sessions)
        for name in given:
            count = len(given[name].get("tools", []))
            assert row[:count] == given[name].get("tools", [])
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


def test_who_must_sign_in_again_is_told_to_which_server_and_where():
    for name in ["GitHub", "日本", "a: b"]:
        told = str(reauthorization_required_error(name))
        assert f"Authentication error for {name}." in told
        assert "Home tab" in told
