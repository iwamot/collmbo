"""
This module provides logical functions for tools.
"""

import json
from dataclasses import dataclass

from litellm.types.utils import (
    ChatCompletionMessageCustomToolCall,
    ChatCompletionMessageToolCall,
    Message,
)

from app.mcp.tools_logic import parse_mcp_tool_name


def is_mcp_tool_name(name: str) -> bool:
    """
    Check if a tool name indicates it is an MCP tool.

    Args:
        name (str): The name of the tool.

    Returns:
        bool: True if the tool is an MCP tool, False otherwise.
    """
    # A name is an MCP tool's exactly when it reads as one.
    return parse_mcp_tool_name(name)[1] != ""


def tool_display_name(name: str) -> str:
    """
    Name a tool the way its server or module named it.

    An MCP tool is offered to the model under a name that also carries its
    auth type and server index; the reader sees only the tool's own name.

    Args:
        name (str): The name the model called the tool by.

    Returns:
        str: The tool's own name.
    """
    return parse_mcp_tool_name(name)[0] if is_mcp_tool_name(name) else name


def split_classic_tools_by_mcp_collision(
    tools: list[dict],
) -> tuple[list[dict], list[dict]]:
    """
    Partition classic tools by whether their name collides with the MCP tool
    naming scheme.

    A classic tool whose name is shaped like an MCP tool name would be
    misrouted to an MCP server instead of being called as a classic tool.

    Args:
        tools (list[dict]): Classic tools in OpenAI tool format.

    Returns:
        tuple[list[dict], list[dict]]: (usable tools, colliding tools).
    """
    usable: list[dict] = []
    colliding: list[dict] = []
    for tool in tools:
        name = tool.get("function", {}).get("name", "")
        if is_mcp_tool_name(name):
            colliding.append(tool)
        else:
            usable.append(tool)
    return usable, colliding


def split_classic_tools_by_reserved_name(
    tools: list[dict],
    reserved_name: str,
) -> tuple[list[dict], list[dict]]:
    """
    Partition classic tools by whether their name matches a reserved tool name.

    A classic tool that reuses a reserved name would be misrouted to the built-in
    tool that owns that name instead of being called as a classic tool.

    Args:
        tools (list[dict]): Classic tools in OpenAI tool format.
        reserved_name (str): The reserved tool name.

    Returns:
        tuple[list[dict], list[dict]]: (usable tools, colliding tools).
    """
    usable: list[dict] = []
    colliding: list[dict] = []
    for tool in tools:
        name = tool.get("function", {}).get("name", "")
        if name == reserved_name:
            colliding.append(tool)
        else:
            usable.append(tool)
    return usable, colliding


@dataclass(frozen=True)
class DecodedToolCall:
    """A tool call whose name is offered to the model and whose arguments parsed."""

    arguments: dict


@dataclass(frozen=True)
class RejectedToolCall:
    """A tool call that cannot be dispatched; `reason` goes back to the model."""

    reason: str


class UserFacingError(RuntimeError):
    """An error whose message tells the user what to do, shown to them as is."""


class RejectedToolCallsError(RuntimeError):
    """Raised when the model keeps issuing tool calls that cannot be dispatched."""


def collect_tool_names(tools: list[dict]) -> frozenset[str]:
    """
    Collect the names of the tools offered to the model.

    Args:
        tools (list[dict]): Tools in OpenAI tool format.

    Returns:
        frozenset[str]: The tool names.
    """
    return frozenset(tool.get("function", {}).get("name", "") for tool in tools)


def decode_tool_call(
    *,
    name: str,
    arguments: str,
    tool_names: frozenset[str],
) -> DecodedToolCall | RejectedToolCall:
    """
    Decide whether a tool call from the model can be dispatched.

    A model may call a tool that was never offered to it or emit arguments that
    are not a JSON object. Such a call is answered with a tool message
    describing the problem so the model can correct itself, instead of being
    dispatched.

    Args:
        name (str): The tool name the model called.
        arguments (str): The raw JSON arguments from the model.
        tool_names (frozenset[str]): The names of the tools offered to the model.

    Returns:
        DecodedToolCall | RejectedToolCall: The parsed arguments, or the reason
        the call is rejected.
    """
    if name not in tool_names:
        return RejectedToolCall(reason=f"Unknown tool: {name}")
    try:
        parsed = json.loads(arguments)
    except json.JSONDecodeError as e:
        return RejectedToolCall(reason=f"Invalid arguments for {name}: {e}")
    if not isinstance(parsed, dict):
        return RejectedToolCall(
            reason=f"Invalid arguments for {name}: expected a JSON object"
        )
    return DecodedToolCall(arguments=parsed)


def format_rejected_tool_calls(reasons: list[str]) -> str:
    """
    Build the error message for a reply abandoned over rejected tool calls.

    Args:
        reasons (list[str]): The rejection reasons of the final round.

    Returns:
        str: The message shown to the user.
    """
    return "The model kept calling tools it cannot use. " + "; ".join(reasons)


@dataclass(frozen=True)
class ContinueReply:
    """The reply goes on to the next turn after its tool calls ran."""

    rejected_tool_rounds: int


@dataclass(frozen=True)
class AbandonReply:
    """The reply ends because the model keeps issuing rejected tool calls."""

    message: str


def decide_after_tool_calls(
    rejections: list[str], rejected_tool_rounds: int
) -> ContinueReply | AbandonReply:
    """
    Decide whether a reply goes on after a round of tool calls.

    A rejected call is answered with a tool message so the model can correct
    itself once. A model that gets it wrong again is not going to recover, so
    the reply ends instead of looping.

    Args:
        rejections (list[str]): The rejection reasons of this round.
        rejected_tool_rounds (int): How many earlier rounds of this reply had
            a tool call rejected.

    Returns:
        ContinueReply | AbandonReply: What the reply does next.
    """
    if not rejections:
        return ContinueReply(rejected_tool_rounds=rejected_tool_rounds)
    if rejected_tool_rounds > 0:
        return AbandonReply(message=format_rejected_tool_calls(rejections))
    return ContinueReply(rejected_tool_rounds=rejected_tool_rounds + 1)


def split_tool_calls(
    response_message: Message,
) -> tuple[
    list[ChatCompletionMessageToolCall], list[ChatCompletionMessageCustomToolCall]
]:
    """
    Part the function calls of a model's message from its other tool calls.

    Custom tool calls carry freeform text instead of a function payload;
    Collmbo never registers custom tools, so none should ever arrive.

    Args:
        response_message (Message): The model's message.

    Returns:
        tuple[list[ChatCompletionMessageToolCall],
        list[ChatCompletionMessageCustomToolCall]]: (function calls, other
        calls), each in order.
    """
    functions: list[ChatCompletionMessageToolCall] = []
    others: list[ChatCompletionMessageCustomToolCall] = []
    for tool_call in response_message.tool_calls or []:
        if isinstance(tool_call, ChatCompletionMessageToolCall):
            functions.append(tool_call)
        else:
            others.append(tool_call)
    return functions, others
