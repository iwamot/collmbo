"""
This module provides service functions for tools.
"""

import asyncio
import logging
import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import replace
from importlib import import_module
from types import ModuleType

from cobito import FileOutput, ToolResult, ToolUse
from litellm.types.utils import ChatCompletionMessageToolCall, Message
from mcp.types import ElicitResult, InputRequiredResult, InputResponses

from app.elicitation_logic import (
    Paused,
    PausedCall,
    Resumed,
    build_question_blocks,
    read_questions,
    unanswerable_text,
)
from app.env import TOOLS_MODULE_NAME
from app.mcp.cache_logic import cache_partition
from app.mcp.config_logic import BearerServer, SharedServer, build_bearer_headers
from app.mcp.config_service import (
    get_bearer_servers,
    get_no_auth_servers,
    get_oauth_server,
)
from app.mcp.oauth_tools_logic import parse_mcp_tool_name
from app.mcp.oauth_tools_service import (
    expire_old_oauth_sessions,
    get_flattened_user_oauth_mcp_tools,
    process_oauth_mcp_tool_call,
)
from app.mcp.shared_tools_service import (
    get_shared_mcp_tools,
    process_shared_mcp_tool_call,
)
from app.message_logic import build_tool_message
from app.tools_logic import (
    RejectedToolCall,
    decode_tool_call,
    is_mcp_tool_name,
    load_classic_tools,
    split_classic_tools_by_mcp_collision,
    split_classic_tools_by_reserved_name,
    tool_display_name,
)
from app.vector_store_logic import VECTOR_STORE_TOOL_NAME
from app.vector_store_service import get_vector_store_tools, run_vector_store_search

logger = logging.getLogger(__name__)

classic_tools: list[dict] | None = None


def get_classic_tools() -> list[dict]:
    """
    Get classic tools with lazy loading and caching.

    Returns:
        list[dict]: Cached classic tools.
    """
    global classic_tools
    if classic_tools is None:
        usable, colliding = split_classic_tools_by_mcp_collision(
            load_classic_tools(TOOLS_MODULE_NAME)
        )
        for tool in colliding:
            logger.warning(
                "Skipping classic tool %r: its name collides with the MCP tool "
                "naming scheme and would be misrouted to an MCP server.",
                tool.get("function", {}).get("name", ""),
            )
        usable, reserved = split_classic_tools_by_reserved_name(
            usable, VECTOR_STORE_TOOL_NAME
        )
        for tool in reserved:
            logger.warning(
                "Skipping classic tool %r: its name is reserved for the vector "
                "store search tool.",
                tool.get("function", {}).get("name", ""),
            )
        classic_tools = usable
    return classic_tools


def get_all_tools(
    channel: str | None = None,
    user_id: str | None = None,
) -> list[dict]:
    """
    Retrieves all tools, including classic and MCP tools.
    For DM conversations, also includes authenticated MCP tools.

    Args:
        channel (Optional[str]): Slack channel ID.
        user_id (Optional[str]): User ID for authenticated tools.

    Returns:
        list[dict]: A list of all tools.
    """
    tools = get_classic_tools() + get_shared_mcp_tools() + get_vector_store_tools()

    # Add authenticated MCP tools only for DM conversations
    # DM channels start with 'D' (direct message)
    if channel and channel.startswith("D") and user_id:
        # Remove expired sessions before getting OAuth tools
        expire_old_oauth_sessions(user_id)
        oauth_mcp_tools = get_flattened_user_oauth_mcp_tools(user_id)
        tools.extend(oauth_mcp_tools)

    return tools


# Asked when a tool call stops for the user's input, with the messages of the
# reply so far: keeps the paused reply and gives the message that asks, or
# None when it cannot be kept.
PauseReply = Callable[[PausedCall, list[dict]], Awaitable[Paused | None]]

# What the model is told when a request for input could not be asked.
_NOT_KEPT = "the paused reply could not be kept"


async def process_tool_calls(
    *,
    tool_calls: list[ChatCompletionMessageToolCall],
    messages: list[dict],
    turn_start: int,
    tool_names: frozenset[str],
    rejections: list[str],
    pause: PauseReply,
    resumed: Resumed | None = None,
    user_id: str | None = None,
) -> AsyncGenerator[ToolUse | ToolResult | FileOutput | Paused]:
    """
    Processes the tool calls of an assistant message, one at a time.

    Yields each call as it starts (`ToolUse`) and as it ends (`ToolResult`),
    with the files the call sends to the thread (`FileOutput`) in between.
    A call that stops for the user's input pauses the reply: `Paused` is
    the last thing yielded, and the calls after it wait with it.

    Args:
        tool_calls (list[ChatCompletionMessageToolCall]): The calls.
        messages (list[dict]): The list of messages to include in the reply.
        turn_start (int): Where the reply's own messages start in `messages`.
        tool_names (frozenset[str]): The names of the tools offered to the model.
        rejections (list[str]): Collects the reasons of the tool calls that were
            rejected instead of dispatched.
        pause (PauseReply): Keeps a paused reply.
        resumed (Resumed | None): The answer the first call goes on with,
            when it paused before.
        user_id (Optional[str]): User ID for authenticated tool access.

    Yields:
        ToolUse | ToolResult | FileOutput | Paused: Each call as it starts
            and as it ends, its files, and the pause.
    """
    no_auth_servers = get_no_auth_servers()
    bearer_servers = get_bearer_servers()

    for index, tool_call in enumerate(tool_calls):
        yield ToolUse(
            tool_use_id=tool_call.id,
            name=tool_display_name(tool_call.function.name or ""),
        )
        files: list[FileOutput] = []
        outcome = await process_tool_call(
            tool_call=tool_call,
            messages=messages,
            files=files,
            tool_names=tool_names,
            no_auth_servers=no_auth_servers,
            bearer_servers=bearer_servers,
            resumed=resumed if index == 0 else None,
            user_id=user_id,
        )
        for file in files:
            yield file
        if isinstance(outcome, PausedCall):
            paused_call = replace(
                outcome,
                tool_calls=tuple(call.model_dump() for call in tool_calls[index:]),
            )
            paused = await pause(paused_call, messages[turn_start:])
            yield ToolResult(tool_use_id=tool_call.id, error=paused is None)
            if paused is not None:
                yield paused
                return
            messages.append(
                build_tool_message(
                    tool_call_id=tool_call.id,
                    name=tool_call.function.name or "",
                    content=unanswerable_text(_NOT_KEPT),
                )
            )
            continue
        yield ToolResult(tool_use_id=tool_call.id, error=outcome is not None)
        if outcome is not None:
            rejections.append(outcome)


def function_tool_calls(
    response_message: Message,
) -> list[ChatCompletionMessageToolCall]:
    """
    Pick the function calls of a model's message.

    Custom tool calls carry freeform text instead of a function payload;
    Collmbo never registers custom tools, so none should ever arrive.

    Args:
        response_message (Message): The model's message.

    Returns:
        list[ChatCompletionMessageToolCall]: Its function calls, in order.
    """
    calls: list[ChatCompletionMessageToolCall] = []
    for tool_call in response_message.tool_calls or []:
        if isinstance(tool_call, ChatCompletionMessageToolCall):
            calls.append(tool_call)
        else:
            logger.warning("Skipped non-function tool call: %s", tool_call)
    return calls


async def process_tool_call(
    *,
    tool_call: ChatCompletionMessageToolCall,
    messages: list[dict],
    files: list[FileOutput],
    tool_names: frozenset[str],
    no_auth_servers: list[SharedServer],
    bearer_servers: list[BearerServer],
    resumed: Resumed | None = None,
    user_id: str | None = None,
) -> str | PausedCall | None:
    """
    Processes a single tool call and updates the messages list.

    Args:
        tool_call (ChatCompletionMessageToolCall): The tool call to process.
        messages (list[dict]): The list of messages to include in the reply.
        files (list[FileOutput]): Collects the files the call sends to the
            thread.
        tool_names (frozenset[str]): The names of the tools offered to the model.
        no_auth_servers (list[SharedServer]): The list of no-auth MCP servers.
        bearer_servers (list[BearerServer]): The list of bearer MCP servers.
        resumed (Resumed | None): The answer to send with the call, when it
            stopped for the user's input before.
        user_id (Optional[str]): User ID for authenticated tool access.

    Returns:
        str | PausedCall | None: The reason the call was rejected and answered
        with a tool message instead of dispatched; the call, when it stopped
        for input the user is to be asked; or None when it was answered.
    """
    tool_name = tool_call.function.name or ""
    decoded = decode_tool_call(
        name=tool_name,
        arguments=tool_call.function.arguments,
        tool_names=tool_names,
    )
    if isinstance(decoded, RejectedToolCall):
        logger.warning("Rejected tool call %s: %s", tool_call.id, decoded.reason)
        messages.append(
            build_tool_message(
                tool_call_id=tool_call.id,
                name=tool_name,
                content=decoded.reason,
            )
        )
        return decoded.reason
    arguments = decoded.arguments

    if tool_name == VECTOR_STORE_TOOL_NAME:
        tool_response = await run_vector_store_search(arguments.get("query", ""))
        tool_message = build_tool_message(
            tool_call_id=tool_call.id,
            name=tool_name,
            content=tool_response,
        )
        messages.append(tool_message)
        return None

    if not is_mcp_tool_name(tool_name) and TOOLS_MODULE_NAME is not None:
        tools_module = import_module(TOOLS_MODULE_NAME)
        # Classic tools are plain functions; one that blocks must not hold up
        # the other replies the event loop is serving.
        tool_response = await asyncio.to_thread(
            process_classic_tool_call,
            tools_module=tools_module,
            tool_name=tool_name,
            arguments=arguments,
        )
        tool_message = build_tool_message(
            tool_call_id=tool_call.id,
            name=tool_name,
            content=tool_response,
        )
        messages.append(tool_message)
        return None

    spec_name, auth_type, server_index = parse_mcp_tool_name(tool_name)
    input_responses: InputResponses | None = (
        None
        if resumed is None
        else {
            key: ElicitResult.model_validate(response)
            for key, response in resumed.input_responses.items()
        }
    )
    request_state = None if resumed is None else resumed.request_state

    if auth_type == "user_federation" and user_id:
        server_name = get_oauth_server(server_index)["name"]
        outcome = await process_oauth_mcp_tool_call(
            tool_name=spec_name,
            arguments=arguments,
            user_id=user_id,
            server_index=server_index,
            input_responses=input_responses,
            request_state=request_state,
        )
    else:
        server = (
            bearer_servers[server_index]
            if auth_type == "bearer"
            else no_auth_servers[server_index]
        )
        server_name = server["name"]
        outcome = await process_shared_mcp_tool_call(
            server_url=server["url"],
            tool_name=spec_name,
            arguments=arguments,
            upload_files=server["upload_files"],
            partition=cache_partition(auth_type, server_name, None),
            headers=(
                build_bearer_headers(bearer_servers[server_index], os.environ)
                if auth_type == "bearer"
                else None
            ),
            input_responses=input_responses,
            request_state=request_state,
        )

    if isinstance(outcome, InputRequiredResult):
        return ask_for_input(
            outcome, tool_call=tool_call, server_name=server_name, messages=messages
        )
    tool_response, tool_files = outcome
    files.extend(tool_files)
    messages.append(
        build_tool_message(
            tool_call_id=tool_call.id,
            name=tool_name,
            content=tool_response,
        )
    )
    return None


def ask_for_input(
    result: InputRequiredResult,
    *,
    tool_call: ChatCompletionMessageToolCall,
    server_name: str,
    messages: list[dict],
) -> PausedCall | None:
    """
    Take a server's request for the user's input as a call to pause.

    A request Collmbo cannot ask in full is answered to the model instead,
    with the reason.

    Args:
        result (InputRequiredResult): The server's request.
        tool_call (ChatCompletionMessageToolCall): The call it answers.
        server_name (str): The server's name, to show who asks.
        messages (list[dict]): The list of messages to include in the reply.

    Returns:
        PausedCall | None: The call to pause, or None when the model was
            told why nobody is asked.
    """
    # What a later call needs back; the result's `_meta` (the server's icons,
    # say) would only take up the asking message's metadata.
    dumped = result.model_dump(
        mode="json",
        by_alias=True,
        exclude_none=True,
        include={"input_requests", "request_state"},
    )
    questions = read_questions(dumped.get("inputRequests"))
    blocks = (
        questions
        if isinstance(questions, str)
        else build_question_blocks(server_name, questions)
    )
    if isinstance(questions, str) or isinstance(blocks, str):
        reason = questions if isinstance(questions, str) else str(blocks)
        logger.warning("Did not ask for %s's input: %s", server_name, reason)
        messages.append(
            build_tool_message(
                tool_call_id=tool_call.id,
                name=tool_call.function.name or "",
                content=unanswerable_text(reason),
            )
        )
        return None
    return PausedCall(
        tool_calls=(tool_call.model_dump(),),
        server_name=server_name,
        result=dumped,
        questions=tuple(questions),
        blocks=blocks,
    )


def process_classic_tool_call(
    *,
    tools_module: ModuleType,
    tool_name: str,
    arguments: dict,
) -> str:
    """
    Processes a classic tool call using the specified module and tool name.

    Args:
        tools_module (ModuleType): The module containing the tools.
        tool_name (str): The name of the tool to call.
        arguments (dict): The arguments to pass to the function.

    Returns:
        str: The response from the tool call.
    """
    tool_to_call = getattr(tools_module, tool_name)
    return tool_to_call(**arguments)
