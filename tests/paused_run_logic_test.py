from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from copy import deepcopy
from dataclasses import replace
from itertools import product

from cobito import METADATA_MAX_BYTES, QueuedRequest
from litellm.types.utils import ChatCompletionMessageToolCall, Function

from app.elicitation_logic import (
    PausedCall,
    paused_metadata,
    read_input_request,
    read_questions,
)
from app.paused_run_logic import (
    IgnoredPress,
    PressedQuestion,
    RunInBucket,
    build_paused_run,
    build_question,
    conversation_of,
    find_run,
    metadata_holding,
    questions_of,
    read_pressed_question,
    request_of,
    resume,
    ts_of,
)
from tests.elicitation_logic_test import SERVERS, _asks, _questions, _required

REQUESTS = [
    None,
    QueuedRequest(channel="C1", prompt="Sum up the day."),
    QueuedRequest(channel="C1", prompt="日本", slack_message="", thread_ts="1.0"),
]
CALL = ChatCompletionMessageToolCall(
    id="c0", function=Function(name="n_0_book", arguments="{}")
)
STATES = [None, "", "s1"]


def _paused_calls() -> Iterator[tuple[PausedCall, tuple, str | None]]:
    """Calls that stopped, each with what it asks and its server's state."""
    for asks, (name, _), state in product(_asks(2), SERVERS, STATES):
        if not asks:
            continue
        required = _required({ask.key: ask.request() for ask in asks}, state)
        paused = read_input_request(required, tool_call=CALL, server_name=name)
        assert isinstance(paused, PausedCall)
        yield paused, asks, state


def _run(
    call: PausedCall,
    *,
    user_id: str | None = "U1",
    from_ts: str = "1.0",
    until_ts: str = "3.0",
    request: QueuedRequest | None = None,
    turn: list[dict] | None = None,
) -> dict:
    return build_paused_run(
        call,
        channel="C1",
        thread_ts="1.0",
        user_id=user_id,
        from_ts=from_ts,
        until_ts=until_ts,
        request=request,
        turn=turn or [],
    )


def test_a_reply_of_no_ts_is_the_waiting_post():
    for ts, waiting in product(["1.000100", "9.0"], ["2.0", "10.0"]):
        assert ts_of({"text": "hi", "ts": ts}, waiting_ts=waiting) == ts
        assert ts_of({"text": "hi"}, waiting_ts=waiting) == waiting


def test_a_paused_reply_goes_on_from_its_run_as_it_stopped():
    answers = {"q": {"action": "accept", "content": {"name": "Ann"}}}
    for call, asks, state in _paused_calls():
        for request, user_id in product(REQUESTS, [None, "U1"]):
            given = deepcopy(call)
            run = _run(call, request=request, user_id=user_id)
            # What the metadata or the bucket gives back is JSON.
            kept = json.loads(json.dumps(run))
            assert kept == run
            assert (kept["channel"], kept["thread_ts"]) == ("C1", "1.0")
            assert (kept["user_id"], kept["server"]) == (user_id, call.server_name)
            assert request_of(kept) == request
            assert questions_of(kept) == _questions(asks)
            resumed = resume(kept, answers)
            assert resumed.tool_calls == call.tool_calls
            assert resumed.input_responses == answers
            assert resumed.request_state == state
            assert call == given


def test_a_run_keeps_the_turn_without_the_models_thinking():
    [call, *_] = [call for call, *_ in _paused_calls()]
    said = {"role": "assistant", "content": "Let me look."}
    thought = {**said, "thinking_blocks": [{"type": "thinking", "thinking": "Hm"}]}
    answered = {"role": "tool", "tool_call_id": "c0", "content": "Noon."}
    for size in range(4):
        for turn in product([said, thought, answered], repeat=size):
            given = deepcopy(turn)
            run = _run(call, turn=list(turn))
            assert run["turn"] == [said if m is thought else m for m in turn]
            assert turn == given


def test_a_request_is_read_back_from_a_run_that_keeps_one():
    [call, *_] = [call for call, *_ in _paused_calls()]
    for request in REQUESTS:
        run = _run(call, request=request)
        assert request_of(run) == request
        # Nor does a run that says nothing of a request keep one.
        del run["request"]
        assert request_of(run) is None


def test_the_questions_of_a_run_are_those_its_server_asked():
    for call, asks, _ in _paused_calls():
        run = _run(call)
        assert questions_of(run) == _questions(asks)
        assert questions_of(run) == read_questions(call.result["inputRequests"])


def test_an_answer_goes_on_with_every_call_left():
    for call, _, state in _paused_calls():
        for size, answers in product(range(3), [{}, {"q": {"action": "decline"}}]):
            left = tuple({"id": f"c{i}"} for i in range(size))
            resumed = resume(_run(replace(call, tool_calls=left)), answers)
            assert resumed.tool_calls == left
            assert resumed.input_responses == answers
            assert resumed.request_state == state


def test_the_metadata_holds_a_run_up_to_what_slack_takes():
    # Slack counts ASCII JSON with slashes escaped, so "日" takes six bytes and
    # "/" two.
    for filler, width in (("a", 1), ("/", 2), ("日", 6)):
        empty = json.dumps(paused_metadata({"run": {"x": ""}}), separators=(",", ":"))
        most = (METADATA_MAX_BYTES - len(empty)) // width
        # Slack's own spacing is not known, so the edge is found, not assumed.
        fits = [
            metadata_holding({"x": filler * count}) is not None
            for count in range(most - 60, most + 60)
        ]
        assert fits == sorted(fits, reverse=True), filler
        assert fits[0], filler
        assert not fits[-1], filler
    for run in ({}, {"turn": [], "日": None}):
        given = deepcopy(run)
        assert metadata_holding(run) == paused_metadata({"run": given})
        assert run == given


def test_the_message_asks_what_the_call_stopped_for():
    for call, asks, _ in _paused_calls():
        for metadata in (
            paused_metadata({"run": {}}),
            paused_metadata({"run_key": ""}),
        ):
            question = build_question(call, metadata=metadata)
            assert question.blocks == call.blocks
            assert question.metadata == metadata
            assert question.text.startswith(f"{call.server_name} asks:")
            assert all(ask.message in question.text for ask in asks)


def test_a_press_answers_only_a_question_that_still_waits():
    [call, *_] = [call for call, *_ in _paused_calls()]
    run = _run(call)
    kept = paused_metadata({"run": run})
    texts: list[dict] = [{}, {"text": ""}, {"text": "asks"}]
    for text, metadata, answered, ts in product(
        texts, [kept, None, {"event_type": "other"}], [False, True], ["1.0", "2.0"]
    ):
        message = {**text, "ts": ts, "blocks": [] if answered else call.blocks}
        if metadata is not None:
            message["metadata"] = metadata
        for around in ([], [{"ts": "0.5", "text": "before"}]):
            given = deepcopy([*around, message])
            read = read_pressed_question([*around, message], message_ts="1.0")
            if ts != "1.0" or metadata is not kept:
                assert isinstance(read, IgnoredPress)
                assert read.level == logging.WARNING
            elif answered:
                # Someone whose Slack still showed the buttons.
                assert isinstance(read, IgnoredPress)
                assert read.level == logging.INFO
            else:
                assert read == PressedQuestion(
                    text=text.get("text", ""),
                    blocks=call.blocks,
                    payload={"run": run},
                )
            assert [*around, message] == given


def test_the_conversation_is_what_the_reply_was_answering():
    [call, *_] = [call for call, *_ in _paused_calls()]
    replies = [{"ts": f"{n}.0", "text": f"post {n}", "user": "U1"} for n in range(1, 6)]
    given = deepcopy(replies)
    for first, last, request in product([None, 1, 2, 3], [3, 4, 5], REQUESTS):
        run = _run(call, from_ts=f"{first}.0", until_ts=f"{last}.0", request=request)
        if first is None:
            # One paused by a version that did not keep where it starts.
            del run["from_ts"]
        read = conversation_of(run, replies, bot_user_id="UBOT")
        kept = replies[(first or 1) - 1 : last]
        if request is None:
            assert read == kept
        else:
            # The request comes last, from nobody.
            assert read[:-1] == kept
            assert read[-1]["text"] == request.prompt
            assert "user" not in read[-1]
        assert replies == given


def test_a_paused_reply_is_in_the_message_or_where_it_says():
    for call, *_ in _paused_calls():
        run = _run(call)
        metadata = metadata_holding(run)
        if metadata is not None:
            assert find_run(metadata["event_payload"]) == run
    for key in ("runs/1.json", "日本"):
        payload = paused_metadata({"run_key": key})["event_payload"]
        assert find_run(payload) == RunInBucket(key)
