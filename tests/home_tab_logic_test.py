from datetime import UTC, tzinfo
from zoneinfo import ZoneInfo

import pytest
from slack_sdk.models.blocks import ActionsBlock, HeaderBlock, SectionBlock
from slack_sdk.models.blocks.basic_components import MarkdownTextObject, PlainTextObject
from slack_sdk.models.blocks.block_elements import ButtonElement
from slack_sdk.models.views import View

from app.home_tab_logic import (
    PerUserServer,
    build_home_tab_blocks,
    build_home_tab_view,
    build_oauth_servers_section,
    build_shared_servers_section,
    error_to_show,
    extract_cancel_server_index,
    extract_disable_server_index,
    extract_enable_server_index,
    extract_server_index_from_action_id,
    format_server_display,
    format_timestamp,
    read_action_id,
    read_time_zone,
    read_user_id,
)
from app.mcp.config_logic import BearerServer, McpConfig, OAuthServer, SharedServer
from app.mcp.oauth_tools_logic import (
    OAUTH_URL_FETCHING,
    OAUTH_URL_PROCESSING,
    Session,
)
from app.mcp.sign_in_logic import SignInPrompt

NEW_YEAR = 1640995200  # 2022-01-01 00:00:00 UTC
SUMMER = 1656633600  # 2022-07-01 00:00:00 UTC
TOKYO = ZoneInfo("Asia/Tokyo")
NEW_YORK = ZoneInfo("America/New_York")


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # An event names the user by the ID, a press by an object.
        ({"type": "app_home_opened", "user": "U1"}, "U1"),
        ({"user": "W1"}, "W1"),
        ({"type": "block_actions", "user": {"id": "U1", "username": "ann"}}, "U1"),
        ({}, None),
        ({"user": None}, None),
        ({"user": ""}, None),
        ({"user": 1}, None),
        ({"user": ["U1"]}, None),
        ({"user": {}}, None),
        ({"user": {"id": None}}, None),
        ({"user": {"id": ""}}, None),
        ({"user": {"id": 1}}, None),
    ],
)
def test_read_user_id(body: dict, expected: str | None):
    assert read_user_id(body) == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            {"actions": [{"type": "button", "action_id": "enable_mcp_oauth_0"}]},
            "enable_mcp_oauth_0",
        ),
        ({"actions": [{"action_id": "first"}, {"action_id": "second"}]}, "first"),
        ({"actions": [{"action_id": ""}]}, ""),
        ({}, ""),
        ({"actions": None}, ""),
        ({"actions": "x"}, ""),
        ({"actions": 1}, ""),
        ({"actions": {}}, ""),
        ({"actions": []}, ""),
        ({"actions": [None]}, ""),
        ({"actions": ["x"]}, ""),
        ({"actions": [{}]}, ""),
        ({"actions": [{"action_id": 1}]}, ""),
    ],
)
def test_read_action_id(body: dict, expected: str):
    assert read_action_id(body) == expected


@pytest.mark.parametrize(
    ("action_id", "action_prefix", "expected"),
    [
        ("enable_0", "enable_", 0),
        ("enable_10", "enable_", 10),
        # The prefix holds a number of its own.
        ("a_1_123", "a_1_", 123),
        ("日本2", "日本", 2),
    ],
)
def test_extract_server_index_from_action_id(
    action_id: str, action_prefix: str, expected: int
):
    assert extract_server_index_from_action_id(action_id, action_prefix) == expected


@pytest.mark.parametrize(
    "action_id",
    [
        "enable_",
        "enable_x",
        "enable_1.5",
        "disable_1",
        "",
        # Python reads no whole number of more than 4,300 digits.
        pytest.param("enable_" + "9" * 5000, id="5000 digits"),
    ],
)
def test_extract_server_index_from_an_action_id_without_one(action_id: str):
    read = extract_server_index_from_action_id(action_id, "enable_")

    assert isinstance(read, ValueError)


@pytest.mark.parametrize(
    ("action_id", "expected"),
    [("enable_mcp_oauth_0", 0), ("enable_mcp_oauth_11", 11)],
)
def test_extract_enable_server_index(action_id: str, expected: int):
    assert extract_enable_server_index(action_id) == expected


@pytest.mark.parametrize(
    ("action_id", "expected"),
    [("disable_mcp_oauth_0", 0), ("disable_mcp_oauth_11", 11)],
)
def test_extract_disable_server_index(action_id: str, expected: int):
    assert extract_disable_server_index(action_id) == expected


@pytest.mark.parametrize(
    ("action_id", "expected"),
    [("cancel_mcp_oauth_0", 0), ("cancel_mcp_oauth_11", 11)],
)
def test_extract_cancel_server_index(action_id: str, expected: int):
    assert extract_cancel_server_index(action_id) == expected


@pytest.mark.parametrize(
    ("user", "expected"),
    [
        ({"name": "ann", "tz": "Asia/Tokyo"}, "Asia/Tokyo"),
        ({"tz": "UTC"}, "UTC"),
        ({"name": "ann"}, None),
        ({"tz": None}, None),
        ({"tz": ""}, None),
        ({"tz": 9}, None),
        ({"tz": ["UTC"]}, None),
        # Slack could not be asked, or gave no user.
        (None, None),
        ("ann", None),
        (["tz"], None),
        (1, None),
    ],
)
def test_read_time_zone(user: object, expected: str | None):
    assert read_time_zone(user) == expected


@pytest.mark.parametrize(
    ("timestamp", "user_tz", "expected"),
    [
        (0, UTC, "00:00:00"),
        (-1, UTC, "23:59:59"),
        (NEW_YEAR + 59, UTC, "00:00:59"),
        (NEW_YEAR + 60, UTC, "00:01:00"),
        (NEW_YEAR + 3599, UTC, "00:59:59"),
        (NEW_YEAR + 3600, UTC, "01:00:00"),
        (NEW_YEAR + 12 * 3600, UTC, "12:00:00"),
        (NEW_YEAR + 86399, UTC, "23:59:59"),
        (NEW_YEAR, TOKYO, "09:00:00"),
        (SUMMER, TOKYO, "09:00:00"),
        # Summer time.
        (NEW_YEAR, NEW_YORK, "19:00:00"),
        (SUMMER, NEW_YORK, "20:00:00"),
        # The last second of the year 9999 in UTC is past it in Tokyo.
        (253402300799, UTC, "23:59:59"),
        (253402300799, TOKYO, ""),
        # What is no time.
        ("invalid", UTC, ""),
        (None, UTC, ""),
        (float("nan"), UTC, ""),
        (10**15, UTC, ""),
        (-(10**15), UTC, ""),
        (10**30, UTC, ""),
    ],
)
def test_format_timestamp(timestamp: int, user_tz: tzinfo, expected: str):
    assert format_timestamp(timestamp, user_tz) == expected


@pytest.mark.parametrize(
    ("server_name", "is_enabled", "expires_at", "user_tz", "expected"),
    [
        ("GitHub", False, None, UTC, "GitHub"),
        ("GitHub", False, NEW_YEAR, UTC, "GitHub"),
        ("GitHub", True, None, UTC, "*GitHub*"),
        ("GitHub", True, NEW_YEAR, UTC, "*GitHub* (expires at 00:00:00)"),
        ("日本", True, NEW_YEAR, TOKYO, "*日本* (expires at 09:00:00)"),
        ("a*b", True, NEW_YEAR, NEW_YORK, "*a*b* (expires at 19:00:00)"),
    ],
)
def test_format_server_display(
    server_name: str,
    is_enabled: bool,
    expires_at: int | None,
    user_tz: tzinfo,
    expected: str,
):
    shown = format_server_display(server_name, is_enabled, expires_at, user_tz)

    assert shown == expected


# --- the blocks ---------------------------------------------------------------


def _text(text: str) -> SectionBlock:
    return SectionBlock(text=MarkdownTextObject(text=text))


def _header(text: str) -> HeaderBlock:
    return HeaderBlock(text=PlainTextObject(text=text))


def _button(label: str, action_id: str, style: str | None = None) -> ActionsBlock:
    return ActionsBlock(
        elements=[
            ButtonElement(
                text=PlainTextObject(text=label), action_id=action_id, style=style
            )
        ]
    )


def _shared(name: str) -> SharedServer:
    return {"name": name, "url": "http://test", "upload_files": False}


def _bearer(name: str) -> BearerServer:
    return {
        "name": name,
        "url": "http://test",
        "upload_files": False,
        "token_env": "BEARER_TOKEN",
    }


def _oauth(name: str) -> OAuthServer:
    return {
        "name": name,
        "url": "http://test",
        "upload_files": False,
        "agentcore_provider": "github",
        "scopes": [],
        "additional_headers": {},
    }


def _config(
    no_auth_servers: list[SharedServer],
    bearer_servers: list[BearerServer],
    oauth_servers: list[OAuthServer],
) -> McpConfig:
    return {
        "no_auth_servers": no_auth_servers,
        "bearer_servers": bearer_servers,
        "oauth_servers": oauth_servers,
        "auth_session_duration_minutes": 30,
        "workload_name": "Collmbo",
        "agentcore_region": "us-west-2",
        "oauth_callback_url": "",
        "problems": [],
    }


def _session(expires_at: int) -> Session:
    return {"token": "s-1", "expires_at": expires_at, "tools": [], "tools_due_at": 0.0}


LINK = SignInPrompt("https://auth.example.com/authorize?a=1&b=<2>", "e9f0a1b2")


@pytest.mark.parametrize(
    ("mcp_servers", "expected"),
    [
        ([], [_header("👥 Shared MCP Servers"), _text("No servers configured.")]),
        (
            [_shared("GitHub"), _bearer("日本"), _shared("<x>")],
            [
                _header("👥 Shared MCP Servers"),
                _text("*GitHub*"),
                _text("*日本*"),
                _text("*<x>*"),
            ],
        ),
    ],
)
def test_build_shared_servers_section(
    mcp_servers: list[SharedServer], expected: list[object]
):
    assert build_shared_servers_section(mcp_servers) == expected


@pytest.mark.parametrize(
    ("mcp_servers", "user_tz", "expected"),
    [
        (
            [PerUserServer(0, "GitHub", sign_in=None, session=None)],
            UTC,
            [
                _header("👤 Per-User MCP Servers"),
                _text("GitHub"),
                _button("Enable", "enable_mcp_oauth_0", "primary"),
            ],
        ),
        # The authorization link is being made.
        (
            [PerUserServer(0, "GitHub", SignInPrompt(OAUTH_URL_PROCESSING), None)],
            UTC,
            [
                _header("👤 Per-User MCP Servers"),
                _text("GitHub"),
                _text("⏳ Please wait..."),
                _button("Cancel", "cancel_mcp_oauth_0"),
            ],
        ),
        (
            [PerUserServer(0, "GitHub", LINK, None)],
            UTC,
            [
                _header("👤 Per-User MCP Servers"),
                _text("GitHub"),
                _text(
                    "🔗 <https://auth.example.com/authorize?a=1&b=<2>"
                    "|Click to authorize> / Code: `e9f0a1b2`"
                ),
                _button("Cancel", "cancel_mcp_oauth_0"),
            ],
        ),
        # The person has signed in, and the tools are not there yet.
        (
            [PerUserServer(0, "GitHub", SignInPrompt(OAUTH_URL_FETCHING), None)],
            UTC,
            [
                _header("👤 Per-User MCP Servers"),
                _text("GitHub"),
                _text("⏳ Fetching tools..."),
            ],
        ),
        (
            [PerUserServer(0, "GitHub", None, _session(NEW_YEAR))],
            TOKYO,
            [
                _header("👤 Per-User MCP Servers"),
                _text("*GitHub* (expires at 09:00:00)"),
                _button("Disable", "disable_mcp_oauth_0"),
            ],
        ),
        (
            [PerUserServer(0, "GitHub", None, _session(0))],
            UTC,
            [
                _header("👤 Per-User MCP Servers"),
                _text("*GitHub*"),
                _button("Disable", "disable_mcp_oauth_0"),
            ],
        ),
        # A session comes before a sign-in.
        (
            [PerUserServer(0, "GitHub", LINK, _session(NEW_YEAR))],
            UTC,
            [
                _header("👤 Per-User MCP Servers"),
                _text("*GitHub* (expires at 00:00:00)"),
                _button("Disable", "disable_mcp_oauth_0"),
            ],
        ),
        # Each server shows its own state.
        (
            [
                PerUserServer(0, "GitHub", None, _session(NEW_YEAR)),
                PerUserServer(1, "日本", LINK, None),
                PerUserServer(2, "<x>", None, None),
            ],
            UTC,
            [
                _header("👤 Per-User MCP Servers"),
                _text("*GitHub* (expires at 00:00:00)"),
                _button("Disable", "disable_mcp_oauth_0"),
                _text("日本"),
                _text(
                    "🔗 <https://auth.example.com/authorize?a=1&b=<2>"
                    "|Click to authorize> / Code: `e9f0a1b2`"
                ),
                _button("Cancel", "cancel_mcp_oauth_1"),
                _text("<x>"),
                _button("Enable", "enable_mcp_oauth_2", "primary"),
            ],
        ),
    ],
)
def test_build_oauth_servers_section(
    mcp_servers: list[PerUserServer], user_tz: tzinfo, expected: list[object]
):
    assert build_oauth_servers_section(mcp_servers, user_tz) == expected


@pytest.mark.parametrize(
    ("mcp_config", "sign_ins", "sessions", "error_message", "expected"),
    [
        (
            _config([], [], []),
            {},
            {},
            None,
            [_header("👥 Shared MCP Servers"), _text("No servers configured.")],
        ),
        # The servers that need no auth come before those with a token.
        (
            _config([_shared("Open")], [_bearer("Held")], []),
            {},
            {},
            None,
            [_header("👥 Shared MCP Servers"), _text("*Open*"), _text("*Held*")],
        ),
        # The per-user servers are numbered among themselves.
        (
            _config([_shared("Open")], [], [_oauth("GitHub"), _oauth("Jira")]),
            {"Jira": SignInPrompt(OAUTH_URL_PROCESSING)},
            {"GitHub": _session(NEW_YEAR)},
            None,
            [
                _header("👥 Shared MCP Servers"),
                _text("*Open*"),
                _header("👤 Per-User MCP Servers"),
                _text("*GitHub* (expires at 09:00:00)"),
                _button("Disable", "disable_mcp_oauth_0"),
                _text("Jira"),
                _text("⏳ Please wait..."),
                _button("Cancel", "cancel_mcp_oauth_1"),
            ],
        ),
        # What is held for a server no longer configured is not shown.
        (
            _config([], [], [_oauth("GitHub")]),
            {"Gone": LINK},
            {"Gone too": _session(NEW_YEAR)},
            None,
            [
                _header("👥 Shared MCP Servers"),
                _text("No servers configured."),
                _header("👤 Per-User MCP Servers"),
                _text("GitHub"),
                _button("Enable", "enable_mcp_oauth_0", "primary"),
            ],
        ),
        # An error is told above the rest.
        (
            _config([_shared("Open")], [], []),
            {},
            {},
            "日本 *x*",
            [
                _text(":warning: *Error:* 日本 *x*"),
                _header("👥 Shared MCP Servers"),
                _text("*Open*"),
            ],
        ),
        (
            _config([_shared("Open")], [], []),
            {},
            {},
            "",
            [_header("👥 Shared MCP Servers"), _text("*Open*")],
        ),
    ],
)
def test_build_home_tab_blocks(
    mcp_config: McpConfig,
    sign_ins: dict[str, SignInPrompt],
    sessions: dict[str, Session],
    error_message: str | None,
    expected: list[object],
):
    blocks = build_home_tab_blocks(mcp_config, sign_ins, sessions, TOKYO, error_message)

    assert blocks == expected


CONFIG = _config([_shared("Open")], [], [_oauth("GitHub"), _oauth("Jira")])
SIGN_INS = {"Jira": SignInPrompt(OAUTH_URL_PROCESSING)}
SESSIONS = {"GitHub": _session(NEW_YEAR)}


@pytest.mark.parametrize(
    ("error_message", "expected"),
    [
        (
            None,
            View(
                type="home",
                blocks=[
                    _header("👥 Shared MCP Servers"),
                    _text("*Open*"),
                    _header("👤 Per-User MCP Servers"),
                    _text("*GitHub* (expires at 09:00:00)"),
                    _button("Disable", "disable_mcp_oauth_0"),
                    _text("Jira"),
                    _text("⏳ Please wait..."),
                    _button("Cancel", "cancel_mcp_oauth_1"),
                ],
            ),
        ),
        (
            "It broke.",
            View(
                type="home",
                blocks=[
                    _text(":warning: *Error:* It broke."),
                    _header("👥 Shared MCP Servers"),
                    _text("*Open*"),
                    _header("👤 Per-User MCP Servers"),
                    _text("*GitHub* (expires at 09:00:00)"),
                    _button("Disable", "disable_mcp_oauth_0"),
                    _text("Jira"),
                    _text("⏳ Please wait..."),
                    _button("Cancel", "cancel_mcp_oauth_1"),
                ],
            ),
        ),
    ],
)
def test_build_home_tab_view(error_message: str | None, expected: View):
    view = build_home_tab_view(CONFIG, SIGN_INS, SESSIONS, TOKYO, error_message)

    assert view == expected


@pytest.mark.parametrize(
    ("done", "expected"),
    [
        (None, None),
        # What it was stays in the log.
        (
            RuntimeError("s-1"),
            "A system error occurred. Please contact your administrator.",
        ),
        (
            TimeoutError(),
            "A system error occurred. Please contact your administrator.",
        ),
    ],
)
def test_error_to_show(done: Exception | None, expected: str | None):
    assert error_to_show(done) == expected
