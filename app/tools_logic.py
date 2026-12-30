"""
This module provides logical functions for tools.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from cobito import FileOutput, ToolResult
from litellm.types.utils import (
    ChatCompletionMessageCustomToolCall,
    ChatCompletionMessageToolCall,
    Message,
)
from mcp.types import InputRequiredResult

from app.elicitation_logic import (
    Paused,
    PausedCall,
    read_input_request,
    unanswerable_text,
)
from app.mcp.cache_logic import cache_partition
from app.mcp.config_logic import BearerServer, SharedServer, build_bearer_headers
from app.mcp.tools_logic import OWN_NAME_KEY, parse_mcp_tool_name
from app.message_logic import build_tool_message
from app.vector_store_logic import VECTOR_STORE_TOOL_NAME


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
    auth type and server index; the reader sees only the tool's own name. Of
    a tool renamed for the model, this is not the name its server gave it:
    `collect_tool_names` has that one.

    Args:
        name (str): The name the model called the tool by.

    Returns:
        str: The tool's own name.
    """
    return parse_mcp_tool_name(name)[0] if is_mcp_tool_name(name) else name


def tool_shown(name: str, tool_names: Mapping[str, str]) -> str:
    """
    Name a tool the model called, for the reader.

    Args:
        name (str): The name the model called the tool by.
        tool_names (Mapping[str, str]): The own name of each tool offered to the
            model, by the name it is offered under.

    Returns:
        str: The tool's own name; for a tool that was not offered, the one its
            name reads as.
    """
    return tool_names.get(name, tool_display_name(name))


def usable_classic_tools(
    tools: list[dict], *, reserved_name: str
) -> tuple[list[dict], list[str]]:
    """
    Leave out the classic tools that would never be called.

    A classic tool whose name is shaped like an MCP tool's would be misrouted to
    an MCP server, and one that reuses a built-in tool's name to that tool.

    Args:
        tools (list[dict]): Classic tools in OpenAI tool format.
        reserved_name (str): The built-in tool's name.

    Returns:
        tuple[list[dict], list[str]]: The usable tools in order, and what to
            tell the operator of each of the others.
    """
    usable: list[dict] = []
    skipped: list[str] = []
    for tool in tools:
        name = tool.get("function", {}).get("name", "")
        if is_mcp_tool_name(name):
            skipped.append(
                f"Skipping classic tool {name!r}: its name collides with the MCP "
                "tool naming scheme and would be misrouted to an MCP server."
            )
        elif name == reserved_name:
            skipped.append(
                f"Skipping classic tool {name!r}: its name is reserved for the "
                "vector store search tool."
            )
        else:
            usable.append(tool)
    return usable, skipped


def tools_owner(channel: str | None, user_id: str | None) -> str | None:
    """
    Name the user whose own tools a reply offers: those of the servers they
    signed in to.

    Args:
        channel (str | None): The Slack channel ID.
        user_id (str | None): Who the reply is for; None for nobody.

    Returns:
        str | None: The user the reply is for, in a DM, where nobody else reads
            it; None anywhere else. A DM's channel ID starts with "D".
    """
    return user_id if channel and channel.startswith("D") and user_id else None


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


def collect_tool_names(tools: list[dict]) -> dict[str, str]:
    """
    Collect the names of the tools offered to the model.

    Args:
        tools (list[dict]): Tools in OpenAI tool format, as they are loaded.

    Returns:
        dict[str, str]: Each tool's own name, as its server or module named
            it, by the name it is offered under.
    """
    names = [tool.get("function", {}).get("name", "") for tool in tools]
    return {
        name: tool.get(OWN_NAME_KEY, tool_display_name(name))
        for name, tool in zip(names, tools, strict=True)
    }


def tools_for_model(tools: list[dict]) -> list[dict]:
    """
    Leave out of the loaded tools what only Collmbo reads.

    Args:
        tools (list[dict]): The tools as they are loaded.

    Returns:
        list[dict]: The tools in OpenAI tool format.
    """
    return [
        {key: value for key, value in tool.items() if key != OWN_NAME_KEY}
        for tool in tools
    ]


def decode_tool_call(
    *,
    name: str,
    arguments: str,
    tool_names: Mapping[str, str],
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
        tool_names (Mapping[str, str]): The own name of each tool offered to the
            model, by the name it is offered under.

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


def arguments_to_send_back(arguments: str) -> str:
    """
    Give a tool call's arguments in a form every provider takes back.

    The conversation goes back to the model with the calls it made, and Claude
    takes only a JSON object as a call's input. Arguments that are not one,
    such as those cut short by the token limit, are wrapped in one, under the
    key Anthropic suggests for them.

    Args:
        arguments (str): The raw JSON arguments from the model.

    Returns:
        str: The arguments as they are when they are a JSON object, or a JSON
            object that holds them.
    """
    try:
        parsed = json.loads(arguments)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict):
        return arguments
    return json.dumps({"INVALID_JSON": arguments}, ensure_ascii=False)


@dataclass(frozen=True)
class SearchCall:
    """A tool call that searches the knowledge base."""

    query: str


@dataclass(frozen=True)
class ClassicCall:
    """A tool call that runs a function of the operator's module."""

    module_name: str
    arguments: dict


@dataclass(frozen=True)
class UserServerCall:
    """A tool call to an MCP server the user signed in to."""

    server_index: int
    user_id: str
    tool_name: str
    arguments: dict


@dataclass(frozen=True)
class SharedServerCall:
    """A tool call to an MCP server Collmbo calls on behalf of every user."""

    server: SharedServer
    # The credential the headers carry.
    partition: str
    tool_name: str
    arguments: dict
    # They can hold a token, which is not to be shown.
    headers: dict[str, str] | None = field(default=None, repr=False)


def route_tool_call(
    *,
    name: str,
    arguments: str,
    tool_names: Mapping[str, str],
    no_auth_servers: Sequence[SharedServer],
    bearer_servers: Sequence[BearerServer],
    tools_module_name: str | None,
    user_id: str | None,
    env: Mapping[str, str],
    paused_before: bool,
) -> RejectedToolCall | SearchCall | ClassicCall | UserServerCall | SharedServerCall:
    """
    Decide where a tool call from the model goes, and with what.

    Args:
        name (str): The tool name the model called.
        arguments (str): The raw JSON arguments from the model.
        tool_names (Mapping[str, str]): The own name of each tool offered to the
            model, by the name it is offered under.
        no_auth_servers (Sequence[SharedServer]): The no-auth MCP servers.
        bearer_servers (Sequence[BearerServer]): The bearer MCP servers.
        tools_module_name (str | None): The operator's module of tools.
        user_id (str | None): The user the call is made for.
        env (Mapping[str, str]): Environment mapping to resolve tokens from.
        paused_before (bool): Whether the call stopped for the user's input
            before, and now goes on with it.

    Returns:
        RejectedToolCall | SearchCall | ClassicCall | UserServerCall |
        SharedServerCall: The call to make, or the reason it is rejected.
    """
    spec_name, auth_type, server_index = parse_mcp_tool_name(name)
    if paused_before and auth_type == "user_federation":
        # It was offered before it paused. The user's session can have ended
        # while it waited, and its tools with it; making the call is what
        # tells the user to sign in again.
        tool_names = {name: spec_name, **tool_names}
    decoded = decode_tool_call(name=name, arguments=arguments, tool_names=tool_names)
    if isinstance(decoded, RejectedToolCall):
        return decoded
    spec_name = tool_names[name]
    if name == VECTOR_STORE_TOOL_NAME:
        return SearchCall(query=decoded.arguments.get("query", ""))
    if auth_type == "none":
        server = no_auth_servers[server_index]
        return SharedServerCall(
            server=server,
            partition=cache_partition(auth_type, server["name"], None),
            tool_name=spec_name,
            arguments=decoded.arguments,
        )
    if auth_type == "bearer":
        bearer_server = bearer_servers[server_index]
        return SharedServerCall(
            server=bearer_server,
            partition=cache_partition(auth_type, bearer_server["name"], None),
            tool_name=spec_name,
            arguments=decoded.arguments,
            headers=build_bearer_headers(bearer_server, env),
        )
    if auth_type == "user_federation" and user_id:
        return UserServerCall(
            server_index=server_index,
            user_id=user_id,
            tool_name=spec_name,
            arguments=decoded.arguments,
        )
    if not auth_type and tools_module_name is not None:
        return ClassicCall(module_name=tools_module_name, arguments=decoded.arguments)
    return RejectedToolCall(reason=f"Unknown tool: {name}")


@dataclass(frozen=True)
class ToolAnswer:
    """What a tool call is answered with."""

    content: str
    # The files the call sends to the thread.
    files: Sequence[FileOutput] = ()
    # Whose request for the user's input was not asked, and why.
    not_asked: str | None = None
    # Whether no tool was called, for the reason the content gives.
    rejected: bool = False


def answer_from_server(
    outcome: tuple[str, list[FileOutput]] | InputRequiredResult,
    *,
    tool_call: ChatCompletionMessageToolCall,
    server_name: str,
) -> ToolAnswer | PausedCall:
    """
    Read what an MCP server gave as the answer to the call, or as a pause.

    Args:
        outcome (tuple[str, list[FileOutput]] | InputRequiredResult): The
            response for the model and the files for the thread, or the
            server's request for the user's input.
        tool_call (ChatCompletionMessageToolCall): The call.
        server_name (str): The server's name, to show who asks.

    Returns:
        ToolAnswer | PausedCall: The answer, which tells the model when the
            user could not be asked; or the call, when the user is to be asked.
    """
    if not isinstance(outcome, InputRequiredResult):
        content, files = outcome
        return ToolAnswer(content=content, files=files)
    asked = read_input_request(outcome, tool_call=tool_call, server_name=server_name)
    if isinstance(asked, PausedCall):
        return asked
    return ToolAnswer(
        content=unanswerable_text(asked), not_asked=f"{server_name}'s input: {asked}"
    )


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


# What the model is told when a request for input could not be asked.
_NOT_KEPT = "the paused reply could not be kept"


@dataclass(frozen=True)
class CallEnd:
    """How a tool call ends, or ends for now when it waits for the user."""

    events: Sequence[FileOutput | ToolResult | Paused]
    # What answers the call, for the reply to go on with; None when it waits.
    message: dict | None


def end_answered_call(
    tool_call: ChatCompletionMessageToolCall, answer: ToolAnswer
) -> CallEnd:
    """
    Say how a call that was answered ends.

    Args:
        tool_call (ChatCompletionMessageToolCall): The call.
        answer (ToolAnswer): What it is answered with.

    Returns:
        CallEnd: Its files and then its end, which shows as an error when no
            tool was called, and the message with the answer.
    """
    return CallEnd(
        events=[
            *answer.files,
            ToolResult(tool_use_id=tool_call.id, error=answer.rejected),
        ],
        message=build_tool_message(
            tool_call_id=tool_call.id,
            name=tool_call.function.name or "",
            content=answer.content,
        ),
    )


def end_paused_call(
    tool_call: ChatCompletionMessageToolCall, paused: Paused | None
) -> CallEnd:
    """
    End a call that stopped for the user's input, once its reply was kept.

    Args:
        tool_call (ChatCompletionMessageToolCall): The call.
        paused (Paused | None): The message that asks; None when the reply
            could not be kept.

    Returns:
        CallEnd: The pause, or the call failed and the model told why.
    """
    if paused is not None:
        return CallEnd(
            (ToolResult(tool_use_id=tool_call.id, error=False), paused), None
        )
    return CallEnd(
        (ToolResult(tool_use_id=tool_call.id, error=True),),
        build_tool_message(
            tool_call_id=tool_call.id,
            name=tool_call.function.name or "",
            content=unanswerable_text(_NOT_KEPT),
        ),
    )
