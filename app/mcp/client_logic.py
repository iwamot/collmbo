"""
Pure logic for calling the tools of MCP servers.
"""

import logging
from dataclasses import dataclass
from typing import TypeGuard

from mcp import MCPError
from mcp.types import (
    HEADER_MISMATCH,
    INVALID_REQUEST,
    CallToolResult,
    ElicitRequestParams,
    ErrorData,
    InputRequiredResult,
    ListToolsResult,
    TextContent,
)

# The statuses with which a server refuses the credential a request carries.
REFUSED_STATUSES = frozenset({401, 403})


class MCPConnectionError(Exception):
    """Opening a session with an MCP server failed."""


class MCPAuthorizationError(MCPConnectionError):
    """The server refused the credential a session was opened with."""


def refuses_credential(status_code: int) -> bool:
    """Tell whether a server's answer refuses the credential the request carried."""
    return status_code in REFUSED_STATUSES


def session_error(
    url: str, *, opened: bool, refused: bool
) -> MCPConnectionError | None:
    """
    Read a failure of a session as that of opening it, if it is.

    Args:
        url (str): The MCP server URL.
        opened (bool): Whether the session had opened.
        refused (bool): Whether the server refused the credential.

    Returns:
        MCPConnectionError | None: The error, MCPAuthorizationError when
            refused; None when what failed is what the open session was for.
    """
    if opened:
        return None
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
    error: Exception, *, name: str, result: CallToolResult | InputRequiredResult | None
) -> CallAnswer | None:
    """
    Decide what a tool call gives when its session failed.

    Args:
        error (Exception): What the session failed with.
        name (str): The tool's name.
        result (CallToolResult | InputRequiredResult | None): The server's
            answer, if it came before the failure.

    Returns:
        CallAnswer | None: The answer in hand, or else the failure for the
            model to read; None when the server refused the credential, which
            is for the caller to hear of.
    """
    if isinstance(error, MCPAuthorizationError):
        return None
    if result is None:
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
    return CallAnswer(result, "Failed to close the MCP session", logging.DEBUG)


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
