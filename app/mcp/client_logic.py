"""
Pure logic for calling the tools of MCP servers.
"""

from mcp.types import CallToolResult, TextContent


def failed_call_result(error: BaseException) -> CallToolResult:
    """The error result a call that failed gives the model."""
    # The session's task group gathers the failure into a group of one.
    while isinstance(error, BaseExceptionGroup) and error.exceptions:
        error = error.exceptions[0]
    return CallToolResult(
        content=[TextContent(type="text", text=f"Tool execution failed: {error}")],
        is_error=True,
    )
