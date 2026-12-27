"""Which tools the model is offered, and what a call to one of them gives it.

The tools are those of a module an operator writes, and the knowledge base
search. MCP tools are tested in `mcp_tool_failures_test`.
"""

import asyncio
import sys
import threading
from types import ModuleType

import litellm
import litellm.vector_stores
import pytest
from cobito import ToolResult, ToolUse
from litellm.types.utils import ChatCompletionMessageToolCall, Function

from app import tools_service, vector_store_service
from app.elicitation_logic import Paused, PausedCall
from app.tools_logic import collect_tool_names
from app.vector_store_logic import VECTOR_STORE_TOOL_NAME

MODULE = "operators_tools"


def definition(name: str) -> dict:
    return {
        "type": "function",
        "function": {"name": name, "parameters": {"type": "object", "properties": {}}},
    }


def use_tools(monkeypatch: pytest.MonkeyPatch, *names: str) -> ModuleType:
    """Set TOOLS_MODULE_NAME to a module with tools of these names."""
    module = ModuleType(MODULE)
    monkeypatch.setattr(module, "tools", [definition(n) for n in names], raising=False)
    monkeypatch.setitem(sys.modules, MODULE, module)
    monkeypatch.setattr(tools_service, "TOOLS_MODULE_NAME", MODULE)
    monkeypatch.setattr(tools_service, "classic_tools", None)
    return module


def use_vector_store(
    monkeypatch: pytest.MonkeyPatch, ids: str | None, provider: str | None
) -> None:
    monkeypatch.setattr(vector_store_service, "VECTOR_STORE_IDS", ids)
    monkeypatch.setattr(vector_store_service, "VECTOR_STORE_PROVIDER", provider)


def offered() -> frozenset[str]:
    return collect_tool_names(tools_service.get_all_tools(channel="C1", user_id="U1"))


def call(
    *calls: tuple[str, str],
) -> tuple[list[ToolUse | ToolResult], list[dict], list[str]]:
    """Run tool calls, each a name and its arguments as JSON."""
    messages: list[dict] = []
    rejections: list[str] = []

    async def pause(_call: PausedCall, _turn: list[dict]) -> Paused | None:
        raise AssertionError("nothing here asks for input")

    async def run() -> list[ToolUse | ToolResult]:
        return [
            event
            async for event in tools_service.process_tool_calls(
                tool_calls=[
                    ChatCompletionMessageToolCall(
                        id=f"t{i}", function=Function(name=name, arguments=arguments)
                    )
                    for i, (name, arguments) in enumerate(calls)
                ],
                messages=messages,
                turn_start=0,
                tool_names=offered(),
                rejections=rejections,
                pause=pause,
            )
            if isinstance(event, ToolUse | ToolResult)
        ]

    return asyncio.run(run()), messages, rejections


def test_a_tool_whose_name_is_taken_is_not_offered(monkeypatch: pytest.MonkeyPatch):
    # One would be sent to an MCP server, the other to the knowledge base.
    use_tools(monkeypatch, "weather", "n_0_search", VECTOR_STORE_TOOL_NAME)
    use_vector_store(monkeypatch, None, None)

    assert offered() == {"weather"}


@pytest.mark.parametrize(
    ("ids", "provider", "searchable"),
    [
        ("vs_1", "bedrock", True),
        (None, "bedrock", False),
        (" , ", "bedrock", False),
        ("vs_1", None, False),
    ],
)
def test_the_knowledge_base_is_offered_once_it_is_set_up(
    ids: str | None,
    provider: str | None,
    searchable: bool,
    monkeypatch: pytest.MonkeyPatch,
):
    use_tools(monkeypatch)
    use_vector_store(monkeypatch, ids, provider)

    assert (VECTOR_STORE_TOOL_NAME in offered()) == searchable


def test_each_call_is_answered_with_what_its_tool_gives(
    monkeypatch: pytest.MonkeyPatch,
):
    module = use_tools(monkeypatch, "weather")
    use_vector_store(monkeypatch, "vs_1", "bedrock")
    ran_in: list[threading.Thread] = []

    def weather(city: str) -> str:
        ran_in.append(threading.current_thread())
        return f"sunny in {city}"

    async def search(*, query: str, **_: object) -> dict[str, object]:
        text = f"found for {query}"
        return {"data": [{"content": [{"type": "text", "text": text}]}]}

    monkeypatch.setattr(module, "weather", weather, raising=False)
    monkeypatch.setattr(litellm.vector_stores, "asearch", search)

    events, messages, rejections = call(
        ("weather", '{"city": "Nara"}'),
        ("gone", "{}"),
        (VECTOR_STORE_TOOL_NAME, '{"query": "hours"}'),
    )

    assert [(m["role"], m["tool_call_id"], m["name"]) for m in messages] == [
        ("tool", "t0", "weather"),
        ("tool", "t1", "gone"),
        ("tool", "t2", VECTOR_STORE_TOOL_NAME),
    ]
    assert messages[0]["content"] == "sunny in Nara"
    assert "found for hours" in messages[2]["content"]
    # A tool the model was not offered is refused, and the others still run.
    assert rejections == [messages[1]["content"]]
    assert events == [
        ToolUse(tool_use_id="t0", name="weather"),
        ToolResult(tool_use_id="t0", error=False),
        ToolUse(tool_use_id="t1", name="gone"),
        ToolResult(tool_use_id="t1", error=True),
        ToolUse(tool_use_id="t2", name=VECTOR_STORE_TOOL_NAME),
        ToolResult(tool_use_id="t2", error=False),
    ]
    # A tool that blocks must not hold up the other replies.
    assert ran_in != [threading.main_thread()]
