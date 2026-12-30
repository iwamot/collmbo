import logging

import httpx2
import pytest
from mcp import MCPError
from mcp.types import (
    HEADER_MISMATCH,
    INTERNAL_ERROR,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    CallToolResult,
    InputRequiredResult,
    ListToolsResult,
    TextContent,
)

from app.mcp.client_logic import (
    CallAgain,
    CallAnswer,
    MCPAuthorizationError,
    MCPConnectionError,
    answer_after_failure,
    asks_to_call_again,
    call_again,
    cursor_to_list_next,
    cursor_to_look_next,
    ends_relisting,
    failed_call_result,
    listing_error,
    refuses_credential,
    result_of_call,
    session_error,
    shows_stale_listing,
)


def _failed(text: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)


# httpx2 raises its timeouts with no message.
TIMEOUT = httpx2.ReadTimeout("")
NO_CONNECTION = httpx2.ConnectError("All connection attempts failed")
BROKE = MCPError(code=INTERNAL_ERROR, message="日本: {x}")
REFUSED = MCPAuthorizationError("https://a.example/mcp?key=k1 refused the credential")
NOT_OPENED = MCPConnectionError("Could not connect to https://a.example/mcp?key=k1")

TOLD_TIMEOUT = _failed("Tool execution failed: ReadTimeout")
TOLD_NO_CONNECTION = _failed("Tool execution failed: All connection attempts failed")
TOLD_BROKE = _failed("Tool execution failed: 日本: {x}")


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (TIMEOUT, TOLD_TIMEOUT),
        (NO_CONNECTION, TOLD_NO_CONNECTION),
        (BROKE, TOLD_BROKE),
        # However deep it is wrapped, what failed first is what is told.
        (ExceptionGroup("unhandled errors", [TIMEOUT]), TOLD_TIMEOUT),
        (ExceptionGroup("unhandled errors", [BROKE, TIMEOUT]), TOLD_BROKE),
        (
            ExceptionGroup(
                "unhandled errors",
                [ExceptionGroup("unhandled errors", [NO_CONNECTION, BROKE]), TIMEOUT],
            ),
            TOLD_NO_CONNECTION,
        ),
        # Why a session did not open, but not where the server is.
        (
            REFUSED,
            _failed("Tool execution failed: The MCP server refused the credential"),
        ),
        (
            NOT_OPENED,
            _failed("Tool execution failed: Could not connect to the MCP server"),
        ),
        (
            ExceptionGroup("tasks", [ExceptionGroup("tasks", [NOT_OPENED])]),
            _failed("Tool execution failed: Could not connect to the MCP server"),
        ),
    ],
)
def test_failed_call_result(error: Exception, expected: CallToolResult):
    assert failed_call_result(error) == expected


DONE = CallToolResult(content=[])
SAID_NO = CallToolResult(content=[TextContent(type="text", text="No.")], is_error=True)
WAITING = InputRequiredResult(request_state="s1")


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (DONE, DONE),
        # A tool's own error is a result like any other.
        (SAID_NO, SAID_NO),
        (WAITING, WAITING),
        (TIMEOUT, TOLD_TIMEOUT),
        (ExceptionGroup("unhandled errors", [BROKE]), TOLD_BROKE),
        (
            REFUSED,
            _failed("Tool execution failed: The MCP server refused the credential"),
        ),
    ],
)
def test_result_of_call(
    outcome: CallToolResult | InputRequiredResult | Exception,
    expected: CallToolResult | InputRequiredResult,
):
    assert result_of_call(outcome) == expected


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (200, False),
        (302, False),
        (400, False),
        (401, True),
        (402, False),
        (403, True),
        (404, False),
        (407, False),
        (500, False),
    ],
)
def test_refuses_credential(status_code: int, expected: bool):
    assert refuses_credential(status_code) is expected


@pytest.mark.parametrize(
    ("url", "refused", "expected"),
    [
        (
            "https://a.example/mcp",
            True,
            "MCPAuthorizationError('https://a.example/mcp refused the credential')",
        ),
        (
            "https://日本.example",
            False,
            "MCPConnectionError('Could not connect to https://日本.example')",
        ),
    ],
)
def test_session_error(url: str, refused: bool, expected: str):
    assert repr(session_error(url, refused=refused)) == expected


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (MCPError(code=HEADER_MISMATCH, message=""), True),
        (MCPError(code=HEADER_MISMATCH, message="header mismatch"), True),
        # The code says so, not the message.
        (MCPError(code=INVALID_REQUEST, message="header mismatch"), False),
        (MCPError(code=INTERNAL_ERROR, message=""), False),
        (MCPError(code=METHOD_NOT_FOUND, message=""), False),
        (MCPError(code=0, message=""), False),
    ],
)
def test_shows_stale_listing(error: MCPError, expected: bool):
    assert shows_stale_listing(error) is expected


FAILED = "MCP tool run failed"
NOT_CLOSED = "Failed to close the MCP session"


@pytest.mark.parametrize(
    ("error", "outcome", "expected"),
    [
        (BROKE, None, CallAnswer(TOLD_BROKE, FAILED, logging.WARNING)),
        (TIMEOUT, None, CallAnswer(TOLD_TIMEOUT, FAILED, logging.WARNING)),
        (
            NOT_OPENED,
            None,
            CallAnswer(
                _failed("Tool execution failed: Could not connect to the MCP server"),
                FAILED,
                logging.WARNING,
            ),
        ),
        # An answer in hand stands.
        (BROKE, DONE, CallAnswer(DONE, NOT_CLOSED, logging.DEBUG)),
        (BROKE, SAID_NO, CallAnswer(SAID_NO, NOT_CLOSED, logging.DEBUG)),
        (NO_CONNECTION, WAITING, CallAnswer(WAITING, NOT_CLOSED, logging.DEBUG)),
        # A call that had failed by then is told as that failure.
        (BROKE, TIMEOUT, CallAnswer(TOLD_TIMEOUT, NOT_CLOSED, logging.DEBUG)),
        # Only the caller hears of a refused credential.
        (REFUSED, None, None),
    ],
)
def test_answer_after_failure(
    error: Exception,
    outcome: CallToolResult | InputRequiredResult | Exception | None,
    expected: CallAnswer | None,
):
    assert answer_after_failure(error, name="run", outcome=outcome) == expected


def _page(cursor: str | None, *names: str) -> ListToolsResult:
    return ListToolsResult.model_validate(
        {
            "tools": [{"name": name, "inputSchema": {}} for name in names],
            "nextCursor": cursor,
        }
    )


@pytest.mark.parametrize(
    ("page", "expected"),
    [
        (_page("c1"), False),
        (_page("c1", "Search", "search_all", "日本"), False),
        (_page("c1", "search"), True),
        (_page("c1", "日本", "search"), True),
        # A cursor may be any text, so an empty one goes on.
        (_page("", "日本"), False),
        # The last page.
        (_page(None), True),
        (_page(None, "日本"), True),
        (_page(None, "search"), True),
    ],
)
def test_ends_relisting(page: ListToolsResult, expected: bool):
    assert ends_relisting(page, "search") is expected


READ = _page("before", "other")


@pytest.mark.parametrize(
    ("pages", "expected"),
    [
        ([], None),
        ([_page("c1", "search")], "c1"),
        ([_page("", "search")], ""),
        ([_page(None, "search")], None),
        # The last page read says where to go on.
        ([READ, _page("c1")], "c1"),
        ([READ, _page(None)], None),
        # No further than the cap.
        ([READ] * 99 + [_page("c1")], "c1"),
        ([READ] * 100 + [_page("c1")], None),
        ([READ] * 101 + [_page("c1")], None),
    ],
)
def test_cursor_to_list_next(pages: list[ListToolsResult], expected: str | None):
    assert cursor_to_list_next(pages) == expected


@pytest.mark.parametrize(
    ("pages", "expected"),
    [
        ([], None),
        ([_page("c1")], "c1"),
        ([_page("c1", "other")], "c1"),
        ([_page("", "other")], ""),
        ([_page(None, "other")], None),
        ([_page("c1", "other", "search")], None),
        ([READ, _page("c1")], "c1"),
        ([READ, _page("c1", "search")], None),
        # No further than the cap.
        ([READ] * 98 + [_page("c1")], "c1"),
        ([READ] * 99 + [_page("c1")], None),
        ([READ] * 100 + [_page("c1")], None),
    ],
)
def test_cursor_to_look_next(pages: list[ListToolsResult], expected: str | None):
    assert cursor_to_look_next(pages, "search") == expected


def _asks(sent: dict) -> InputRequiredResult:
    return InputRequiredResult.model_validate(sent)


ROOTS = {"q": {"method": "roots/list"}}
FORM = {
    "q": {
        "method": "elicitation/create",
        "params": {
            "mode": "form",
            "message": "",
            "requestedSchema": {"type": "object", "properties": {}},
        },
    }
}


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (_asks({"requestState": "s1"}), True),
        (_asks({"requestState": ""}), True),
        (_asks({"requestState": "s1", "inputRequests": {}}), True),
        (_asks({"requestState": "s1", "inputRequests": FORM}), False),
        (_asks({"inputRequests": FORM}), False),
        (_asks({"inputRequests": ROOTS}), False),
        (DONE, False),
        (SAID_NO, False),
    ],
)
def test_asks_to_call_again(
    result: CallToolResult | InputRequiredResult, expected: bool
):
    assert asks_to_call_again(result) is expected


@pytest.mark.parametrize(
    ("result", "calls", "expected"),
    [
        (_asks({"requestState": "s1"}), 1, CallAgain(0.25, "s1")),
        (_asks({"requestState": "日本"}), 2, CallAgain(0.25, "日本")),
        # Ten times at most.
        (_asks({"requestState": "s1"}), 10, CallAgain(0.25, "s1")),
        (_asks({"requestState": "s1"}), 11, None),
        (_asks({"requestState": "s1"}), 12, None),
        # The result stands.
        (_asks({"requestState": "s1", "inputRequests": FORM}), 1, None),
        (DONE, 1, None),
        (DONE, 11, None),
    ],
)
def test_call_again(
    result: CallToolResult | InputRequiredResult,
    calls: int,
    expected: CallAgain | None,
):
    assert call_again(result, calls=calls) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://日本.example",
            "MCPConnectionError('Could not list the tools of https://日本.example')",
        ),
    ],
)
def test_listing_error(url: str, expected: str):
    assert repr(listing_error(url)) == expected
