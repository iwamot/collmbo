"""What asking the model gives when LiteLLM fails.

The model is LiteLLM's own mock response, as in `reply_failures_test`. Each
run fails starting the stream or one of its chunks, in every way it can fail.
None of the functions hides the failure or takes a part of a reply for a
whole one: the failure comes out as it is, what had streamed was handed on
before it, the messages hold only turns that ended, and the model's stream is
closed.
"""

from __future__ import annotations

from collections.abc import Callable

import litellm
import litellm.main
import pytest
from cobito import TextDelta
from footfault import Failure, Patch, Result, check, run
from litellm import CustomStreamWrapper

from app import tools_service, vector_store_service
from app.litellm_service import (
    call_litellm_completion,
    start_litellm_stream,
    stream_reply_events,
)
from app.mcp import shared_tools_service
from tests.reply_failures_test import (
    BROKEN,
    CHANNEL,
    CUT_OFF,
    LIMITED,
    PERSON,
    QUIET,
    READ_QUIET,
    TOO_LONG,
    UNREACHABLE,
    Model,
)

REPLY = "It is half past nine."
ASK = [{"role": "user", "content": "what time is it?"}]
STARTING = [QUIET, LIMITED, UNREACHABLE, BROKEN, TOO_LONG]


CALLS: list[tuple[Callable[..., object], dict[str, object]]] = [
    (call_litellm_completion, {"stream": True}),
    (start_litellm_stream, {"temperature": 1.0, "tools": []}),
]


@pytest.mark.parametrize(("begin", "options"), CALLS)
def test_a_stream_is_given_or_the_failure_comes_out(
    begin: Callable[..., object], options: dict[str, object]
):
    model = Model(REPLY)
    runs = run(
        begin,
        kwargs={"messages": ASK, "user": PERSON, **options},
        patches=[Patch(litellm.acompletion, fake=model.acompletion, failures=STARTING)],
        reset=[model],
    )
    assert isinstance(next(runs).return_value, CustomStreamWrapper)

    def the_failure_comes_out_as_it_is(result: Result):
        assert result.raised is result.failures()[0].effect

    check(runs, the_failure_comes_out_as_it_is)


def test_a_reply_that_fails_leaves_no_part_of_a_turn_and_no_open_stream(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(tools_service, "classic_tools", [])
    monkeypatch.setattr(shared_tools_service, "_loaded", {})
    monkeypatch.setattr(vector_store_service, "VECTOR_STORE_IDS", None)
    model = Model(REPLY)
    messages = list(ASK)

    async def no_pause(*_: object) -> None:
        raise AssertionError("nothing here asks for input")

    unanswered = Failure(model.answer_nothing, label="a stream with no event")
    runs = run(
        stream_reply_events,
        kwargs={
            "channel": CHANNEL,
            "user_id": PERSON,
            "messages": messages,
            "pause": no_pause,
            "asked": True,
        },
        patches=[
            Patch(
                litellm.acompletion,
                fake=model.acompletion,
                failures=[*STARTING, unanswered],
            ),
            Patch(
                litellm.main.async_mock_completion_streaming_obj,
                failures=[READ_QUIET, CUT_OFF],
            ),
            Patch(CustomStreamWrapper.aclose, fake=model.close),
        ],
        reset=[model, messages],
    )

    def streamed(result: Result) -> str:
        assert all(isinstance(event, TextDelta) for event in result.return_value)
        return "".join(event.text for event in result.return_value)

    assert streamed(next(runs)) == REPLY
    assert model.left_open() == 0
    assert messages == [*ASK, {"role": "assistant", "content": REPLY}]

    def the_reply_fails(result: Result):
        assert result.raised is not None

    def the_streams_are_closed(result: Result):
        assert model.left_open() == 0

    def what_streamed_is_the_start_of_the_reply(result: Result):
        # Nothing has when the stream could not be started.
        text = streamed(result) if result.return_value else ""
        assert REPLY.startswith(text)

    def no_part_of_a_turn_is_kept(result: Result):
        assert messages == ASK

    check(
        runs,
        the_reply_fails,
        the_streams_are_closed,
        what_streamed_is_the_start_of_the_reply,
        no_part_of_a_turn_is_kept,
    )
