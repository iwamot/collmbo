"""
Pure logic for keeping MCP tool listings between sessions.

A server on protocol 2026-07-28 or later says how long its listing stays
fresh (`ttlMs`) and whether it may be shared beyond the credential that asked
for it (`cacheScope`). Collmbo keeps listings in the MCP SDK's response cache,
partitioned by credential, and refreshes each server's listing when it goes
stale.
"""

import json
from collections.abc import Sequence
from dataclasses import dataclass

from mcp.types import ListToolsResult, Tool

# How long a listing is kept when the server gives no lifetime: a server on
# an older protocol has no way to give one.
UNHINTED_LISTING_SECONDS = 3600
UNHINTED_LISTING_MS = UNHINTED_LISTING_SECONDS * 1000

# Bounds on how often a listing is fetched again. A lifetime of 0 means stale
# at once, which would have the listing fetched on every check; the SDK keeps
# nothing longer than a day.
SHORTEST_LISTING_SECONDS = 60
LONGEST_LISTING_SECONDS = 24 * 60 * 60


@dataclass(frozen=True)
class ToolListing:
    """A server's tools, and how long the listing stays fresh."""

    tools: list[Tool]
    lifetime_seconds: int


def listing_of(pages: Sequence[ListToolsResult]) -> ToolListing:
    """
    Put the pages of a server's tool listing together.

    Args:
        pages (Sequence[ListToolsResult]): Every page, from the first.

    Returns:
        ToolListing: The tools from all pages, in the server's order, and how
            long the first page says they stay fresh.
    """
    return ToolListing(
        tools=[tool for page in pages for tool in page.tools],
        lifetime_seconds=listing_lifetime_seconds(
            stated_ttl_ms(pages[0]) if pages else None
        ),
    )


def cache_partition(auth_type: str, server_name: str, user_id: str | None) -> str:
    """
    Name the credential a listing was fetched with.

    Listings fetched with one credential are never served to another: the
    servers Collmbo authenticates itself share one per server, and each user
    has their own for each OAuth server.

    Args:
        auth_type (str): The authentication type (none, bearer,
            user_federation).
        server_name (str): The MCP server's configured name.
        user_id (str | None): The Slack user, for user_federation.

    Returns:
        str: The partition, distinct for every distinct credential.
    """
    owner = user_id if auth_type == "user_federation" else None
    return json.dumps([auth_type, server_name, owner])


def stated_ttl_ms(listing: ListToolsResult) -> int | None:
    """
    Read the lifetime a server gives its tool listing.

    Args:
        listing (ListToolsResult): The listing's first page.

    Returns:
        int | None: The `ttlMs` the server sent; None when it sent none, for
            which the SDK fills in a value of its own.
    """
    return listing.ttl_ms if "ttl_ms" in listing.model_fields_set else None


def listing_lifetime_seconds(ttl_ms: int | None) -> int:
    """
    Say how long a server's tool listing stays fresh.

    Args:
        ttl_ms (int | None): The listing's `ttlMs`, or None when it carries
            none, as a server on an older protocol does not.

    Returns:
        int: Seconds until the listing is fetched again.
    """
    if ttl_ms is None:
        return UNHINTED_LISTING_SECONDS
    return min(max(ttl_ms // 1000, SHORTEST_LISTING_SECONDS), LONGEST_LISTING_SECONDS)


def due_at(listing: ToolListing, now: float) -> float:
    """
    Say when a server whose tools were listed is asked again.

    Args:
        listing (ToolListing): Its tools.
        now (float): The time on the clock the tools are due by.

    Returns:
        float: The time the listing goes stale, a day off at most.
    """
    return now + min(listing.lifetime_seconds, LONGEST_LISTING_SECONDS)


def retry_at(now: float) -> float:
    """
    Say when a server whose tools could not be listed is asked again.

    Args:
        now (float): The time on the clock the tools are due by.

    Returns:
        float: The time of the next check.
    """
    return now + SHORTEST_LISTING_SECONDS
