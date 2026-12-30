"""
Tests for the MCP OAuth logic module.
"""

import pytest
from mcp.types import Tool

from app.mcp.cache_logic import ToolListing
from app.mcp.config_logic import OAuthServer
from app.mcp.oauth_tools_logic import (
    ServerAccess,
    Session,
    SessionDue,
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

T1 = "t-1"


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


@pytest.mark.parametrize(
    ("session", "timestamp", "expected"),
    [
        (_session(expires_at=1000), 0, True),
        (_session(expires_at=1000), 999, True),
        # Not valid in the second it expires.
        (_session(expires_at=1000), 1000, False),
        (_session(expires_at=1000), 1001, False),
        (_session(expires_at=9_999_999_999), 1_800_000_000, True),
        (None, 0, False),
        (None, 1_800_000_000, False),
    ],
)
def test_is_session_not_expired(
    session: Session | None, timestamp: int, expected: bool
):
    assert is_session_not_expired(session, timestamp) is expected


@pytest.mark.parametrize(
    ("timestamp", "duration_minutes", "expected"),
    [
        (0, 1, 60),
        (1_700_000_000, 1, 1_700_000_060),
        (1_700_000_000, 30, 1_700_001_800),
    ],
)
def test_session_expiry(timestamp: int, duration_minutes: int, expected: int):
    expires_at = session_expiry(timestamp=timestamp, duration_minutes=duration_minutes)

    assert expires_at == expected


@pytest.mark.parametrize(
    ("session", "expected"),
    [
        (
            _session(expires_at=1_800_000_000, tools=[{"a": 1}]),
            _session(expires_at=0, tools=[{"a": 1}]),
        ),
        (_session(expires_at=1), _session(expires_at=0)),
    ],
)
def test_ended(session: Session, expected: Session):
    assert ended(session) == expected


@pytest.mark.parametrize(
    ("sessions", "expected"),
    [
        (
            {
                "mail": _session(expires_at=0),
                "desk": _session(expires_at=101),
                "日本": _session(expires_at=100),
                "chat": _session(expires_at=99),
            },
            ["mail", "日本", "chat"],
        ),
        ({"desk": _session(expires_at=101)}, []),
        ({}, []),
    ],
)
def test_expired_servers(sessions: dict[str, Session], expected: list[str]):
    assert expired_servers(sessions, 100) == expected


@pytest.mark.parametrize(
    ("session", "expected"),
    [
        (_session(expires_at=101, tools_due_at=6.5), True),
        (_session(expires_at=101, tools_due_at=7.0), True),
        (_session(expires_at=101, tools_due_at=7.5), False),
        # The session has ended.
        (_session(expires_at=100, tools_due_at=6.5), False),
        (_session(expires_at=100, tools_due_at=7.5), False),
    ],
)
def test_needs_tool_refresh(session: Session, expected: bool):
    assert needs_tool_refresh(session, timestamp=100, now=7.0) is expected


DUE = _session(held=T1, expires_at=101, tools_due_at=7.0)
OVERDUE = _session(expires_at=101, tools_due_at=6.5)
FRESH = _session(expires_at=101, tools_due_at=7.5)
OVER = _session(expires_at=100, tools_due_at=6.5)


@pytest.mark.parametrize(
    ("sessions", "expected"),
    [
        (
            {
                "U1": {"mail": OVERDUE, "desk": FRESH, "日本": DUE},
                "U2": {"chat": OVER, "mail": DUE},
                "U3": {},
            },
            [
                SessionDue("U1", "mail", OVERDUE),
                SessionDue("U1", "日本", DUE),
                SessionDue("U2", "mail", DUE),
            ],
        ),
        ({"U1": {"desk": FRESH, "chat": OVER}}, []),
        ({}, []),
    ],
)
def test_sessions_to_refresh(
    sessions: dict[str, dict[str, Session]], expected: list[SessionDue]
):
    assert sessions_to_refresh(sessions, timestamp=100, now=7.0) == expected


@pytest.mark.parametrize(("sessions", "expected"), [({"U1": {"mail": DUE}}, DUE)])
def test_sessions_to_refresh_gives_the_session_itself(
    sessions: dict[str, dict[str, Session]], expected: Session
):
    # Its tools are put in it.
    assert sessions_to_refresh(sessions, timestamp=100, now=7.0)[0].session is expected


@pytest.mark.parametrize(
    ("due", "expected"),
    [
        # The token is not shown.
        (
            SessionDue("U1", "mail", DUE),
            "SessionDue(user_id='U1', server_name='mail')",
        ),
    ],
)
def test_session_due_repr(due: SessionDue, expected: str):
    assert repr(due) == expected


@pytest.mark.parametrize(
    ("sessions", "expected"),
    [
        (
            {
                "mail": _session(tools=[{"n": "b"}, {"n": "a"}]),
                "desk": _session(),
                # Two servers may each give a tool like the other's.
                "日本": _session(tools=[{"n": "a"}]),
            },
            [{"n": "b"}, {"n": "a"}, {"n": "a"}],
        ),
        ({"desk": _session()}, []),
        ({}, []),
    ],
)
def test_flatten_session_tools(sessions: dict[str, Session], expected: list[dict]):
    assert flatten_session_tools(sessions) == expected


@pytest.mark.parametrize(
    ("token", "additional_headers", "expected"),
    [
        (
            "t-1",
            {},
            {"Authorization": "Bearer t-1", "Content-Type": "application/json"},
        ),
        (
            "a b=",
            {"Notion-Version": "2022-06-28", "Custom-Header": "value1"},
            {
                "Authorization": "Bearer a b=",
                "Content-Type": "application/json",
                "Notion-Version": "2022-06-28",
                "Custom-Header": "value1",
            },
        ),
        ("", {}, {"Authorization": "Bearer ", "Content-Type": "application/json"}),
    ],
)
def test_create_bearer_auth_headers(
    token: str, additional_headers: dict[str, str], expected: dict[str, str]
):
    assert create_bearer_auth_headers(token, additional_headers) == expected


def _server(name: str, additional_headers: dict[str, str]) -> OAuthServer:
    return {
        "name": name,
        "url": "https://a.example/mcp",
        "upload_files": False,
        "agentcore_provider": "github",
        "scopes": [],
        "additional_headers": additional_headers,
    }


MAIL = _server("mail", {})


@pytest.mark.parametrize(
    ("server", "user_id", "token", "expected"),
    [
        (
            MAIL,
            "U1",
            "t-1",
            ServerAccess(
                "https://a.example/mcp",
                {"Authorization": "Bearer t-1", "Content-Type": "application/json"},
                '["user_federation", "mail", "U1"]',
            ),
        ),
        # A person's listings outlive a token.
        (
            MAIL,
            "U1",
            "t-2",
            ServerAccess(
                "https://a.example/mcp",
                {"Authorization": "Bearer t-2", "Content-Type": "application/json"},
                '["user_federation", "mail", "U1"]',
            ),
        ),
        # And are never another's.
        (
            MAIL,
            "U2",
            "t-1",
            ServerAccess(
                "https://a.example/mcp",
                {"Authorization": "Bearer t-1", "Content-Type": "application/json"},
                '["user_federation", "mail", "U2"]',
            ),
        ),
        (
            _server("desk", {"Notion-Version": "2022-06-28"}),
            "U1",
            "t-1",
            ServerAccess(
                "https://a.example/mcp",
                {
                    "Authorization": "Bearer t-1",
                    "Content-Type": "application/json",
                    "Notion-Version": "2022-06-28",
                },
                '["user_federation", "desk", "U1"]',
            ),
        ),
    ],
)
def test_access_to_server(
    server: OAuthServer, user_id: str, token: str, expected: ServerAccess
):
    assert access_to_server(server, user_id=user_id, token=token) == expected


@pytest.mark.parametrize(
    ("access", "expected"),
    [
        # The token is not shown.
        (
            ServerAccess("https://a.example", {"Authorization": "Bearer t-1"}, "p"),
            "ServerAccess(url='https://a.example', partition='p')",
        ),
    ],
)
def test_server_access_repr(access: ServerAccess, expected: str):
    assert repr(access) == expected


SEARCH = Tool(name="search", description="Find", input_schema={"type": "object"})
NIHON = Tool(name="日本", description="Go", input_schema={"type": "object"})
# How the model is given them: one is renamed, as not every provider takes it.
SEARCH_OF_0 = {
    "type": "function",
    "function": {
        "name": "u_0_search",
        "description": "Find",
        "parameters": {"type": "object", "properties": {}},
    },
}
NIHON_OF_12 = {
    "type": "function",
    "function": {
        "name": "u_12____9b0b8739",
        "description": "Go",
        "parameters": {"type": "object", "properties": {}},
    },
    "mcp_name": "日本",
}
SEARCH_OF_12 = {
    "type": "function",
    "function": {
        "name": "u_12_search",
        "description": "Find",
        "parameters": {"type": "object", "properties": {}},
    },
}


@pytest.mark.parametrize(
    ("listing", "expires_at", "server_index", "expected"),
    [
        (
            ToolListing([SEARCH], 60),
            1_800_000_000,
            0,
            _session(
                held=T1,
                expires_at=1_800_000_000,
                tools=[SEARCH_OF_0],
                tools_due_at=65.0,
            ),
        ),
        (
            ToolListing([NIHON, SEARCH], 3600),
            0,
            12,
            _session(
                held=T1,
                expires_at=0,
                tools=[NIHON_OF_12, SEARCH_OF_12],
                tools_due_at=3605.0,
            ),
        ),
        (
            ToolListing([], 60),
            101,
            0,
            _session(held=T1, expires_at=101, tools=[], tools_due_at=65.0),
        ),
    ],
)
def test_new_session(
    listing: ToolListing, expires_at: int, server_index: int, expected: Session
):
    session = new_session(
        listing, token=T1, expires_at=expires_at, server_index=server_index, now=5.0
    )

    assert session == expected


HAD = _session(held=T1, expires_at=101, tools=[{"had": 1}], tools_due_at=0.0)


@pytest.mark.parametrize(
    ("listing", "expected"),
    [
        (
            ToolListing([SEARCH], 300),
            _session(held=T1, expires_at=101, tools=[SEARCH_OF_12], tools_due_at=307.5),
        ),
        # The server gives none any more.
        (
            ToolListing([], 60),
            _session(held=T1, expires_at=101, tools=[], tools_due_at=67.5),
        ),
        # Not listed: it keeps those it had, and is due by the next check.
        (
            RuntimeError(),
            _session(held=T1, expires_at=101, tools=[{"had": 1}], tools_due_at=67.5),
        ),
    ],
)
def test_refreshed(listing: ToolListing | Exception, expected: Session):
    assert refreshed(HAD, listing, server_index=12, now=7.5) == expected


@pytest.mark.parametrize(
    ("server_name", "expected"),
    [
        (
            "GitHub",
            (
                ":warning: Authentication error for GitHub. "
                "Please visit the Home tab to re-authorize."
            ),
        ),
        (
            "日本: b",
            (
                ":warning: Authentication error for 日本: b. "
                "Please visit the Home tab to re-authorize."
            ),
        ),
    ],
)
def test_reauthorization_required_error(server_name: str, expected: str):
    assert str(reauthorization_required_error(server_name)) == expected


# One ID starts with the other, and servers of one name are many people's.
KEPT = {
    "U1": {"mail": _session(held="a"), "日本": _session(held="b")},
    "U12": {"mail": _session(held="c")},
    "U2": {},
}


# The sessions themselves are given, for one to be changed in them.
@pytest.mark.parametrize(
    ("user_id", "server_name", "expected"),
    [
        ("U1", "mail", KEPT["U1"]["mail"]),
        ("U1", "日本", KEPT["U1"]["日本"]),
        ("U12", "mail", KEPT["U12"]["mail"]),
        ("U12", "日本", None),
        ("U2", "mail", None),
        ("U3", "mail", None),
        ("", "", None),
    ],
)
def test_find_session(user_id: str, server_name: str, expected: Session | None):
    assert find_session(KEPT, user_id, server_name) is expected


@pytest.mark.parametrize(
    ("user_id", "expected"),
    [("U1", KEPT["U1"]), ("U12", KEPT["U12"]), ("U2", KEPT["U2"])],
)
def test_sessions_of(user_id: str, expected: dict[str, Session]):
    assert sessions_of(KEPT, user_id) is expected


@pytest.mark.parametrize(
    ("user_id", "expected"),
    [("U3", {}), ("U", {}), ("", {})],
)
def test_sessions_of_nobody_kept(user_id: str, expected: dict[str, Session]):
    assert sessions_of(KEPT, user_id) == expected
