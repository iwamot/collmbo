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
from app.mcp.config_logic import (
    BearerServer,
    OAuthServer,
    SharedServer,
    build_bearer_headers,
)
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


def name_of(tool_call: ChatCompletionMessageToolCall) -> str:
    """
    Read the name the model called a tool by.

    Args:
        tool_call (ChatCompletionMessageToolCall): The call.

    Returns:
        str: The name.
    """
    return tool_call.function.name or ""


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


def offered_name(tool: Mapping[str, object]) -> str:
    """
    Read the name a tool is offered to the model under.

    Args:
        tool (Mapping[str, object]): The tool in OpenAI tool format.

    Returns:
        str: The name; empty when it has none.
    """
    function = tool.get("function")
    name = function.get("name") if isinstance(function, Mapping) else None
    return name if isinstance(name, str) else ""


def usable_classic_tools(
    tools: object, *, reserved_name: str
) -> tuple[list[dict], list[str]]:
    """
    Leave out the classic tools that would never be called.

    A classic tool whose name is shaped like an MCP tool's would be misrouted to
    an MCP server, and one that reuses a built-in tool's name to that tool. One
    without a name cannot be called at all.

    Args:
        tools (object): What the module names as its tools: a list of tools in
            OpenAI tool format.
        reserved_name (str): The built-in tool's name.

    Returns:
        tuple[list[dict], list[str]]: The usable tools in order, and what to
            tell the operator of each of the others.
    """
    usable: list[dict] = []
    skipped: list[str] = []
    if not isinstance(tools, list | tuple):
        return [], ["Skipping the classic tools: they are not a list."]
    for place, tool in enumerate(tools, 1):
        name = offered_name(tool) if isinstance(tool, dict) else ""
        if not name:
            skipped.append(f"Skipping classic tool {place}: it has no name.")
        elif is_mcp_tool_name(name):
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


def tools_together(*groups: list[dict] | None) -> list[dict]:
    """
    Put the tools of every kind together.

    Args:
        *groups (list[dict] | None): The tools of each kind, or None for a kind
            that is not offered.

    Returns:
        list[dict]: The tools, one kind after another.
    """
    return [tool for group in groups for tool in group or ()]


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
    return {(name := offered_name(tool)): own_name(tool, name) for tool in tools}


def own_name(tool: Mapping[str, object], name: str) -> str:
    """
    Read a tool's own name, as its server or module named it.

    Args:
        tool (Mapping[str, object]): The tool, as it is loaded.
        name (str): The name it is offered under.

    Returns:
        str: The name kept with it; without one, the name it is offered under
            as it reads.
    """
    kept = tool.get(OWN_NAME_KEY)
    return kept if isinstance(kept, str) else tool_display_name(name)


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
    except (ValueError, RecursionError) as e:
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
    except ValueError, RecursionError:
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
    function_name: str
    arguments: dict


@dataclass(frozen=True)
class UserServerCall:
    """A tool call to an MCP server the user signed in to."""

    server: OAuthServer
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
    oauth_servers: Sequence[OAuthServer],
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
        oauth_servers (Sequence[OAuthServer]): The MCP servers users sign in to.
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
        query = decoded.arguments.get("query")
        return SearchCall(query=query if isinstance(query, str) else "")
    if auth_type == "none" and server_index < len(no_auth_servers):
        server = no_auth_servers[server_index]
        return SharedServerCall(
            server=server,
            partition=cache_partition(auth_type, server["name"], None),
            tool_name=spec_name,
            arguments=decoded.arguments,
        )
    if auth_type == "bearer" and server_index < len(bearer_servers):
        bearer_server = bearer_servers[server_index]
        return SharedServerCall(
            server=bearer_server,
            partition=cache_partition(auth_type, bearer_server["name"], None),
            tool_name=spec_name,
            arguments=decoded.arguments,
            headers=build_bearer_headers(bearer_server, env),
        )
    if auth_type == "user_federation" and user_id and server_index < len(oauth_servers):
        return UserServerCall(
            server=oauth_servers[server_index],
            user_id=user_id,
            tool_name=spec_name,
            arguments=decoded.arguments,
        )
    if not auth_type and tools_module_name is not None:
        return ClassicCall(
            module_name=tools_module_name,
            function_name=name,
            arguments=decoded.arguments,
        )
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
    ends: Sequence[CallEnd], rejected_tool_rounds: int
) -> ContinueReply | AbandonReply:
    """
    Decide whether a reply goes on after a round of tool calls.

    A rejected call is answered with a tool message so the model can correct
    itself once. A model that gets it wrong again is not going to recover, so
    the reply ends instead of looping.

    Args:
        ends (Sequence[CallEnd]): How the calls of this round ended.
        rejected_tool_rounds (int): How many earlier rounds of this reply had
            a tool call rejected.

    Returns:
        ContinueReply | AbandonReply: What the reply does next.
    """
    rejections = [end.rejection for end in ends if end.rejection is not None]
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
    # Why no tool was called, when none was.
    rejection: str | None = None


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
            name=name_of(tool_call),
            content=answer.content,
        ),
        rejection=answer.content if answer.rejected else None,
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
            name=name_of(tool_call),
            content=unanswerable_text(_NOT_KEPT),
        ),
    )
