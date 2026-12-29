"""
Pure logic for calling the tools of MCP servers.
"""

from mcp.types import CallToolResult, TextContent


def failed_call_result(error: BaseException) -> CallToolResult:
    """The error result a call that failed gives the model."""
    # The session's task group gathers the failure into a group of one.
    while isinstance(error, BaseExceptionGroup) and error.exceptions:
        error = error.exceptions[0]
    # A timeout carries no message, so its name is what there is to tell.
    told = str(error) or type(error).__name__
    return CallToolResult(
        content=[TextContent(type="text", text=f"Tool execution failed: {told}")],
        is_error=True,
    )
