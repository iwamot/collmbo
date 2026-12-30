"""
Tests for keeping MCP tool listings between sessions.
"""

import pytest
from mcp.types import ListToolsResult, Tool

from app.mcp.cache_logic import (
    ToolListing,
    cache_partition,
    due_at,
    listing_lifetime_seconds,
    listing_of,
    retry_at,
    stated_ttl_ms,
)


@pytest.mark.parametrize(
    ("auth_type", "server_name", "user_id", "expected"),
    [
        ("none", "a", None, '["none", "a", null]'),
        ("bearer", "a", None, '["bearer", "a", null]'),
        # The user counts only where each signs in.
        ("none", "a", "U1", '["none", "a", null]'),
        ("bearer", "a", "U1", '["bearer", "a", null]'),
        ("user_federation", "a", "U1", '["user_federation", "a", "U1"]'),
        ("user_federation", "a", "U2", '["user_federation", "a", "U2"]'),
        # A user named by nothing is not one named "" or "null".
        ("user_federation", "a", None, '["user_federation", "a", null]'),
        ("user_federation", "a", "", '["user_federation", "a", ""]'),
        ("user_federation", "a", "null", '["user_federation", "a", "null"]'),
        # Names that a careless join would run together.
        ("user_federation", "a:b", "U1", '["user_federation", "a:b", "U1"]'),
        ("user_federation", "a", "b:U1", '["user_federation", "a", "b:U1"]'),
        ("user_federation", 'a", "b', "c", '["user_federation", "a\\", \\"b", "c"]'),
        ("user_federation", "a", 'b", "c', '["user_federation", "a", "b\\", \\"c"]'),
        ("none", "", None, '["none", "", null]'),
        ("none", "none", None, '["none", "none", null]'),
        ("none", "日本", None, '["none", "\\u65e5\\u672c", null]'),
    ],
)
def test_cache_partition(
    auth_type: str, server_name: str, user_id: str | None, expected: str
):
    assert cache_partition(auth_type, server_name, user_id) == expected


@pytest.mark.parametrize(
    ("ttl_ms", "expected"),
    [
        # The server gave none.
        (None, 3600),
        # A minute at least.
        (0, 60),
        (1, 60),
        (59_999, 60),
        (60_000, 60),
        # Never past the lifetime the server gave.
        (60_999, 60),
        (61_000, 61),
        (3_600_000, 3600),
        # A day at most.
        (86_399_999, 86_399),
        (86_400_000, 86_400),
        (86_401_000, 86_400),
        (10**15, 86_400),
    ],
)
def test_listing_lifetime_seconds(ttl_ms: int | None, expected: int):
    assert listing_lifetime_seconds(ttl_ms) == expected


def _listing(sent: dict) -> ListToolsResult:
    return ListToolsResult.model_validate(sent)


@pytest.mark.parametrize(
    ("listing", "expected"),
    [
        (_listing({"tools": [], "ttlMs": 60_000}), 60_000),
        (_listing({"tools": [], "ttlMs": 60_000, "nextCursor": "c1"}), 60_000),
        # Stale at once, which is not the same as saying nothing.
        (_listing({"tools": [], "ttlMs": 0}), 0),
        (_listing({"tools": []}), None),
        (_listing({"tools": [], "nextCursor": "c1"}), None),
    ],
)
def test_stated_ttl_ms(listing: ListToolsResult, expected: int | None):
    assert stated_ttl_ms(listing) == expected


@pytest.mark.parametrize(
    ("listing", "now", "expected"),
    [
        (ToolListing([], 60), 0.0, 60.0),
        (ToolListing([], 3600), 0.5, 3600.5),
        (ToolListing([], 86_400), 1e6, 1_086_400.0),
        # A day off at most.
        (ToolListing([], 86_401), 1e6, 1_086_400.0),
        (ToolListing([], 10**400), 0.5, 86_400.5),
    ],
)
def test_due_at(listing: ToolListing, now: float, expected: float):
    assert due_at(listing, now) == expected


@pytest.mark.parametrize(
    ("now", "expected"), [(0.0, 60.0), (0.5, 60.5), (1e6, 1_000_060.0)]
)
def test_retry_at(now: float, expected: float):
    assert retry_at(now) == expected


A = Tool(name="a", input_schema={})
B = Tool(name="b", input_schema={})


@pytest.mark.parametrize(
    ("pages", "expected"),
    [
        ([ListToolsResult(tools=[A], ttl_ms=120_000)], ToolListing([A], 120)),
        # Every page in order, fresh as the first says.
        (
            [
                ListToolsResult(tools=[B, A], ttl_ms=180_000),
                ListToolsResult(tools=[], ttl_ms=60_000),
                ListToolsResult(tools=[A], ttl_ms=120_000),
            ],
            ToolListing([B, A, A], 180),
        ),
        (
            [ListToolsResult(tools=[], ttl_ms=60_000), ListToolsResult(tools=[A])],
            ToolListing([A], 60),
        ),
        (
            [ListToolsResult(tools=[A]), ListToolsResult(tools=[B], ttl_ms=60_000)],
            ToolListing([A, B], 3600),
        ),
        ([], ToolListing([], 3600)),
    ],
)
def test_listing_of(pages: list[ListToolsResult], expected: ToolListing):
    assert listing_of(pages) == expected
