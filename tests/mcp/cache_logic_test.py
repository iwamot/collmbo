"""
Tests for keeping MCP tool listings between sessions.
"""

import itertools

from app.mcp.cache_logic import (
    LONGEST_LISTING_SECONDS,
    SHORTEST_LISTING_SECONDS,
    UNHINTED_LISTING_SECONDS,
    cache_partition,
    listing_lifetime_seconds,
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


def test_a_listing_without_a_lifetime_stays_fresh_for_an_hour():
    assert listing_lifetime_seconds(None) == UNHINTED_LISTING_SECONDS


def test_a_listing_stays_fresh_for_its_lifetime_within_the_bounds():
    for ttl_ms in TTLS:
        seconds = listing_lifetime_seconds(ttl_ms)
        assert SHORTEST_LISTING_SECONDS <= seconds <= LONGEST_LISTING_SECONDS
        # Never past the lifetime the server gave, unless that is shorter
        # than the shortest.
        assert seconds * 1000 <= max(ttl_ms, SHORTEST_LISTING_SECONDS * 1000)
        # And not a whole second short of it, unless that is longer than
        # the longest.
        assert (seconds + 1) * 1000 > min(ttl_ms, LONGEST_LISTING_SECONDS * 1000)
    for shorter, longer in itertools.pairwise(TTLS):
        assert listing_lifetime_seconds(shorter) <= listing_lifetime_seconds(longer)
