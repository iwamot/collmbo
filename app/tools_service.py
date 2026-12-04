"""
This module provides service functions for tools.
"""

import asyncio
import logging
import os
from collections.abc import AsyncIterator
from importlib import import_module
from types import ModuleType

from cobito import FileOutput, ToolResult, ToolUse
from litellm.types.utils import ChatCompletionMessageToolCall, Message

from app.env import TOOLS_MODULE_NAME
from app.mcp.config_logic import BearerServer, SharedServer, build_bearer_headers
from app.mcp.config_service import get_bearer_servers, get_no_auth_servers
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


async def process_tool_calls(
    *,
    response_message: Message,
    assistant_message: dict,
    messages: list[dict],
    tool_names: frozenset[str],
    rejections: list[str],
    user_id: str | None = None,
) -> AsyncIterator[ToolUse | ToolResult | FileOutput]:
    """
    Processes the tool calls in the response message, one at a time.

    Yields each call as it starts (`ToolUse`) and as it ends (`ToolResult`),
    with the files the call sends to the thread (`FileOutput`) in between.

    Args:
        response_message (Message): The response message containing tool calls.
        assistant_message (dict): The assistant message to update.
        messages (list[dict]): The list of messages to include in the reply.
        tool_names (frozenset[str]): The names of the tools offered to the model.
        rejections (list[str]): Collects the reasons of the tool calls that were
            rejected instead of dispatched.
        user_id (Optional[str]): User ID for authenticated tool access.

    Yields:
        ToolUse | ToolResult | FileOutput: Each call as it starts and as it
            ends, and its files.
    """
    if response_message.tool_calls is None:
        return

    assistant_message["tool_calls"] = response_message.model_dump()["tool_calls"]

    no_auth_servers = get_no_auth_servers()
    bearer_servers = get_bearer_servers()

    for tool_call in response_message.tool_calls:
        if not isinstance(tool_call, ChatCompletionMessageToolCall):
            # Custom tool calls carry freeform text instead of a function
            # payload; Collmbo never registers custom tools, so none should
            # ever arrive.
            logger.warning("Skipped non-function tool call: %s", tool_call)
            continue
        yield ToolUse(
            tool_use_id=tool_call.id,
            name=tool_display_name(tool_call.function.name or ""),
        )
        files: list[FileOutput] = []
        rejection = await process_tool_call(
            tool_call=tool_call,
            messages=messages,
            files=files,
            tool_names=tool_names,
            no_auth_servers=no_auth_servers,
            bearer_servers=bearer_servers,
            user_id=user_id,
        )
        for file in files:
            yield file
        yield ToolResult(tool_use_id=tool_call.id, error=rejection is not None)
        if rejection is not None:
            rejections.append(rejection)


async def process_tool_call(
    *,
    tool_call: ChatCompletionMessageToolCall,
    messages: list[dict],
    files: list[FileOutput],
    tool_names: frozenset[str],
    no_auth_servers: list[SharedServer],
    bearer_servers: list[BearerServer],
    user_id: str | None = None,
) -> str | None:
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
        user_id (Optional[str]): User ID for authenticated tool access.

    Returns:
        Optional[str]: The reason the call was rejected and answered with a
        tool message instead of dispatched, or None when it was dispatched.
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

    if auth_type == "user_federation" and user_id:
        tool_response, tool_files = await process_oauth_mcp_tool_call(
            tool_name=spec_name,
            arguments=arguments,
            user_id=user_id,
            server_index=server_index,
        )
        files.extend(tool_files)
        tool_message = build_tool_message(
            tool_call_id=tool_call.id,
            name=tool_name,
            content=tool_response,
        )
        messages.append(tool_message)
        return None

    if auth_type == "bearer":
        server = bearer_servers[server_index]
        headers = build_bearer_headers(server, os.environ)
        tool_response, tool_files = await process_shared_mcp_tool_call(
            server_url=server["url"],
            tool_name=spec_name,
            arguments=arguments,
            upload_files=server["upload_files"],
            headers=headers,
        )
        files.extend(tool_files)
        tool_message = build_tool_message(
            tool_call_id=tool_call.id,
            name=tool_name,
            content=tool_response,
        )
        messages.append(tool_message)
        return None

    server = no_auth_servers[server_index]
    tool_response, tool_files = await process_shared_mcp_tool_call(
        server_url=server["url"],
        tool_name=spec_name,
        arguments=arguments,
        upload_files=server["upload_files"],
    )
    files.extend(tool_files)
    tool_message = build_tool_message(
        tool_call_id=tool_call.id,
        name=tool_name,
        content=tool_response,
    )
    messages.append(tool_message)
    return None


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
