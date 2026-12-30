"""
Listing and calling the tools of the MCP servers that collmbo is a client of.

Each call opens its own session over streamable HTTP and closes it when done.
Tool listings outlive the sessions: they are kept in the MCP SDK's response
cache, one store for the whole process, partitioned by the credential that
fetched them (see `cache_logic`). A tool is listed in the session that calls
it, so arguments its listing marks with `x-mcp-header` travel in headers too;
the listing is usually served from the cache.

A listing of a server that cannot be reached raises `MCPConnectionError`. A
tool call that fails comes back as an error result instead, so the model sees
what went wrong and the reply goes on. Either raises `MCPAuthorizationError`
when the server refuses the credential the session is opened with (an expired
OAuth token, say).

Collmbo answers a server's elicitations: a tool call can come back as a
request for the user's input (`InputRequiredResult`), which Collmbo asks in
Slack and sends back with the call again. A server on a protocol older than
2026-07-28 asks in the middle of the call instead, which cannot wait for a
person, so that is refused.
"""

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass

import httpx2
from mcp import MCPError
from mcp.client import (
    CacheConfig,
    Client,
    InMemoryResponseCacheStore,
)
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from mcp.types import (
    INVALID_REQUEST,
    CallToolResult,
    ElicitRequestParams,
    ErrorData,
    InputRequiredResult,
    InputResponses,
)

from app.attempt import attempt
from app.mcp.cache_logic import (
    UNHINTED_LISTING_MS,
    ToolListing,
    listing_of,
)
from app.mcp.client_logic import (
    MCPConnectionError,
    answer_after_failure,
    call_again,
    cursor_to_list_next,
    cursor_to_look_next,
    listing_error,
    refuses_credential,
    result_of_call,
    session_error,
    shows_stale_listing,
)

logger = logging.getLogger(__name__)

# The listings of every server Collmbo talks to, kept between sessions.
_LISTINGS = InMemoryResponseCacheStore()


@dataclass
class _LatestAnswer:
    """What a server's answer to the latest request says."""

    # Whether it refused the credential; a request that then fails without an
    # answer was not refused.
    refused: bool = False


async def refuse_elicitation(context: object, params: ElicitRequestParams) -> ErrorData:
    """
    Refuse a server that asks for the user's input in the middle of a call.

    Declaring an elicitation callback is what tells servers Collmbo takes
    elicitations; it is only called by a server that asks mid-call.
    """
    return ErrorData(
        code=INVALID_REQUEST,
        message="Collmbo asks for input only between calls (protocol 2026-07-28)",
    )


@asynccontextmanager
async def _connect(
    url: str, headers: dict[str, str] | None, partition: str, latest: _LatestAnswer
) -> AsyncGenerator[Client]:
    """
    Connect to an MCP server.

    Args:
        url (str): The MCP server URL.
        headers (Optional[dict[str, str]]): Headers to send, or None.
        partition (str): The credential the headers carry, which keeps the
            listings it fetches apart from any other's.
        latest (_LatestAnswer): Where to note what the server answers.

    Yields:
        Client: The client, connected and ready for requests.
    """
    # The client is handed a transport rather than the URL, so the URL is
    # named as the server's identity in the shared store.
    cache = CacheConfig(
        store=_LISTINGS,
        partition=partition,
        target_id=url,
        default_ttl_ms=UNHINTED_LISTING_MS,
    )

    async def forget_refusal(_: httpx2.Request) -> None:
        latest.refused = False

    async def note_refusal(response: httpx2.Response) -> None:
        latest.refused = refuses_credential(response.status_code)

    async with create_mcp_http_client(headers=headers) as http_client:
        http_client.event_hooks["request"].append(forget_refusal)
        http_client.event_hooks["response"].append(note_refusal)
        async with Client(
            streamable_http_client(url, http_client=http_client),
            mode="auto",
            elicitation_callback=refuse_elicitation,
            cache=cache,
            # What the server gives is passed on as it is. A result refused
            # for structured content that does not match the tool's output
            # schema would be told as a failure of a tool that has run.
            validate_tool_results=False,
        ) as client:
            yield client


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
    latest = _LatestAnswer()
    async with AsyncExitStack() as session:
        try:
            client = await session.enter_async_context(
                _connect(url, headers, partition, latest)
            )
        except Exception as err:
            raise session_error(url, refused=latest.refused) from err
        yield client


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
            # The first page is served from the cache while it is fresh.
            pages = [await client.list_tools()]
            while (cursor := cursor_to_list_next(pages)) is not None:
                pages.append(await client.list_tools(cursor=cursor))
            return listing_of(pages)
    except MCPConnectionError:
        raise
    except Exception as err:
        raise listing_error(url) from err


async def _relist(client: Client, name: str) -> None:
    """Fetch the listing again, bypassing the cache, up to the page naming the tool."""
    pages = [await client.list_tools(cache_mode="refresh")]
    while (cursor := cursor_to_look_next(pages, name)) is not None:
        pages.append(await client.list_tools(cursor=cursor, cache_mode="refresh"))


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
        if not shows_stale_listing(err):
            raise
        await _relist(client, name)
        return await send()


async def _call_until_answered(
    client: Client,
    name: str,
    arguments: dict,
    input_responses: InputResponses | None,
    request_state: str | None,
) -> CallToolResult | InputRequiredResult:
    """Call a tool, and again for as long as the server asks for just that."""
    # Listing the tools in this session is what has the call mirror arguments
    # into headers; the cache usually serves it.
    await client.list_tools()
    result = await _send_call(client, name, arguments, input_responses, request_state)
    calls = 1
    while (again := call_again(result, calls=calls)) is not None:
        await asyncio.sleep(again.wait_seconds)
        result = await _send_call(client, name, arguments, None, again.request_state)
        calls += 1
    return result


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
            result when the call failed or the server could not be reached,
            or the server's request for the user's input.

    Raises:
        MCPAuthorizationError: If the server refused the credential the
            session was opened with.
    """
    outcome: CallToolResult | InputRequiredResult | Exception | None = None
    try:
        async with _open_session(url, headers, partition) as client:
            outcome = await attempt(
                lambda: _call_until_answered(
                    client, name, arguments, input_responses, request_state
                ),
                failure="MCP tool %s failed",
                about=[name],
            )
            return result_of_call(outcome)
    except Exception as err:
        answer = answer_after_failure(err, name=name, outcome=outcome)
        if answer is None:
            raise
        logger.log(answer.level, answer.reason, exc_info=True)
        return answer.result
