"""
Tests for the MCP OAuth logic module.
"""

import re
from copy import deepcopy
from itertools import product

from app.mcp.oauth_tools_logic import (
    create_bearer_auth_headers,
    is_session_not_expired,
    parse_mcp_tool_name,
)
from app.mcp.oauth_tools_service import reauthorization_required_error

AUTH_TYPES = {"n": "none", "u": "user_federation", "b": "bearer"}
SPEC_NAMES = [
    "",
    "tool1",
    "get_weather",
    "get_user_info",
    "my-complex-tool",
    "_",
    "__",
    "0",
    "0_x",
    "n_0_x",
    "日本",
    "a_b_c",
]
# What a name may start with, and what may stand where the index goes: the
# indexes a name is built with, and what int() or str.isdigit() would also
# take.
PREFIXES = ["n", "u", "b", "x", "N", "", "unknown"]
INDEX_TEXTS = [
    "0",
    "1",
    "3",
    "10",
    "12",
    "01",
    "00",
    "-1",
    "+1",
    " 1",
    "1 ",
    "²",
    "١",
    "1_0",
    "a",
    "invalidindex",
    "",
]
NAMES = [
    "search",
    "x_0_y",
    "n_x_y",
    "tool1",
    "get_weather",
    "invalid",
    "invalid_tool",
    "tool1_n",
    "n_0",
    "",
    *(
        f"{prefix}_{index}_{spec}"
        for prefix, index, spec in product(PREFIXES, INDEX_TEXTS, SPEC_NAMES)
    ),
]


def read_by_hand(name: str) -> tuple[str, str, int] | None:
    """The tool, auth type, and server index a name is written for, if any."""
    match = re.fullmatch(r"([nub])_(0|[1-9][0-9]*)_(.*)", name, re.DOTALL)
    if match is None:
        return None
    return match[3], AUTH_TYPES[match[1]], int(match[2])


def test_a_name_reads_as_what_it_was_written_for_and_any_other_as_nothing():
    for name in NAMES:
        assert parse_mcp_tool_name(name) == (read_by_hand(name) or ("", "", -1)), name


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
