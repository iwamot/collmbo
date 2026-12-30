from collections.abc import Callable
from copy import deepcopy
from datetime import UTC, tzinfo
from itertools import product
from zoneinfo import ZoneInfo

import pytest
from slack_sdk.models.blocks import ActionsBlock, HeaderBlock, SectionBlock
from slack_sdk.models.blocks.basic_components import MarkdownTextObject, PlainTextObject
from slack_sdk.models.blocks.block_elements import ButtonElement
from slack_sdk.models.views import View

from app.home_tab_logic import (
    SYSTEM_ERROR_TEXT,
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
from app.mcp.config_logic import McpConfig, SharedServer, read_config
from app.mcp.oauth_tools_logic import (
    OAUTH_URL_FETCHING,
    OAUTH_URL_PROCESSING,
    Session,
)
from app.mcp.sign_in_logic import SignInPrompt

NEW_YEAR = 1640995200  # 2022-01-01 00:00:00 UTC
SUMMER = 1656633600  # 2022-07-01 00:00:00 UTC


def test_a_users_time_zone_is_read_where_slack_gives_one():
    # Slack could not be asked, or gave no user.
    for nobody in (None, "ann", ["tz"], 1):
        assert read_time_zone(nobody) is None
    for name, zone in product([{}, {"name": "ann"}], ["Asia/Tokyo", "UTC"]):
        assert read_time_zone({**name, "tz": zone}) == zone
        for none in ({}, {"tz": None}, {"tz": ""}, {"tz": 9}, {"tz": ["UTC"]}):
            assert read_time_zone({**name, **none}) is None


def test_a_time_is_the_clock_of_the_persons_time_zone():
    # Hours ahead of UTC in winter and in summer.
    zones = {
        "UTC": (0, 0),
        "Asia/Tokyo": (9, 9),
        "America/New_York": (-5, -4),
    }
    for zone, (winter, summer) in zones.items():
        for start, ahead in ((0, winter), (NEW_YEAR, winter), (SUMMER, summer)):
            for passed in (-1, 0, 1, 59, 60, 3599, 3600, 12 * 3600, 86399):
                minutes, seconds = divmod((passed + ahead * 3600) % 86400, 60)
                hours, minutes = divmod(minutes, 60)
                assert format_timestamp(start + passed, ZoneInfo(zone)) == (
                    f"{hours:02}:{minutes:02}:{seconds:02}"
                ), (zone, start, passed)


def test_what_is_no_time_shows_as_nothing():
    timestamps: list = ["invalid", None, 10**15, -(10**15), 10**30, float("nan")]
    # The last second a clock in UTC shows is past the last one in Tokyo.
    assert format_timestamp(253402300799, ZoneInfo("Asia/Tokyo")) == ""
    for timestamp, zone in product(timestamps, [UTC, ZoneInfo("Asia/Tokyo")]):
        assert format_timestamp(timestamp, zone) == "", (timestamp, zone)


# NEW_YEAR on each time zone's clock.
EXPIRY: dict[tzinfo, str] = {
    UTC: "00:00:00",
    ZoneInfo("Asia/Tokyo"): "09:00:00",
    ZoneInfo("America/New_York"): "19:00:00",
}
NAMES = ["GitHub", "a*b", "日本", "<x>", "Atlassian", "S"]


def test_only_a_usable_server_is_bold_with_when_its_session_ends():
    for name, enabled, expires_at, zone in product(
        NAMES, [False, True], [None, NEW_YEAR], EXPIRY
    ):
        shown = format_server_display(name, enabled, expires_at, zone)
        if not enabled:
            assert shown == name
        elif expires_at is None:
            assert shown == f"*{name}*"
        else:
            assert shown == f"*{name}* (expires at {EXPIRY[zone]})"


# --- the Home tab, for every server layout and per-user state ------------------

# What Collmbo may hold for one person and one per-user server: what a sign-in
# under way shows (an authorization URL and its verification code, the mark that
# they are being made, or the mark that the person has signed in and the tools
# are being fetched), and a session. None is nothing held.
SIGN_INS = [
    None,
    SignInPrompt(OAUTH_URL_PROCESSING),
    SignInPrompt(OAUTH_URL_FETCHING),
    SignInPrompt("https://auth.example.com/authorize?a=1&b=<2>", "e9f0a1b2"),
    SignInPrompt("https://auth.example.com/", ""),
]
SESSIONS: list[Session | None] = [
    None,
    {"token": "s-1", "expires_at": 0, "tools": [], "tools_due_at": 0.0},
    {"token": "s-1", "expires_at": NEW_YEAR, "tools": [], "tools_due_at": 0.0},
]
STATES = list(product(SIGN_INS, SESSIONS))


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


def _shared_blocks(names: list[str]) -> list:
    """The servers everyone can use, which are always usable."""
    return [
        _header("👥 Shared MCP Servers"),
        *([_text(f"*{name}*") for name in names] or [_text("No servers configured.")]),
    ]


def _per_user_blocks(index: int, name: str, state: tuple, tz: tzinfo) -> list:
    """
    One per-user server: its name, bold once it is usable, then what the
    person can do — disable it, wait for its tools, open the authorization
    link (unless it is still being made) or cancel, or enable it.
    """
    sign_in, session = state
    if session is not None:
        expiry = f" (expires at {EXPIRY[tz]})" if session["expires_at"] else ""
        return [
            _text(f"*{name}*{expiry}"),
            _button("Disable", f"disable_mcp_oauth_{index}"),
        ]
    if sign_in is None:
        return [_text(name), _button("Enable", f"enable_mcp_oauth_{index}", "primary")]
    if sign_in.url == OAUTH_URL_FETCHING:
        return [_text(name), _text("⏳ Fetching tools...")]
    shown = (
        "⏳ Please wait..."
        if sign_in.url == OAUTH_URL_PROCESSING
        else f"🔗 <{sign_in.url}|Click to authorize> / Code: `{sign_in.code}`"
    )
    return [_text(name), _text(shown), _button("Cancel", f"cancel_mcp_oauth_{index}")]


def test_the_shared_servers_are_listed_in_order_or_said_to_be_none():
    for size in range(4):
        for names in product(NAMES, repeat=size):
            servers: list[SharedServer] = [
                {"name": name, "url": "http://test", "upload_files": False}
                for name in names
            ]
            given = deepcopy(servers)
            assert build_shared_servers_section(servers) == _shared_blocks(list(names))
            assert servers == given


def test_a_per_user_server_shows_what_the_person_can_do_in_every_state():
    for (first, state), tz in product(enumerate(STATES), EXPIRY):
        # Two servers, so that neither shows the other's.
        states = [state, STATES[(first + 7) % len(STATES)]]
        servers = [
            PerUserServer(index=index, name=name, sign_in=sign_in, session=session)
            for index, (name, (sign_in, session)) in enumerate(
                zip(NAMES, states, strict=False)
            )
        ]
        given = deepcopy(servers)
        assert build_oauth_servers_section(servers, tz) == [
            _header("👤 Per-User MCP Servers"),
            *_per_user_blocks(0, NAMES[0], states[0], tz),
            *_per_user_blocks(1, NAMES[1], states[1], tz),
        ], (states, tz)
        assert servers == given


def _config(servers: list[dict]) -> McpConfig:
    return read_config({"servers": servers})


def _expected(servers: list[dict], states: dict[str, tuple], tz: tzinfo) -> list:
    """
    The Home tab: the shared servers — those needing no auth, then those
    with a bearer token, each in config order — and then the per-user ones,
    numbered in config order among themselves.
    """

    def named(auth_type: str) -> list[str]:
        return [s["name"] for s in servers if s["auth_type"] == auth_type]

    blocks = _shared_blocks(named("none") + named("bearer"))
    per_user = named("user_federation")
    if per_user:
        blocks.append(_header("👤 Per-User MCP Servers"))
    for index, name in enumerate(per_user):
        blocks += _per_user_blocks(index, name, states[name], tz)
    return blocks


def _server(name: str, auth_type: str) -> dict:
    extra = {
        "none": {},
        "bearer": {"token_env": "BEARER_TOKEN"},
        "user_federation": {"agentcore_provider": "github"},
    }[auth_type]
    return {"name": name, "url": "http://test", "auth_type": auth_type, **extra}


def _held(states: dict[str, tuple]) -> tuple[dict, dict]:
    """What Collmbo holds for the person, by server name."""
    held: tuple[dict, dict] = ({}, {})
    for name, state in states.items():
        for kept, value in zip(held, state, strict=True):
            if value is not None:
                kept[name] = value
    return held


def _homes(largest: int):
    """
    Every layout of up to so many servers, each per-user one in a different
    state, shifted through all of them.
    """
    for size in range(largest + 1):
        for kinds in product(["none", "bearer", "user_federation"], repeat=size):
            servers = [
                _server(name, kind) for name, kind in zip(NAMES, kinds, strict=False)
            ]
            per_user = [
                s["name"] for s in servers if s["auth_type"] == "user_federation"
            ]
            for shift, tz in zip(range(0, len(STATES), 5), [*EXPIRY] * 8, strict=False):
                yield (
                    servers,
                    {
                        name: STATES[(shift + 7 * i) % len(STATES)]
                        for i, name in enumerate(per_user)
                    },
                    tz,
                )


ERRORS = ["Test error message", "日本 *x*"]


@pytest.mark.parametrize("error", [None, "", *ERRORS])
def test_the_tab_groups_and_numbers_the_servers_below_the_error(
    error: str | None,
):
    for servers, states, tz in _homes(4 if error is None else 2):
        config = _config(servers)
        held = _held(states)
        given = deepcopy((config, held))
        assert build_home_tab_blocks(config, *held, tz, error) == [
            *([_text(f":warning: *Error:* {error}")] if error else []),
            *_expected(servers, states, tz),
        ], (servers, states, tz)
        assert (config, held) == given


@pytest.mark.parametrize("error", [None, *ERRORS])
def test_the_view_is_a_home_tab_of_those_blocks(error: str | None):
    for servers, states, tz in _homes(2):
        config = _config(servers)
        held = _held(states)
        given = deepcopy((config, held))
        assert build_home_tab_view(config, *held, tz, error) == View(
            type="home",
            blocks=[
                *([_text(f":warning: *Error:* {error}")] if error else []),
                *_expected(servers, states, tz),
            ],
        ), (servers, states, tz)
        assert (config, held) == given


INDEXES = [0, 1, 2, 9, 10, 11, 123]


@pytest.mark.parametrize(
    ("extract", "prefix"),
    [
        (extract_enable_server_index, "enable_mcp_oauth_"),
        (extract_disable_server_index, "disable_mcp_oauth_"),
        (extract_cancel_server_index, "cancel_mcp_oauth_"),
    ],
)
def test_a_button_names_the_server_it_was_built_for(
    extract: Callable[[str], int | ValueError], prefix: str
):
    for index in INDEXES:
        assert extract(f"{prefix}{index}") == index


def test_a_button_of_any_kind_names_its_server():
    for prefix, index in product(["enable_", "a_1_", "日本"], INDEXES):
        assert extract_server_index_from_action_id(f"{prefix}{index}", prefix) == index


def test_a_button_that_names_no_server_gives_the_error():
    for prefix, rest in product(["enable_", "日本"], ["", "x", "1.5", "9" * 5000]):
        read = extract_server_index_from_action_id(f"{prefix}{rest}", prefix)
        assert isinstance(read, ValueError), rest


def test_the_tab_tells_of_an_error_only_when_there_was_one():
    assert error_to_show(None) is None
    for error in (RuntimeError("s-1"), ValueError(""), TimeoutError()):
        # What it was stays in the log.
        assert error_to_show(error) == SYSTEM_ERROR_TEXT


def test_the_button_pressed_is_the_one_slack_tells_of():
    for action_id in ("enable_mcp_oauth_0", "", "日本"):
        action = {"type": "button", "action_id": action_id}
        for others in ([], [{"action_id": "other"}]):
            assert read_action_id({"actions": [action, *others]}) == action_id
    odd: list = [None, "x", 1, {}, [], [None], ["x"], [{}], [{"action_id": 1}]]
    for actions in odd:
        assert read_action_id({"actions": actions}) == ""
    assert read_action_id({}) == ""


def test_who_acted_on_the_tab_is_named_by_an_event_or_a_press():
    for user_id in ("U1", "W1"):
        # An event names the user by the ID, a press by an object.
        for user in (user_id, {"id": user_id, "username": "ann"}):
            assert read_user_id({"type": "x", "user": user}) == user_id
    odd: list = [None, "", 1, [], ["U1"], {}, {"id": None}, {"id": ""}, {"id": 1}]
    assert read_user_id({}) is None
    for user in odd:
        assert read_user_id({"user": user}) is None
