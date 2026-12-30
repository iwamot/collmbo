"""
Pure logic for calling the tools of MCP servers.
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TypeGuard

from mcp import MCPError
from mcp.types import (
    HEADER_MISMATCH,
    CallToolResult,
    InputRequiredResult,
    ListToolsResult,
    TextContent,
)

# The statuses with which a server refuses the credential a request carries.
REFUSED_STATUSES = frozenset({401, 403})

# A server can ask to be called again with nothing but its state, to finish
# work it has started. Collmbo does so after a short wait, this many times.
STATE_ONLY_ROUNDS = 10
STATE_ONLY_WAIT_SECONDS = 0.25

# How many pages of a listing are read before giving up on one that never
# ends.
LISTING_PAGE_CAP = 100


class MCPConnectionError(Exception):
    """Opening a session with an MCP server failed."""


class MCPAuthorizationError(MCPConnectionError):
    """The server refused the credential a session was opened with."""


def refuses_credential(status_code: int) -> bool:
    """Tell whether a server's answer refuses the credential the request carried."""
    return status_code in REFUSED_STATUSES


def session_error(url: str, *, refused: bool) -> MCPConnectionError:
    """
    Say what is raised for a session that did not open.

    Args:
        url (str): The MCP server URL.
        refused (bool): Whether the server refused the credential.

    Returns:
        MCPConnectionError: The error, MCPAuthorizationError when refused.
    """
    if refused:
        return MCPAuthorizationError(f"{url} refused the credential")
    return MCPConnectionError(f"Could not connect to {url}")


def shows_stale_listing(error: MCPError) -> bool:
    """
    Tell whether a call failed over the listing its headers were made from.

    Args:
        error (MCPError): What the server refused the call with.

    Returns:
        bool: True when listing the tools again can help.
    """
    return error.code == HEADER_MISMATCH


@dataclass(frozen=True)
class CallAnswer:
    """What a tool call is answered with though its session failed."""

    result: CallToolResult | InputRequiredResult
    # What the log is told, and the logging level it is worth.
    reason: str
    level: int


def answer_after_failure(
    error: Exception,
    *,
    name: str,
    outcome: CallToolResult | InputRequiredResult | Exception | None,
) -> CallAnswer | None:
    """
    Decide what a tool call gives when its session failed.

    Args:
        error (Exception): What the session failed with.
        name (str): The tool's name.
        outcome (CallToolResult | InputRequiredResult | Exception | None): How
            calling the tool went, if that was known before the failure.

    Returns:
        CallAnswer | None: The answer in hand, or else the failure for the
            model to read; None when the server refused the credential, which
            is for the caller to hear of.
    """
    if isinstance(error, MCPAuthorizationError):
        return None
    if outcome is None:
        # A request failing on the open session surfaces once the session is
        # closed, rather than where it was awaited.
        return CallAnswer(
            failed_call_result(error), f"MCP tool {name} failed", logging.WARNING
        )
    # The result is in hand, so what failed is closing the session, and the
    # answer stands: told of a failure, the model may call again a tool that
    # has already run. No request that fails leads here, as none is sent once
    # the answer has come and the SDK logs a close it could not make; this is
    # for whatever else closing may raise.
    return CallAnswer(
        result_of_call(outcome), "Failed to close the MCP session", logging.DEBUG
    )


def ends_relisting(page: ListToolsResult, name: str) -> bool:
    """
    Tell whether a listing need not be read past a page to call a tool.

    Args:
        page (ListToolsResult): The page.
        name (str): The tool to call.

    Returns:
        bool: True if the page names the tool or is the last.
    """
    return page.next_cursor is None or any(tool.name == name for tool in page.tools)


def cursor_to_list_next(pages: Sequence[ListToolsResult]) -> str | None:
    """
    Say which page of a listing to read next.

    Args:
        pages (Sequence[ListToolsResult]): The pages read.

    Returns:
        str | None: The page's cursor; None when no page was read, the listing is at its end, or
            goes on past what is read of one.
    """
    if not pages or len(pages) > LISTING_PAGE_CAP:
        return None
    return pages[-1].next_cursor


def cursor_to_look_next(pages: Sequence[ListToolsResult], name: str) -> str | None:
    """
    Say on which page of a listing to look next for a tool to call.

    Args:
        pages (Sequence[ListToolsResult]): The pages read.
        name (str): The tool.

    Returns:
        str | None: The page's cursor; None when no page was read, the last
            one names the tool, or no more is to be read.
    """
    if not pages or len(pages) >= LISTING_PAGE_CAP or ends_relisting(pages[-1], name):
        return None
    return pages[-1].next_cursor


@dataclass(frozen=True)
class CallAgain:
    """How to call a tool again."""

    wait_seconds: float
    request_state: str | None


def asks_to_call_again(
    result: CallToolResult | InputRequiredResult,
) -> TypeGuard[InputRequiredResult]:
    """
    Tell whether a server asks to be called again with nothing but its state.

    Args:
        result (CallToolResult | InputRequiredResult): What the call gave.

    Returns:
        bool: True for a request for input that asks nobody anything.
    """
    return isinstance(result, InputRequiredResult) and not result.input_requests


def call_again(
    result: CallToolResult | InputRequiredResult, *, calls: int
) -> CallAgain | None:
    """
    Decide whether to call a tool again with nothing but the server's state.

    Args:
        result (CallToolResult | InputRequiredResult): What the last call gave.
        calls (int): How many calls were made.

    Returns:
        CallAgain | None: How to; None when the result stands.
    """
    if calls > STATE_ONLY_ROUNDS or not asks_to_call_again(result):
        return None
    return CallAgain(STATE_ONLY_WAIT_SECONDS, result.request_state)


def failed_call_result(error: BaseException) -> CallToolResult:
    """The error result a call that failed gives the model."""
    # The session's task group gathers the failure into a group of one.
    while isinstance(error, BaseExceptionGroup) and error.exceptions:
        error = error.exceptions[0]
    # An error of the connection names the server's URL, which is not for the
    # model to repeat. A timeout carries no message, so its name is what there
    # is to tell.
    match error:
        case MCPAuthorizationError():
            told = "The MCP server refused the credential"
        case MCPConnectionError():
            told = "Could not connect to the MCP server"
        case _:
            told = str(error) or type(error).__name__
    return CallToolResult(
        content=[TextContent(type="text", text=f"Tool execution failed: {told}")],
        is_error=True,
    )


def result_of_call(
    outcome: CallToolResult | InputRequiredResult | Exception,
) -> CallToolResult | InputRequiredResult:
    """
    Read how calling a tool went as what the call gives.

    Args:
        outcome (CallToolResult | InputRequiredResult | Exception): What the
            server gave, or what the call failed with.

    Returns:
        CallToolResult | InputRequiredResult: What the server gave as it is,
            or an error result.
    """
    if isinstance(outcome, Exception):
        return failed_call_result(outcome)
    return outcome


def listing_error(url: str) -> MCPConnectionError:
    """
    Say that a server's tools could not be listed.

    Args:
        url (str): The server.

    Returns:
        MCPConnectionError: What to raise.
    """
    return MCPConnectionError(f"Could not list the tools of {url}")
