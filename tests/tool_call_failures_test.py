"""What the tools of a module an operator writes leave when one call fails.

TOOLS_MODULE_NAME names a module with tools of its own, which is loaded the
first time a reply needs the tools. The model calls one of its tools, a
tool nobody offered it, and the knowledge base search, in one round. Each run
fails one of the calls, in every way it can fail: loading the module, running
the tool, or the search.

A module that cannot be loaded fails who asks for the tools, who is not told
there are none, and the next to ask loads it again. A tool that raises fails the
reply too, with its own error, and is not shown as done; the calls after it
do not run. Every other call is answered once, in order: with what its tool
gives, or with why it could not be answered.

Tools of an MCP server are `mcp.client_failures_test`'s to check.
"""

from __future__ import annotations

import importlib
import sys
import threading
import time
from collections.abc import Callable
from itertools import product
from types import ModuleType

import litellm
import litellm.vector_stores
import pytest
from cobito import ToolResult, ToolUse
from footfault import Failure, Patch, Result, check, run
from litellm.types.utils import ChatCompletionMessageToolCall, Function

from app import tools_service, vector_store_service
from app.mcp import config_service, oauth_tools_service, shared_tools_service
from app.mcp.config_logic import normalize_mcp_config
from app.tools_logic import load_classic_tools
from app.tools_service import get_all_tools
from app.vector_store_logic import SEARCH_FAILED_MESSAGE, VECTOR_STORE_TOOL_NAME
from tests.vector_store_failures_test import FAILURES, PROVIDER, search

MODULE = "operators_tools"
CALLS = [
    ("weather", '{"city": "Nara"}'),
    ("gone", "{}"),
    (VECTOR_STORE_TOOL_NAME, '{"query": "hours"}'),
]
NAMES = [name for name, _ in CALLS]


def definition(name: str) -> dict:
    parameters = {"type": "object", "properties": {}}
    return {"type": "function", "function": {"name": name, "parameters": parameters}}


def names_of(tools: list[dict]) -> list[str]:
    return [tool["function"]["name"] for tool in tools]


class Weather:
    """The operator's tool, noting the threads it ran in."""

    def __init__(self) -> None:
        self.ran_in: list[threading.Thread] = []

    def tell(self, city: str) -> str:
        self.ran_in.append(threading.current_thread())
        return f"sunny in {city}"


# How the operator's code fails: as it is loaded, and as its tool runs.
UNLOADABLE = [Failure(ModuleNotFoundError(MODULE)), Failure(SyntaxError("typo"))]
TOOL_FAILURES = [Failure(TimeoutError("no answer")), Failure(KeyError("city"))]


def is_the_operators(name: str, *_: object) -> bool:
    return name == MODULE


def use_module(monkeypatch: pytest.MonkeyPatch, weather: Weather) -> None:
    module = ModuleType(MODULE)
    # An MCP server's tool and the knowledge base search have these names.
    names = ["weather", "n_0_search", VECTOR_STORE_TOOL_NAME]
    monkeypatch.setattr(module, "tools", [definition(n) for n in names], raising=False)
    monkeypatch.setattr(
        module, "weather", lambda **arguments: weather.tell(**arguments), raising=False
    )
    monkeypatch.setitem(sys.modules, MODULE, module)
    monkeypatch.setattr(tools_service, "TOOLS_MODULE_NAME", MODULE)
    monkeypatch.setattr(config_service, "mcp_config", normalize_mcp_config(None))
    monkeypatch.setattr(shared_tools_service, "_loaded", {})


# Every library imports through the same function; only the operator's module
# fails.
LOADING = Patch(
    importlib.import_module,
    failures=[Failure(f.effect, when=is_the_operators) for f in UNLOADABLE],
)


def the_failure_comes_out(result: Result):
    assert result.raised is result.failures()[0].effect


def test_a_module_gives_its_tools_or_loading_it_fails(monkeypatch: pytest.MonkeyPatch):
    use_module(monkeypatch, Weather())
    runs = run(load_classic_tools, args=[MODULE], patches=[LOADING])
    assert "weather" in names_of(next(runs).return_value)
    check(runs, the_failure_comes_out)
    assert load_classic_tools(None) == []


@pytest.mark.parametrize("ask", [tools_service.get_classic_tools, get_all_tools])
def test_the_tools_are_loaded_or_asking_fails_and_the_next_to_ask_loads_them(
    ask: Callable[[], list[dict]], monkeypatch: pytest.MonkeyPatch
):
    use_module(monkeypatch, Weather())
    monkeypatch.setattr(vector_store_service, "VECTOR_STORE_IDS", None)

    def just_started() -> None:
        monkeypatch.setattr(tools_service, "classic_tools", None)

    runs = run(ask, patches=[LOADING], reset=[just_started])
    # A tool whose name is taken is not offered.
    offered = ["weather"]
    assert names_of(next(runs).return_value) == offered

    def the_next_to_ask_loads_them(result: Result):
        assert names_of(ask()) == offered

    check(runs, the_failure_comes_out, the_next_to_ask_loads_them)


def test_a_persons_own_tools_are_offered_to_them_alone_while_signed_in(
    monkeypatch: pytest.MonkeyPatch,
):
    use_module(monkeypatch, Weather())
    monkeypatch.setattr(vector_store_service, "VECTOR_STORE_IDS", None)
    monkeypatch.setattr(tools_service, "classic_tools", [])
    now = int(time.time())
    sessions = {
        person: {"mail": {"expires_at": now + left, "tools": [definition(person)]}}
        for person, left in (("U1", 3600), ("U2", 3600), ("U3", -1))
    }
    monkeypatch.setattr(oauth_tools_service, "user_oauth_sessions", sessions)
    for channel, person in product((None, "C1", "D1"), (None, "U1", "U2", "U3")):
        own = channel == "D1" and person in ("U1", "U2")
        offered = names_of(get_all_tools(channel=channel, user_id=person))
        assert offered == ([person] if own else []), (channel, person)


def test_a_tool_gives_what_it_returns_or_its_own_error():
    weather = Weather()
    module = ModuleType(MODULE)
    vars(module)["weather"] = lambda **arguments: weather.tell(**arguments)
    runs = run(
        tools_service.process_classic_tool_call,
        kwargs={
            "tools_module": module,
            "tool_name": "weather",
            "arguments": {"city": "Nara"},
        },
        patches=[Patch(weather.tell, failures=TOOL_FAILURES)],
    )
    assert next(runs).return_value == "sunny in Nara"
    check(runs, the_failure_comes_out)


def tool_call(name: str) -> ChatCompletionMessageToolCall:
    return ChatCompletionMessageToolCall(
        id=name, function=Function(name=name, arguments=dict(CALLS)[name])
    )


@pytest.mark.parametrize("name", ["weather", VECTOR_STORE_TOOL_NAME])
def test_a_call_adds_one_answer_or_raises_and_adds_none(
    name: str, monkeypatch: pytest.MonkeyPatch
):
    weather = Weather()
    use_module(monkeypatch, weather)
    monkeypatch.setattr(vector_store_service, "VECTOR_STORE_IDS", "vs_1")
    monkeypatch.setattr(vector_store_service, "VECTOR_STORE_PROVIDER", PROVIDER)
    messages: list[dict] = []

    runs = run(
        tools_service.process_tool_call,
        kwargs={
            "tool_call": tool_call(name),
            "messages": messages,
            "files": [],
            "tool_names": frozenset({name}),
            "no_auth_servers": [],
            "bearer_servers": [],
        },
        patches=[
            Patch(weather.tell, failures=TOOL_FAILURES),
            Patch(litellm.vector_stores.asearch, fake=search, failures=FAILURES),
        ],
        reset=[messages],
    )
    assert next(runs).return_value is None

    def a_call_that_raises_adds_nothing_and_any_other_one_answer(result: Result):
        raised = result.raised is not None
        assert raised == bool(result.failed_calls(to=weather.tell))
        answered = [(m["role"], m["tool_call_id"], m["name"]) for m in messages]
        assert answered == ([] if raised else [("tool", name, name)])

    check(runs, a_call_that_raises_adds_nothing_and_any_other_one_answer)


async def no_pause(*_: object) -> None:
    raise AssertionError("nothing here asks for input")


def test_each_call_is_answered_once_unless_its_tool_raises(
    monkeypatch: pytest.MonkeyPatch,
):
    weather = Weather()
    use_module(monkeypatch, weather)
    monkeypatch.setattr(vector_store_service, "VECTOR_STORE_IDS", "vs_1")
    monkeypatch.setattr(vector_store_service, "VECTOR_STORE_PROVIDER", PROVIDER)

    messages: list[dict] = []
    rejections: list[str] = []
    runs = run(
        tools_service.process_tool_calls,
        kwargs={
            "tool_calls": [tool_call(name) for name in NAMES],
            "messages": messages,
            "turn_start": 0,
            "tool_names": frozenset({"weather", VECTOR_STORE_TOOL_NAME}),
            "rejections": rejections,
            "pause": no_pause,
        },
        patches=[
            Patch(weather.tell, failures=TOOL_FAILURES),
            Patch(litellm.vector_stores.asearch, fake=search, failures=FAILURES),
        ],
        reset=[weather, messages, rejections],
    )
    next(runs)
    contents = [message["content"] for message in messages]
    assert contents[0] == "sunny in Nara"
    assert "what vs_1 holds" in contents[2]

    def ended(result: Result) -> list[str | None]:
        return [
            event.tool_use_id
            for event in result.return_value
            if isinstance(event, ToolResult)
        ]

    def a_tool_that_raises_fails_the_reply_with_its_own_error(result: Result):
        failed = result.failed_calls(to=weather.tell)
        assert result.raised is (result.failures()[0].effect if failed else None)

    def a_tool_that_raises_is_not_shown_as_done_and_nothing_runs_after_it(
        result: Result,
    ):
        if result.raised is not None:
            assert result.return_value == [
                ToolUse(tool_use_id="weather", name="weather")
            ]
            assert messages == []

    def otherwise_every_call_is_answered_once_in_order(result: Result):
        if result.raised is None:
            answered = [(m["role"], m["tool_call_id"], m["name"]) for m in messages]
            assert answered == [("tool", name, name) for name in NAMES]
            assert ended(result) == NAMES

    def a_failed_search_is_told_to_the_model(result: Result):
        if result.failed_calls(to=litellm.vector_stores.asearch):
            assert messages[2]["content"] == SEARCH_FAILED_MESSAGE

    def only_the_tool_nobody_offered_is_refused(result: Result):
        if result.raised is None:
            assert rejections == [messages[1]["content"]]
            refused = [
                event.tool_use_id
                for event in result.return_value
                if isinstance(event, ToolResult) and event.error
            ]
            assert refused == ["gone"]

    # A tool that blocks must not hold up the other replies.
    def the_tool_runs_apart_from_the_event_loop(result: Result):
        if not result.failed_calls(to=weather.tell):
            assert len(weather.ran_in) == 1
            assert weather.ran_in != [threading.main_thread()]

    check(
        runs,
        a_tool_that_raises_fails_the_reply_with_its_own_error,
        a_tool_that_raises_is_not_shown_as_done_and_nothing_runs_after_it,
        otherwise_every_call_is_answered_once_in_order,
        a_failed_search_is_told_to_the_model,
        only_the_tool_nobody_offered_is_refused,
        the_tool_runs_apart_from_the_event_loop,
    )
