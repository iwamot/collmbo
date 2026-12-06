"""
Pure logic for keeping MCP tool listings between sessions.

A server on protocol 2026-07-28 or later says how long its listing stays
fresh (`ttlMs`) and whether it may be shared beyond the credential that asked
for it (`cacheScope`). Collmbo keeps listings in the MCP SDK's response cache,
partitioned by credential, and refreshes each server's listing when it goes
stale.
"""

import json

# How long a listing is kept when the server gives no lifetime: a server on
# an older protocol has no way to give one.
UNHINTED_LISTING_SECONDS = 3600

# Bounds on how often a listing is fetched again. A lifetime of 0 means stale
# at once, which would have the listing fetched on every check; the SDK keeps
# nothing longer than a day.
SHORTEST_LISTING_SECONDS = 60
LONGEST_LISTING_SECONDS = 24 * 60 * 60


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
