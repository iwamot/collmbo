"""
Tests for keeping MCP tool listings between sessions.
"""

import itertools

from mcp.types import ListToolsResult

from app.mcp.cache_logic import (
    LONGEST_LISTING_SECONDS,
    SHORTEST_LISTING_SECONDS,
    UNHINTED_LISTING_SECONDS,
    ToolListing,
    cache_partition,
    due_at,
    listing_lifetime_seconds,
    listing_of,
    retry_at,
    stated_ttl_ms,
)

AUTH_TYPES = ["none", "bearer", "user_federation"]
# Names that a careless join would run together.
NAMES = ["", "a", "a:b", "a,b", '"', "[]", "null", "none", "日本"]
USERS = [None, "", "U1", "U2", "a:b", "null"]


def _credential(auth_type: str, name: str, user: str | None) -> tuple:
    """What a credential is: the user counts only for user_federation."""
    return (auth_type, name, user if auth_type == "user_federation" else None)


def test_partitions_are_equal_exactly_when_the_credentials_are():
    cases = list(itertools.product(AUTH_TYPES, NAMES, USERS))
    for a, b in itertools.product(cases, repeat=2):
        same = _credential(*a) == _credential(*b)
        assert (cache_partition(*a) == cache_partition(*b)) is same, (a, b)


TTLS = [
    0,
    1,
    999,
    1_000,
    59_999,
    60_000,
    60_999,
    61_000,
    3_600_000,
    86_399_999,
    86_400_000,
    86_400_001,
    10**15,
]


def test_a_listing_stays_fresh_for_its_lifetime_within_the_bounds():
    for ttl_ms in [None, *TTLS]:
        seconds = listing_lifetime_seconds(ttl_ms)
        if ttl_ms is None:
            # The server gave none.
            assert seconds == UNHINTED_LISTING_SECONDS
            continue
        assert SHORTEST_LISTING_SECONDS <= seconds <= LONGEST_LISTING_SECONDS
        # Never past the lifetime the server gave, unless that is shorter
        # than the shortest.
        assert seconds * 1000 <= max(ttl_ms, SHORTEST_LISTING_SECONDS * 1000)
        # And not a whole second short of it, unless that is longer than
        # the longest.
        assert (seconds + 1) * 1000 > min(ttl_ms, LONGEST_LISTING_SECONDS * 1000)
    for shorter, longer in itertools.pairwise(TTLS):
        assert listing_lifetime_seconds(shorter) <= listing_lifetime_seconds(longer)


def test_the_lifetime_read_is_the_one_the_server_sent():
    for ttl_ms, cursor in itertools.product([None, *TTLS], [None, "c1"]):
        sent: dict = {"tools": []}
        if cursor is not None:
            sent["nextCursor"] = cursor
        if ttl_ms is not None:
            sent["ttlMs"] = ttl_ms
        assert stated_ttl_ms(ListToolsResult.model_validate(sent)) == ttl_ms, sent


def test_a_server_that_failed_is_asked_again_as_soon_as_any_is():
    for now in (0.0, 0.5, 1e6):
        soonest = min(listing_lifetime_seconds(ttl_ms) for ttl_ms in TTLS)
        assert retry_at(now) == now + soonest
        for lifetime in (soonest, 3600, 86400, 86401, 10**400):
            due = due_at(ToolListing([], lifetime), now)
            assert due == now + min(lifetime, 86400)


def test_a_listing_is_every_page_in_order_fresh_as_the_first_says():
    pages = [
        ListToolsResult.model_validate(
            {
                "tools": [{"name": name, "inputSchema": {}} for name in names],
                "ttlMs": ttl_ms,
            }
        )
        for names, ttl_ms in (([], 60_000), (["a"], 120_000), (["b", "a"], 180_000))
    ]
    for size in range(1, 4):
        for picked in itertools.permutations(pages, size):
            given = [page.model_copy(deep=True) for page in picked]
            listing = listing_of(picked)
            assert [tool.name for tool in listing.tools] == [
                tool.name for page in given for tool in page.tools
            ]
            assert listing.lifetime_seconds * 1000 == given[0].ttl_ms
            assert list(picked) == given
    # A listing of no page has no tools, and says nothing of how long.
    assert listing_of([]) == ToolListing([], listing_lifetime_seconds(None))
