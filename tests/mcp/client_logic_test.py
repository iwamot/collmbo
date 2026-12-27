from itertools import product

from mcp.types import TextContent

from app.mcp.client_logic import failed_call_result


def test_a_failed_call_tells_the_model_the_failure_however_deep_it_is_wrapped():
    errors = [TimeoutError("timed out"), RuntimeError(""), ValueError("日本: {x}")]
    for error, other, depth in product(errors, errors, range(4)):
        wrapped: Exception = error
        for _ in range(depth):
            # What failed first is what is told.
            wrapped = ExceptionGroup("unhandled errors", [wrapped, other])
        result = failed_call_result(wrapped)
        assert result.is_error
        assert result.content == [
            TextContent(type="text", text=f"Tool execution failed: {error}")
        ]
