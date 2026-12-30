"""
Pure logic for keeping the tools of the MCP servers Collmbo authenticates itself.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from app.mcp.cache_logic import (
    UNHINTED_LISTING_SECONDS,
    ToolListing,
    cache_partition,
    due_at,
    retry_at,
)
from app.mcp.config_logic import BearerServer, SharedServer, build_bearer_headers
from app.mcp.tools_logic import transform_mcp_listing_to_classic_tools

# A server's auth type and its place among the servers of that type.
ServerKey = tuple[str, int]


@dataclass(frozen=True)
class LoadedTools:
    """A server's tools in classic format, and when to fetch them again."""

    tools: list[dict]
    due_at: float


@dataclass(frozen=True)
class ServerToLoad:
    """A server whose tools are to be listed, and with what headers."""

    key: ServerKey
    server: SharedServer
    # The credential the headers carry.
    partition: str
    # They can hold a token, which is not to be shown.
    headers: dict[str, str] | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ServerWithoutToken:
    """A bearer server whose token is not set, so it cannot be listed."""

    key: ServerKey
    server: SharedServer


def servers_to_load(
    *,
    no_auth_servers: Sequence[SharedServer],
    bearer_servers: Sequence[BearerServer],
    loaded: Mapping[ServerKey, LoadedTools],
    now: float,
    env: Mapping[str, str],
) -> list[ServerToLoad | ServerWithoutToken]:
    """
    Say which servers' tools are due: those gone stale, or never loaded.

    Args:
        no_auth_servers (Sequence[SharedServer]): The no-auth MCP servers.
        bearer_servers (Sequence[BearerServer]): The bearer MCP servers.
        loaded (Mapping[ServerKey, LoadedTools]): What is loaded so far.
        now (float): The time on the clock the tools are due by.
        env (Mapping[str, str]): Environment mapping to resolve tokens from.

    Returns:
        list[ServerToLoad | ServerWithoutToken]: The servers due, the no-auth
            ones first, each in configuration order.
    """
    due: list[ServerToLoad | ServerWithoutToken] = []
    for index, server in enumerate(no_auth_servers):
        key = ("none", index)
        if _is_due(loaded.get(key), now):
            partition = cache_partition("none", server["name"], None)
            due.append(ServerToLoad(key, server, partition))
    for index, bearer_server in enumerate(bearer_servers):
        key = ("bearer", index)
        if _is_due(loaded.get(key), now):
            partition = cache_partition("bearer", bearer_server["name"], None)
            headers = build_bearer_headers(bearer_server, env)
            due.append(
                ServerWithoutToken(key, bearer_server)
                if headers is None
                else ServerToLoad(key, bearer_server, partition, headers)
            )
    return due


def _is_due(loaded: LoadedTools | None, now: float) -> bool:
    return loaded is None or loaded.due_at <= now


def list_loaded_tools(loaded: Mapping[ServerKey, LoadedTools]) -> list[dict]:
    """
    List the tools loaded, in the order the model is given them.

    Args:
        loaded (Mapping[ServerKey, LoadedTools]): What is loaded, in any order.

    Returns:
        list[dict]: The no-auth servers' tools first, then the bearer servers',
            each in configuration order, and those of any other kind last.
    """
    order = {"none": 0, "bearer": 1}
    return [
        tool
        for auth_type, index in sorted(
            loaded, key=lambda key: (order.get(key[0], 2), key[1])
        )
        for tool in loaded[auth_type, index].tools
    ]


def no_tools_without_token(now: float) -> LoadedTools:
    """
    Say what a server whose token is not set gives, and until when.

    Args:
        now (float): The time on the clock the tools are due by.

    Returns:
        LoadedTools: No tools, for long, as the token does not come while
            Collmbo runs.
    """
    return LoadedTools([], now + UNHINTED_LISTING_SECONDS)


def loaded_tools(
    key: ServerKey, listing: ToolListing | Exception, *, now: float
) -> LoadedTools:
    """
    Say what a server that was asked gives, and when it is due again.

    Args:
        key (ServerKey): The server.
        listing (ToolListing | Exception): Its tools, or why they were not
            listed.
        now (float): The time on the clock the tools are due by.

    Returns:
        LoadedTools: The tools until their listing goes stale. A server not
            listed gives none until the next check.
    """
    if isinstance(listing, Exception):
        return LoadedTools([], retry_at(now))
    auth_type, server_index = key
    tools = transform_mcp_listing_to_classic_tools(
        mcp_specs=listing.tools, auth_type=auth_type, server_index=server_index
    )
    return LoadedTools(tools, due_at(listing, now))
