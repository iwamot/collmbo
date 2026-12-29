from itertools import product

import httpx2
from mcp import MCPError
from mcp.types import INTERNAL_ERROR, TextContent

from app.mcp.client_logic import failed_call_result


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
