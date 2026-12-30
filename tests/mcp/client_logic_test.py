import logging
from itertools import product

import httpx2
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

SCHEMA = {"type": "object", "properties": {"name": {"type": "string"}}}


def test_a_failed_call_tells_the_model_the_failure_however_deep_it_is_wrapped():
    # httpx2 raises its timeouts with no message.
    errors = {
        httpx2.ReadTimeout(""): "ReadTimeout",
        httpx2.ConnectError("All connection attempts failed"): (
            "All connection attempts failed"
        ),
        MCPError(code=INTERNAL_ERROR, message="日本: {x}"): "日本: {x}",
    }
    for (error, told), other, depth in product(errors.items(), errors, range(4)):
        wrapped: Exception = error
        for _ in range(depth):
            # What failed first is what is told.
            wrapped = ExceptionGroup("unhandled errors", [wrapped, other])
        result = failed_call_result(wrapped)
        assert result.is_error
        assert result.content == [
            TextContent(type="text", text=f"Tool execution failed: {told}")
        ]


def test_a_call_gives_what_the_server_gave_or_its_failure():
    # A tool's own error is a result like any other.
    for given in [
        *(CallToolResult(content=[], is_error=is_error) for is_error in (False, True)),
        InputRequiredResult(request_state="opaque"),
    ]:
        kept = given.model_dump()
        assert result_of_call(given) is given
        assert given.model_dump() == kept
    for error in [
        httpx2.ReadTimeout(""),
        MCPError(code=INTERNAL_ERROR, message="日本: {x}"),
        MCPAuthorizationError("https://mcp.example/mcp refused the credential"),
        ExceptionGroup("unhandled errors", [ValueError("bad")]),
    ]:
        result = result_of_call(error)
        assert isinstance(result, CallToolResult)
        assert result.is_error
        assert result == failed_call_result(error)


def test_only_unauthorized_and_forbidden_refuse_the_credential():
    for status in range(100, 600):
        assert refuses_credential(status) is (status in (401, 403)), status


def test_a_session_that_did_not_open_says_whether_the_credential_was_refused():
    for url, refused in product(["https://a.example/mcp", "日本"], [False, True]):
        error = session_error(url, refused=refused)
        assert isinstance(error, MCPAuthorizationError) is refused
        assert url in str(error)


def test_only_a_header_mismatch_shows_the_listing_to_be_stale():
    codes = [HEADER_MISMATCH, INVALID_REQUEST, INTERNAL_ERROR, METHOD_NOT_FOUND, 0]
    for code, message in product(codes, ["", "header mismatch"]):
        error = MCPError(code=code, message=message)
        assert shows_stale_listing(error) is (code == HEADER_MISMATCH), code


def test_an_answer_in_hand_stands_and_a_failure_before_it_goes_to_the_model():
    answers = [
        CallToolResult(content=[]),
        CallToolResult(content=[TextContent(type="text", text="No.")], is_error=True),
        InputRequiredResult.model_validate({"requestState": "s1"}),
    ]
    failures = [
        MCPError(code=INTERNAL_ERROR, message="broke"),
        httpx2.ConnectError("unreachable"),
    ]
    for error, outcome in product(failures, [None, *answers, ValueError("bad")]):
        answer = answer_after_failure(error, name="run", outcome=outcome)
        assert answer is not None
        if outcome is None:
            assert answer.result == failed_call_result(error)
            assert "run" in answer.reason
            assert answer.level == logging.WARNING
        else:
            # A call that had failed by then is told as that failure.
            assert answer.level == logging.DEBUG
            if isinstance(outcome, Exception):
                assert "bad" in str(answer.result)
            else:
                assert answer.result is outcome


def test_only_the_caller_hears_of_a_refused_credential():
    for url, refused in product(["https://a.example/mcp", "日本"], [False, True]):
        error = session_error(url, refused=refused)
        answer = answer_after_failure(error, name="run", outcome=None)
        if refused:
            assert answer is None
        else:
            assert answer is not None
            assert answer.result == failed_call_result(error)
            assert answer.level == logging.WARNING


def test_the_model_hears_why_a_session_did_not_open_but_not_where_the_server_is():
    for url, refused, depth in product(
        ["https://a.example/mcp?key=k1", "日本"], [False, True], range(3)
    ):
        error: Exception = session_error(url, refused=refused)
        for _ in range(depth):
            error = ExceptionGroup("tasks", [error])
        result = failed_call_result(error)
        assert result.is_error
        assert ("refused" in str(result.content)) is refused
        assert ("Could not connect" in str(result.content)) is not refused
        assert url not in str(result)


def test_a_listing_is_read_again_up_to_the_tool_or_its_end():
    names = ["search", "Search", "search_all", "日本"]
    for size, cursor in product(range(4), [None, "", "c1"]):
        for listed in product(names, repeat=size):
            page = ListToolsResult.model_validate(
                {
                    "tools": [{"name": n, "inputSchema": {}} for n in listed],
                    "nextCursor": cursor,
                }
            )
            ends = cursor is None or "search" in listed
            assert ends_relisting(page, "search") is ends, (listed, cursor)


def test_only_a_request_that_asks_nobody_is_called_again():
    asks = {
        "q": {
            "method": "elicitation/create",
            "params": {"mode": "form", "message": "", "requestedSchema": SCHEMA},
        }
    }
    for state, requests in product([None, "", "s1"], [None, {}, asks]):
        given = {"requestState": state, "inputRequests": requests}
        sent = {key: value for key, value in given.items() if value is not None}
        if state is None and not requests:
            # The SDK takes no request that has neither.
            continue
        result = InputRequiredResult.model_validate(sent)
        assert asks_to_call_again(result) is (requests is not asks), sent
    for is_error, text in product([False, True], ["", "Noon."]):
        content = [TextContent(type="text", text=text)]
        assert not asks_to_call_again(
            CallToolResult(content=content, is_error=is_error)
        )


def test_a_listing_that_failed_names_the_server():
    for url in ("https://a.example/mcp", "https://日本.example"):
        error = listing_error(url)
        assert isinstance(error, MCPConnectionError)
        assert url in str(error)


def _page(cursor: str | None, *names: str) -> ListToolsResult:
    return ListToolsResult.model_validate(
        {
            "tools": [{"name": name, "inputSchema": SCHEMA} for name in names],
            "nextCursor": cursor,
        }
    )


def test_a_listing_is_read_to_its_end_and_no_further_than_the_cap():
    for count, cursor in product((1, 2, 100, 101, 102), (None, "", "c1")):
        pages = [_page("before")] * (count - 1) + [_page(cursor, "search")]
        assert cursor_to_list_next(pages) == (cursor if count <= 100 else None)
    assert cursor_to_list_next([]) is None


def test_a_tool_is_looked_for_up_to_the_page_that_names_it():
    for count, cursor, names in product(
        (1, 2, 99, 100, 101), (None, "", "c1"), ((), ("other",), ("other", "search"))
    ):
        pages = [_page("before")] * (count - 1) + [_page(cursor, *names)]
        goes_on = count < 100 and "search" not in names
        assert cursor_to_look_next(pages, "search") == (cursor if goes_on else None)
    assert cursor_to_look_next([], "search") is None


def test_a_tool_is_called_again_with_the_servers_state_ten_times_at_most():
    done = CallToolResult(content=[])
    for state, calls in product(("s1", "日本"), (1, 2, 10, 11, 12)):
        waiting = InputRequiredResult.model_validate({"requestState": state})
        again = call_again(waiting, calls=calls)
        if calls > 10:
            assert again is None
        else:
            assert again is not None
            assert again.request_state == state
            assert 0 < again.wait_seconds < 1
        assert call_again(done, calls=calls) is None
