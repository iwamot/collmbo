"""
Service functions shared by the MCP clients that collmbo opens.

Each call opens its own session over streamable HTTP and closes it when done.
Tool listings outlive the sessions: they are kept in the MCP SDK's response
cache, one store for the whole process, partitioned by the credential that
fetched them (see `cache_logic`). A tool is listed in the session that calls
it, so arguments its listing marks with `x-mcp-header` travel in headers too;
the listing is usually served from the cache.

A server that cannot be reached raises `MCPConnectionError`, and one that
refuses the credential the session is opened with (an expired OAuth token,
say) raises its subclass `MCPAuthorizationError`. A tool call that fails once the
session is open comes back as an error result instead, so the model sees what
went wrong and the reply goes on.

Collmbo answers a server's elicitations: a tool call can come back as a
request for the user's input (`InputRequiredResult`), which Collmbo asks in
Slack and sends back with the call again. A server on a protocol older than
2026-07-28 asks in the middle of the call instead, which cannot wait for a
person, so that is refused.
"""

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import anyio
import httpx2
from mcp import MCPError
from mcp.client import (
    CacheConfig,
    Client,
    ClientRequestContext,
    InMemoryResponseCacheStore,
)
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from mcp.types import (
    HEADER_MISMATCH,
    INVALID_REQUEST,
    CallToolResult,
    ElicitRequestParams,
    ElicitResult,
    ErrorData,
    InputRequiredResult,
    InputResponses,
    TextContent,
    Tool,
)

from app.mcp.cache_logic import UNHINTED_LISTING_SECONDS, listing_lifetime_seconds

logger = logging.getLogger(__name__)

# A server can ask to be called again with nothing but its state, to finish
# work it has started. Collmbo does so after a short wait, this many times.
STATE_ONLY_ROUNDS = 10
STATE_ONLY_WAIT_SECONDS = 0.25

# The listings of every server Collmbo talks to, kept between sessions.
_LISTINGS = InMemoryResponseCacheStore()

# How many pages of a listing are read before giving up on one that never
# ends.
LISTING_PAGE_CAP = 100


@dataclass(frozen=True)
class ToolListing:
    """A server's tools, and how long the listing stays fresh."""

    tools: list[Tool]
    lifetime_seconds: int


# The statuses with which a server refuses the credential a request carries.
REFUSED_STATUSES = frozenset({401, 403})


class MCPConnectionError(Exception):
    """Opening a session with an MCP server failed."""


class MCPAuthorizationError(MCPConnectionError):
    """The server refused the credential a session was opened with."""


async def _refuse_elicitation(
    context: ClientRequestContext, params: ElicitRequestParams
) -> ElicitResult | ErrorData:
    # Declaring an elicitation callback is what tells servers Collmbo takes
    # elicitations; it is only called by a server that asks mid-call.
    return ErrorData(
        code=INVALID_REQUEST,
        message="Collmbo asks for input only between calls (protocol 2026-07-28)",
    )


@asynccontextmanager
async def _open_session(
    url: str, headers: dict[str, str] | None, partition: str
) -> AsyncGenerator[Client]:
    """
    Open a session with an MCP server, on the newest protocol it speaks.

    A server on protocol 2026-07-28 or later is asked for its versions
    (`server/discover`); any other gets the older handshake (`initialize`).

    Args:
        url (str): The MCP server URL.
        headers (Optional[dict[str, str]]): Headers to send, or None.
        partition (str): The credential the headers carry, which keeps the
            listings it fetches apart from any other's.

    Yields:
        Client: The client, connected and ready for requests.

    Raises:
        MCPAuthorizationError: If the server refused the headers' credential
            in answer to the last request made opening the session.
        MCPConnectionError: If the session could not be opened otherwise.
    """
    # The client is handed a transport rather than the URL, so the URL is
    # named as the server's identity in the shared store.
    cache = CacheConfig(
        store=_LISTINGS,
        partition=partition,
        target_id=url,
        default_ttl_ms=UNHINTED_LISTING_SECONDS * 1000,
    )
    opened = False
    # Whether the answer to the latest request refused the credential; a
    # request that then fails without an answer was not refused.
    refused = False

    async def forget_refusal(_: httpx2.Request) -> None:
        nonlocal refused
        refused = False

    async def note_refusal(response: httpx2.Response) -> None:
        nonlocal refused
        refused = response.status_code in REFUSED_STATUSES

    try:
        async with create_mcp_http_client(headers=headers) as http_client:
            http_client.event_hooks["request"].append(forget_refusal)
            http_client.event_hooks["response"].append(note_refusal)
            async with Client(
                streamable_http_client(url, http_client=http_client),
                mode="auto",
                elicitation_callback=_refuse_elicitation,
                cache=cache,
            ) as client:
                opened = True
                yield client
    except Exception as err:
        if opened:
            raise
        if refused:
            raise MCPAuthorizationError(f"{url} refused the credential") from err
        raise MCPConnectionError(f"Could not connect to {url}") from err


async def list_all_tools(
    url: str, headers: dict[str, str] | None, partition: str
) -> ToolListing:
    """
    List every tool an MCP server exposes, following its pagination.

    A server may split tools/list into pages; reading only the first page would
    drop the rest without any error. The first page is served from the cache
    while it is fresh; the rest are always fetched.

    Args:
        url (str): The MCP server URL.
        headers (Optional[dict[str, str]]): Headers to send, or None.
        partition (str): The credential the headers carry.

    Returns:
        ToolListing: The tools from all pages, in the server's order, and how
            long the first page says they stay fresh.

    Raises:
        MCPConnectionError: If the tools could not be listed.
    """
    try:
        async with _open_session(url, headers, partition) as client:
            first = await client.list_tools()
            tools: list[Tool] = list(first.tools)
            cursor = first.next_cursor
            for _ in range(LISTING_PAGE_CAP):
                if cursor is None:
                    break
                page = await client.list_tools(cursor=cursor)
                tools.extend(page.tools)
                cursor = page.next_cursor
            ttl_ms = first.ttl_ms if "ttl_ms" in first.model_fields_set else None
            return ToolListing(tools, listing_lifetime_seconds(ttl_ms))
    except MCPConnectionError:
        raise
    except Exception as err:
        raise MCPConnectionError(f"Could not list the tools of {url}") from err


async def _relist(client: Client, name: str) -> None:
    """Fetch the listing again, bypassing the cache, up to the page naming the tool."""
    cursor: str | None = None
    for _ in range(LISTING_PAGE_CAP):
        page = await client.list_tools(cursor=cursor, cache_mode="refresh")
        cursor = page.next_cursor
        if cursor is None or any(tool.name == name for tool in page.tools):
            return


async def _send_call(
    client: Client,
    name: str,
    arguments: dict,
    input_responses: InputResponses | None,
    request_state: str | None,
) -> CallToolResult | InputRequiredResult:
    """
    Send one tools/call, relisting and resending once if its headers are refused.

    A server on protocol 2026-07-28 refuses a call whose `Mcp-Param-*`
    headers do not match the tool's schema with HEADER_MISMATCH: the listing
    the headers came from was stale, or did not reach the tool's page.
    """

    async def send() -> CallToolResult | InputRequiredResult:
        return await client.session.call_tool(
            name,
            arguments,
            input_responses=input_responses,
            request_state=request_state,
            allow_input_required=True,
        )

    try:
        return await send()
    except MCPError as err:
        if err.code != HEADER_MISMATCH:
            raise
        await _relist(client, name)
        return await send()


async def call_tool(
    *,
    url: str,
    headers: dict[str, str] | None,
    partition: str,
    name: str,
    arguments: dict,
    input_responses: InputResponses | None = None,
    request_state: str | None = None,
) -> CallToolResult | InputRequiredResult:
    """
    Call a tool on an MCP server.

    Args:
        url (str): The MCP server URL.
        headers (Optional[dict[str, str]]): Headers to send, or None.
        partition (str): The credential the headers carry.
        name (str): The tool's name on the server.
        arguments (dict): The arguments to pass to the tool.
        input_responses (InputResponses | None): The answers to the input
            the server asked for when this call was made before.
        request_state (str | None): The state the server returned with that
            request, sent back as it was.

    Returns:
        CallToolResult | InputRequiredResult: The tool's result, an error
            result when the call failed once the session was open, or the
            server's request for the user's input.

    Raises:
        MCPAuthorizationError: If the server refused the credential the
            session was opened with.
        MCPConnectionError: If the session could not be opened otherwise.
    """
    result: CallToolResult | InputRequiredResult | None = None
    opened = False
    try:
        async with _open_session(url, headers, partition) as client:
            opened = True
            try:
                # Listing the tools in this session is what has the call
                # mirror arguments into headers; the cache usually serves it.
                await client.list_tools()
                result = await _send_call(
                    client, name, arguments, input_responses, request_state
                )
                for _ in range(STATE_ONLY_ROUNDS):
                    if (
                        not isinstance(result, InputRequiredResult)
                        or result.input_requests
                    ):
                        break
                    await anyio.sleep(STATE_ONLY_WAIT_SECONDS)
                    # What is in hand is not the answer; a call that fails
                    # from here on must not be taken to have given it.
                    state, result = result.request_state, None
                    result = await _send_call(client, name, arguments, None, state)
            except Exception as err:
                logger.warning("MCP tool %s failed", name, exc_info=True)
                result = _failed(err)
            return result
    except Exception as err:
        if not opened:
            raise
        if result is None:
            # A request failing on the open session surfaces here, once the
            # session is closed, rather than where it was awaited.
            logger.warning("MCP tool %s failed", name, exc_info=True)
            return _failed(err)
        # The result is in hand, so what failed is closing the session, and
        # the answer stands: told of a failure, the model may call again a
        # tool that has already run. No request that fails leads here, as
        # none is sent once the answer has come and the SDK logs a close it
        # could not make; this is for whatever else closing may raise.
        logger.debug("Failed to close the MCP session", exc_info=True)
        return result


def _failed(error: BaseException) -> CallToolResult:
    """The error result a call that failed gives the model."""
    # The session's task group gathers the failure into a group of one.
    while isinstance(error, BaseExceptionGroup) and error.exceptions:
        error = error.exceptions[0]
    return CallToolResult(
        content=[TextContent(type="text", text=f"Tool execution failed: {error}")],
        is_error=True,
    )
