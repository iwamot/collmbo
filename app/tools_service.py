"""
This module runs the tools of a reply.
"""

import asyncio
import logging
import os
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from functools import cache
from importlib import import_module
from typing import assert_never

from cobito import FileOutput, ToolResult, ToolUse
from litellm.types.utils import ChatCompletionMessageToolCall

from app.elicitation_logic import (
    CallToRun,
    Paused,
    PausedCall,
    Resumed,
    resumed_inputs,
    with_calls_left,
)
from app.env import TOOLS_MODULE_NAME
from app.mcp.config_service import get_mcp_config
from app.mcp.oauth_calls_service import process_oauth_mcp_tool_call
from app.mcp.oauth_session_service import expire_old_oauth_sessions
from app.mcp.oauth_sessions import oauth_sessions
from app.mcp.oauth_tools_logic import flatten_session_tools
from app.mcp.shared_tools_service import (
    get_shared_mcp_tools,
    process_shared_mcp_tool_call,
)
from app.tools_logic import (
    CallEnd,
    ClassicCall,
    RejectedToolCall,
    SearchCall,
    SharedServerCall,
    ToolAnswer,
    UserServerCall,
    answer_from_server,
    end_answered_call,
    end_paused_call,
    name_of,
    route_tool_call,
    tool_shown,
    tools_owner,
    tools_together,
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


def get_classic_tools() -> list[dict] | None:
    """
    Get the classic tools.

    Returns:
        list[dict] | None: The tools, or None without TOOLS_MODULE_NAME.
    """
    if TOOLS_MODULE_NAME is None:
        return None
    return load_classic_tools(TOOLS_MODULE_NAME)


def get_own_tools(channel: str, user_id: str | None) -> list[dict] | None:
    """
    Get the tools of the servers a user signed in to.

    Args:
        channel (str): The Slack channel ID.
        user_id (str | None): Who the reply is for.

    Returns:
        list[dict] | None: The tools, or None where they are not to be offered.
    """
    owner = tools_owner(channel, user_id)
    if owner is None:
        return None
    expire_old_oauth_sessions(owner)
    return flatten_session_tools(oauth_sessions.of(owner))


def get_all_tools(channel: str, user_id: str | None) -> list[dict]:
    """
    Get every tool a reply offers the model.

    Args:
        channel (str): The Slack channel ID.
        user_id (str | None): Who the reply is for.

    Returns:
        list[dict]: The tools.
    """
    return tools_together(
        get_classic_tools(),
        get_shared_mcp_tools(),
        load_vector_store_tools(),
        get_own_tools(channel, user_id),
    )


# Asked when a tool call stops for the user's input, with the messages of the
# reply so far: keeps the paused reply and gives the message that asks, or
# None when it cannot be kept.
PauseReply = Callable[[PausedCall, list[dict]], Awaitable[Paused | None]]


async def process_tool_calls(
    *,
    calls: list[CallToRun],
    turn: list[dict],
    tool_names: Mapping[str, str],
    ends: list[CallEnd],
    pause: PauseReply,
    user_id: str | None,
) -> AsyncGenerator[ToolUse | ToolResult | FileOutput | Paused]:
    """
    Processes the tool calls of an assistant message, one at a time.

    Yields each call as it starts (`ToolUse`) and as it ends (`ToolResult`),
    with the files the call sends to the thread (`FileOutput`) in between.
    A call that stops for the user's input pauses the reply: `Paused` is
    the last thing yielded, and the calls after it wait with it.

    Args:
        calls (list[CallToRun]): The calls.
        turn (list[dict]): The reply's messages so far. What answers each call
            is added.
        tool_names (Mapping[str, str]): The own name of each tool offered to the
            model, by the name it is offered under.
        ends (list[CallEnd]): Where how each call ends goes.
        pause (PauseReply): Keeps a paused reply.
        user_id (str | None): User ID for authenticated tool access.

    Yields:
        ToolUse | ToolResult | FileOutput | Paused: Each call as it starts
            and as it ends, its files, and the pause.
    """
    config = get_mcp_config()
    for call in calls:
        name = name_of(call.tool_call)
        yield ToolUse(tool_use_id=call.tool_call.id, name=tool_shown(name, tool_names))
        route = route_tool_call(
            name=name,
            arguments=call.tool_call.function.arguments,
            tool_names=tool_names,
            no_auth_servers=config["no_auth_servers"],
            bearer_servers=config["bearer_servers"],
            oauth_servers=config["oauth_servers"],
            tools_module_name=TOOLS_MODULE_NAME,
            user_id=user_id,
            env=os.environ,
            paused_before=call.answer is not None,
        )
        outcome = await run_tool(route, tool_call=call.tool_call, resumed=call.answer)
        end = await end_call(call, outcome, turn=turn, pause=pause)
        ends.append(end)
        for event in end.events:
            yield event
        if end.message is None:
            return
        turn.append(end.message)


async def end_call(
    call: CallToRun,
    outcome: ToolAnswer | PausedCall,
    *,
    turn: list[dict],
    pause: PauseReply,
) -> CallEnd:
    """
    End a tool call that ran, keeping the reply when the call paused it.

    Args:
        call (CallToRun): The call.
        outcome (ToolAnswer | PausedCall): What running it gave.
        turn (list[dict]): The reply's messages so far.
        pause (PauseReply): Keeps a paused reply.

    Returns:
        CallEnd: How the call ends.
    """
    if isinstance(outcome, PausedCall):
        paused = await pause(with_calls_left(outcome, call.left), turn)
        return end_paused_call(call.tool_call, paused)
    if outcome.not_asked is not None:
        logger.warning("Did not ask for %s", outcome.not_asked)
    if outcome.rejected:
        logger.warning("Rejected tool call %s: %s", call.tool_call.id, outcome.content)
    return end_answered_call(call.tool_call, outcome)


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
        case ClassicCall():
            tool = getattr(import_module(route.module_name), route.function_name)
            # Classic tools are plain functions, so each runs in a thread: one
            # that blocks must not hold up the other replies the event loop is
            # serving.
            return ToolAnswer(content=await asyncio.to_thread(tool, **route.arguments))
        case UserServerCall():
            outcome = await process_oauth_mcp_tool_call(
                tool_name=route.tool_name,
                arguments=route.arguments,
                user_id=route.user_id,
                server=route.server,
                input_responses=input_responses,
                request_state=request_state,
            )
            server_name = route.server["name"]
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
        case _:
            assert_never(route)
    return answer_from_server(outcome, tool_call=tool_call, server_name=server_name)
