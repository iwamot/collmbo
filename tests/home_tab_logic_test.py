from copy import deepcopy
from itertools import product

import pytest
from slack_sdk.models.blocks import ActionsBlock, HeaderBlock, SectionBlock
from slack_sdk.models.blocks.basic_components import MarkdownTextObject, PlainTextObject
from slack_sdk.models.blocks.block_elements import ButtonElement
from slack_sdk.models.views import View

from app.home_tab_logic import (
    build_home_tab_blocks,
    build_home_tab_view,
    extract_cancel_server_index,
    extract_disable_server_index,
    extract_enable_server_index,
    format_timestamp,
)
from app.mcp.oauth_control_service import OAUTH_URL_PROCESSING


@pytest.mark.parametrize(
    "expires_at_timestamp, user_tz, expected",
    [
        (1640995200, "UTC", "00:00:00"),  # 2022-01-01 00:00:00 UTC
        (1640995200, "America/New_York", "19:00:00"),  # 2021-12-31 19:00:00 EST
        (1640995200, "Asia/Tokyo", "09:00:00"),  # 2022-01-01 09:00:00 JST
        (1640995200, "invalid_timezone", "00:00:00"),  # fallback to UTC
        (-1, "UTC", "23:59:59"),  # 1969-12-31 23:59:59 UTC
        ("invalid", "UTC", ""),  # invalid timestamp type
    ],
)
def test_format_timestamp(expires_at_timestamp, user_tz, expected):
    result = format_timestamp(expires_at_timestamp, user_tz)

    assert result == expected


def test_build_home_tab_blocks_with_error_message():
    mcp_config = {}
    user_oauth_urls = {}
    user_oauth_verification_codes = {}
    user_oauth_sessions = {}
    user_oauth_tools = {}
    user_tz = "UTC"
    error_message = "Test error message"

    result = build_home_tab_blocks(
        mcp_config,
        user_oauth_urls,
        user_oauth_verification_codes,
        user_oauth_sessions,
        user_oauth_tools,
        user_tz,
        error_message,
    )

    expected = [
        SectionBlock(
            text=MarkdownTextObject(text=":warning: *Error:* Test error message")
        )
    ]

    assert result == expected


def test_build_home_tab_view_with_error_message():
    mcp_config = {}
    user_oauth_urls = {}
    user_oauth_verification_codes = {}
    user_oauth_sessions = {}
    user_oauth_tools = {}
    user_tz = "UTC"
    error_message = "Test error message"

    result = build_home_tab_view(
        mcp_config,
        user_oauth_urls,
        user_oauth_verification_codes,
        user_oauth_sessions,
        user_oauth_tools,
        user_tz,
        error_message,
    )

    expected = View(
        type="home",
        blocks=[
            SectionBlock(
                text=MarkdownTextObject(text=":warning: *Error:* Test error message")
            )
        ],
    )

    assert result == expected


# --- the Home tab, for every server layout and per-user state ------------------

# What Collmbo may hold for one person and one per-user server: an
# authorization URL (or the mark that one is being made), its verification
# code, a session, and the tools fetched with it. None is nothing held.
URLS = [None, OAUTH_URL_PROCESSING, "https://auth.example.com/authorize?a=1&b=<2>"]
CODES = [None, "", "e9f0a1b2"]
SESSIONS = [None, {}, {"expires_at": None}, {"expires_at": 1640995200}]
TOOLS = [None, [], [{"name": "a"}]]
STATES = list(product(URLS, CODES, SESSIONS, TOOLS))
# 1640995200 is 2022-01-01 00:00:00 UTC; a zone Collmbo cannot find is UTC.
EXPIRY = {"UTC": "00:00:00", "Asia/Tokyo": "09:00:00", "Nowhere/Invalid": "00:00:00"}
NAMES = ["GitHub", "a*b", "日本", "<x>", "Atlassian", "S"]


def _text(text: str) -> SectionBlock:
    return SectionBlock(text=MarkdownTextObject(text=text))


def _button(label: str, action_id: str, style: str | None = None) -> ActionsBlock:
    return ActionsBlock(
        elements=[
            ButtonElement(
                text=PlainTextObject(text=label), action_id=action_id, style=style
            )
        ]
    )


def _per_user_blocks(index: int, name: str, state: tuple, tz: str) -> list:
    """
    One per-user server: its name, bold once it is usable, then what the
    person can do — disable it, wait for its tools, open the authorization
    link (unless it is still being made) or cancel, or enable it.
    """
    url, code, session, tools = state
    if session is not None and tools is not None:
        expiry = f" (expires at {EXPIRY[tz]})" if session.get("expires_at") else ""
        return [
            _text(f"*{name}*{expiry}"),
            _button("Disable", f"disable_mcp_oauth_{index}"),
        ]
    if session is not None:
        return [_text(name), _text("⏳ Fetching tools...")]
    if url == OAUTH_URL_PROCESSING:
        return [
            _text(name),
            _text("⏳ Please wait..."),
            _button("Cancel", f"cancel_mcp_oauth_{index}"),
        ]
    if url is not None:
        return [
            _text(name),
            _text(f"🔗 <{url}|Click to authorize> / Code: `{code or ''}`"),
            _button("Cancel", f"cancel_mcp_oauth_{index}"),
        ]
    return [_text(name), _button("Enable", f"enable_mcp_oauth_{index}", "primary")]


def _expected(servers: list[dict], states: dict[str, tuple], tz: str) -> list:
    """
    The Home tab: the shared servers — those needing no auth, then those
    with a bearer token, each in config order — and then the per-user ones,
    numbered in config order among themselves.
    """
    shared = [s["name"] for s in servers if s["auth_type"] == "none"] + [
        s["name"] for s in servers if s["auth_type"] == "bearer"
    ]
    blocks: list = [HeaderBlock(text=PlainTextObject(text="👥 Shared MCP Servers"))]
    blocks += [_text(f"*{name}*") for name in shared] or [
        _text("No servers configured.")
    ]
    per_user = [s["name"] for s in servers if s["auth_type"] == "user_federation"]
    if per_user:
        blocks.append(HeaderBlock(text=PlainTextObject(text="👤 Per-User MCP Servers")))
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


def _held(states: dict[str, tuple]) -> tuple[dict, dict, dict, dict]:
    """What Collmbo holds for the person, by server name."""
    held: tuple[dict, dict, dict, dict] = ({}, {}, {}, {})
    for name, state in states.items():
        for kept, value in zip(held, state, strict=True):
            if value is not None:
                kept[name] = value
    return held


def _check(servers: list[dict], states: dict[str, tuple], tz: str) -> None:
    config = {"servers": servers}
    urls, codes, sessions, tools = _held(states)
    given = deepcopy((config, urls, codes, sessions, tools))
    view = build_home_tab_view(config, urls, codes, sessions, tools, tz)
    assert view == View(type="home", blocks=_expected(servers, states, tz)), (
        servers,
        states,
        tz,
    )
    assert (config, urls, codes, sessions, tools) == given


def test_a_per_user_server_shows_what_the_person_can_do_in_every_state():
    for state, tz in product(STATES, EXPIRY):
        _check([_server("GitHub", "user_federation")], {"GitHub": state}, tz)


def test_servers_are_grouped_and_numbered_in_every_layout():
    for size in range(5):
        for kinds in product(["none", "bearer", "user_federation"], repeat=size):
            servers = [
                _server(name, kind) for name, kind in zip(NAMES, kinds, strict=False)
            ]
            per_user = [
                s["name"] for s in servers if s["auth_type"] == "user_federation"
            ]
            # Each server in a different state, shifted through all of them.
            for shift in range(0, len(STATES), 5):
                states = {
                    name: STATES[(shift + 7 * i) % len(STATES)]
                    for i, name in enumerate(per_user)
                }
                _check(servers, states, "UTC")


def test_a_button_names_the_server_it_was_built_for():
    for index in [0, 1, 2, 9, 10, 11, 123]:
        assert extract_enable_server_index(f"enable_mcp_oauth_{index}") == index
        assert extract_disable_server_index(f"disable_mcp_oauth_{index}") == index
        assert extract_cancel_server_index(f"cancel_mcp_oauth_{index}") == index
