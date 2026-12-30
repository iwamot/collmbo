"""
This module runs the tools of a reply.
"""

import asyncio
import logging
import os
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from functools import cache
from importlib import import_module

from cobito import FileOutput, ToolResult, ToolUse
from litellm.types.utils import ChatCompletionMessageToolCall

from app.elicitation_logic import (
    Paused,
    PausedCall,
    Resumed,
    resumed_inputs,
    with_answers,
    with_calls_left,
)
from app.env import TOOLS_MODULE_NAME
from app.mcp.config_service import (
    get_bearer_servers,
    get_no_auth_servers,
    get_oauth_server,
)
from app.mcp.oauth_calls_service import process_oauth_mcp_tool_call
from app.mcp.oauth_session_service import expire_old_oauth_sessions
from app.mcp.oauth_sessions import oauth_sessions
from app.mcp.oauth_tools_logic import flatten_session_tools
from app.mcp.shared_tools_service import (
    get_shared_mcp_tools,
    process_shared_mcp_tool_call,
)
from app.tools_logic import (
    ClassicCall,
    RejectedToolCall,
    SearchCall,
    SharedServerCall,
    ToolAnswer,
    UserServerCall,
    answer_from_server,
    end_answered_call,
    end_paused_call,
    route_tool_call,
    tool_shown,
    tools_owner,
    usable_classic_tools,
)
from app.vector_store_logic import VECTOR_STORE_TOOL_NAME
from app.vector_store_service import load_vector_store_tools, run_vector_store_search

logger = logging.getLogger(__name__)


@cache
def load_classic_tools(module_name: str) -> list[dict]:
    """
    Load the classic tools, once for the whole process.

    Args:
        module_name (str): The name of the module they are in.

    Returns:
        list[dict]: The tools that can be offered. What is wrong with the
            others is logged.
    """
    tools, skipped = usable_classic_tools(
        import_module(module_name).tools, reserved_name=VECTOR_STORE_TOOL_NAME
    )
    for reason in skipped:
        logger.warning(reason)
    return tools


def get_classic_tools() -> list[dict]:
    """
    Get the classic tools.

    Returns:
        list[dict]: The tools, none without TOOLS_MODULE_NAME.
    """
    if TOOLS_MODULE_NAME is None:
        return []
    return load_classic_tools(TOOLS_MODULE_NAME)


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
    tools = get_classic_tools() + get_shared_mcp_tools() + load_vector_store_tools()

    owner = tools_owner(channel, user_id)
    if owner is not None:
        # Remove expired sessions before getting OAuth tools
        expire_old_oauth_sessions(owner)
        tools.extend(flatten_session_tools(oauth_sessions.of(owner)))

    return tools


# Asked when a tool call stops for the user's input, with the messages of the
# reply so far: keeps the paused reply and gives the message that asks, or
# None when it cannot be kept.
PauseReply = Callable[[PausedCall, list[dict]], Awaitable[Paused | None]]


async def process_tool_calls(
    *,
    tool_calls: list[ChatCompletionMessageToolCall],
    messages: list[dict],
    turn_start: int,
    tool_names: Mapping[str, str],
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
        tool_names (Mapping[str, str]): The own name of each tool offered to the
            model, by the name it is offered under.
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

    for index, (tool_call, answer) in enumerate(with_answers(tool_calls, resumed)):
        yield ToolUse(
            tool_use_id=tool_call.id,
            name=tool_shown(tool_call.function.name or "", tool_names),
        )
        route = route_tool_call(
            name=tool_call.function.name or "",
            arguments=tool_call.function.arguments,
            tool_names=tool_names,
            no_auth_servers=no_auth_servers,
            bearer_servers=bearer_servers,
            tools_module_name=TOOLS_MODULE_NAME,
            user_id=user_id,
            env=os.environ,
            paused_before=answer is not None,
        )
        outcome = await run_tool(route, tool_call=tool_call, resumed=answer)
        if isinstance(outcome, PausedCall):
            paused = await pause(
                with_calls_left(outcome, tool_calls[index:]), messages[turn_start:]
            )
            end = end_paused_call(tool_call, paused)
        else:
            if outcome.not_asked is not None:
                logger.warning("Did not ask for %s", outcome.not_asked)
            if outcome.rejected:
                logger.warning(
                    "Rejected tool call %s: %s", tool_call.id, outcome.content
                )
                rejections.append(outcome.content)
            end = end_answered_call(tool_call, outcome)
        if end.message is not None:
            messages.append(end.message)
        for event in end.events:
            yield event
        if end.message is None:
            return


async def run_tool(
    route: RejectedToolCall
    | SearchCall
    | ClassicCall
    | UserServerCall
    | SharedServerCall,
    *,
    tool_call: ChatCompletionMessageToolCall,
    resumed: Resumed | None,
) -> ToolAnswer | PausedCall:
    """
    Run the tool a call goes to.

    Args:
        route: Where the call goes, and with what.
        tool_call (ChatCompletionMessageToolCall): The call.
        resumed (Resumed | None): The answer to send with the call, when it
            stopped for the user's input before.

    Returns:
        ToolAnswer | PausedCall: What the call is answered with; or the call,
            when it stopped for input the user is to be asked.
    """
    input_responses, request_state = resumed_inputs(resumed)
    match route:
        case RejectedToolCall(reason=reason):
            return ToolAnswer(content=reason, rejected=True)
        case SearchCall(query=query):
            return ToolAnswer(content=await run_vector_store_search(query))
        case ClassicCall(module_name=module_name, arguments=arguments):
            tool = getattr(import_module(module_name), tool_call.function.name or "")
            # Classic tools are plain functions, so each runs in a thread: one
            # that blocks must not hold up the other replies the event loop is
            # serving.
            return ToolAnswer(content=await asyncio.to_thread(tool, **arguments))
        case UserServerCall():
            outcome = await process_oauth_mcp_tool_call(
                tool_name=route.tool_name,
                arguments=route.arguments,
                user_id=route.user_id,
                server_index=route.server_index,
                input_responses=input_responses,
                request_state=request_state,
            )
            server_name = get_oauth_server(route.server_index)["name"]
        case SharedServerCall(server=server):
            outcome = await process_shared_mcp_tool_call(
                server_url=server["url"],
                tool_name=route.tool_name,
                arguments=route.arguments,
                upload_files=server["upload_files"],
                partition=route.partition,
                headers=route.headers,
                input_responses=input_responses,
                request_state=request_state,
            )
            server_name = server["name"]
    return answer_from_server(outcome, tool_call=tool_call, server_name=server_name)
