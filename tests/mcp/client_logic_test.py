import asyncio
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
    ElicitRequestFormParams,
    ElicitRequestURLParams,
    InputRequiredResult,
    ListToolsResult,
    TextContent,
)

from app.mcp.client_logic import (
    MCPAuthorizationError,
    MCPConnectionError,
    answer_after_failure,
    asks_to_call_again,
    ends_relisting,
    failed_call_result,
    refuse_elicitation,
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


def test_a_server_that_asks_in_the_middle_of_a_call_is_told_when_it_could():
    fields = [{}, {"name": {"type": "string"}}]
    for message in ["", "Who?", "日本"]:
        for params in (
            *(
                ElicitRequestFormParams(
                    message=message,
                    requested_schema={"type": "object", "properties": properties},
                )
                for properties in fields
            ),
            ElicitRequestURLParams(
                message=message, url="https://a.example/", elicitation_id="e1"
            ),
        ):
            given = params.model_copy(deep=True)
            refusal = asyncio.run(refuse_elicitation(None, params))
            assert refusal.code == INVALID_REQUEST
            assert "only between calls" in refusal.message
            assert params == given


def test_only_unauthorized_and_forbidden_refuse_the_credential():
    for status in range(100, 600):
        assert refuses_credential(status) is (status in (401, 403)), status


def test_a_session_that_did_not_open_says_whether_the_credential_was_refused():
    for url, opened, refused in product(
        ["https://a.example/mcp", "日本"], [False, True], [False, True]
    ):
        error = session_error(url, opened=opened, refused=refused)
        if opened:
            # What failed is what the session was open for.
            assert error is None
            continue
        assert isinstance(error, MCPConnectionError)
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
    for error, result in product(failures, [None, *answers]):
        answer = answer_after_failure(error, name="run", result=result)
        assert answer is not None
        if result is None:
            assert answer.result == failed_call_result(error)
            assert "run" in answer.reason
            assert answer.level == logging.WARNING
        else:
            assert answer.result is result
            assert answer.level == logging.DEBUG


def test_only_the_caller_hears_of_a_refused_credential():
    for url, refused in product(["https://a.example/mcp", "日本"], [False, True]):
        error = session_error(url, opened=False, refused=refused)
        assert error is not None
        answer = answer_after_failure(error, name="run", result=None)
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
        error: Exception | None = session_error(url, opened=False, refused=refused)
        assert error is not None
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
