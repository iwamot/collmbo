from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from copy import deepcopy
from dataclasses import replace
from itertools import product

from cobito import METADATA_MAX_BYTES, NotARequestError, QueuedRequest
from litellm.types.utils import ChatCompletionMessageToolCall, Function

from app.elicitation_logic import (
    ELICITATION_EVENT_TYPE,
    PausedCall,
    paused_metadata,
    read_input_request,
)
from app.paused_run_logic import (
    IgnoredPress,
    PausedRun,
    PressedQuestion,
    RunInBucket,
    UnreadableRunError,
    build_paused_run,
    build_question,
    conversation_of,
    find_run,
    messages_in,
    metadata_holding,
    metadata_pointing_to,
    read_pressed_question,
    read_request,
    read_run,
    read_tool_call,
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
        waiting_ts="9.0",
        read=[{"ts": "0.5"}, {"ts": until_ts}],
        sent=[{"ts": from_ts}, {"ts": "2.0"}],
        request=request,
        turn=turn or [],
    )


def _read(run: dict) -> PausedRun:
    read = read_run(run)
    assert isinstance(read, PausedRun), read
    return read


def test_a_reply_of_no_ts_is_the_waiting_post():
    for ts, waiting in product(["1.000100", "9.0"], ["2.0", "10.0"]):
        assert ts_of({"text": "hi", "ts": ts}, waiting_ts=waiting) == ts
        for none in ({}, {"ts": None}, {"ts": 1}):
            assert ts_of({"text": "hi", **none}, waiting_ts=waiting) == waiting


def test_a_paused_reply_goes_on_from_its_run_as_it_stopped():
    answers = {"q": {"action": "accept", "content": {"name": "Ann"}}}
    for call, asks, state in _paused_calls():
        for request, user_id in product(REQUESTS, [None, "U1"]):
            given = deepcopy(call)
            run = _run(call, request=request, user_id=user_id)
            # What the metadata or the bucket gives back is JSON.
            kept = json.loads(json.dumps(run))
            assert kept == run
            assert kept["server"] == call.server_name
            read = _read(kept)
            assert (read.channel, read.thread_ts) == ("C1", "1.0")
            assert (read.from_ts, read.until_ts) == ("1.0", "3.0")
            assert (read.user_id, read.request) == (user_id, request)
            assert list(read.questions) == _questions(asks)
            resumed = resume(read, answers)
            assert resumed.tool_calls == (CALL,)
            assert resumed.turn == run["turn"]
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
    assert read_request(None) is None
    for request in REQUESTS:
        run = _run(call, request=request)
        assert read_request(run["request"]) == request
        assert _read(run).request == request
        # Nor does a run that says nothing of a request keep one.
        del run["request"]
        assert _read(run).request is None
    odd: list = ["x", 1, [], {}, {"channel": "C1"}, {"channel": 1, "prompt": "x"}]
    for kept in odd:
        assert isinstance(read_request(kept), NotARequestError)


CALLS = [
    ChatCompletionMessageToolCall(
        id=f"c{i}", function=Function(name=name, arguments=arguments)
    )
    for i, (name, arguments) in enumerate(
        [("n_0_delete", '{"file": "a"}'), ("weather", "{}"), (None, "{")]
    )
]


def test_a_tool_call_is_read_back_as_it_was():
    for call in CALLS:
        kept = json.loads(json.dumps(call.model_dump()))
        given = deepcopy(kept)
        assert read_tool_call(kept) == call
        assert kept == given
        # What else the provider gave with it goes back to the model too.
        extra = {**kept, "provider_specific_fields": {"signature": "s"}}
        read = read_tool_call(extra)
        assert read is not None
        assert read.model_dump()["provider_specific_fields"] == {"signature": "s"}
        odd: list = [None, 1, [], {}]
        for value in odd:
            assert read_tool_call({**kept, "id": value}) is None
            assert read_tool_call({**kept, "function": value}) is None
            function = {**kept["function"], "arguments": value}
            assert read_tool_call({**kept, "function": function}) is None
    for kept in (None, "x", 1, [], {}):
        assert read_tool_call(kept) is None


def test_an_answer_goes_on_with_every_call_left():
    for call, _, state in _paused_calls():
        for size, answers in product(range(1, 4), [{}, {"q": {"action": "decline"}}]):
            left = tuple(one.model_dump() for one in CALLS[:size])
            resumed = resume(_read(_run(replace(call, tool_calls=left))), answers)
            assert list(resumed.tool_calls) == CALLS[:size]
            assert resumed.input_responses == answers
            assert resumed.request_state == state


def test_what_does_not_say_how_to_go_on_is_no_paused_reply():
    [call, *_] = [call for call, *_ in _paused_calls()]
    run = _run(call, turn=[{"role": "assistant", "content": "Hm"}])
    given = deepcopy(run)
    odd: list = [None, "x", 1, [], [None], {}, {"a": 1}]
    for value in odd:
        assert isinstance(read_run(value), UnreadableRunError)
    for key, value in product(run, odd):
        changed = {**run, key: value}
        read = read_run(changed)
        if key in ("user_id", "from_ts"):
            # Read as nobody, and as from the start.
            assert isinstance(read, PausedRun)
            assert getattr(read, key) == (value if isinstance(value, str) else None)
        elif (
            key == "server"
            or (key == "request" and value is None)
            or (key == "turn" and value == [])
            or (key in ("channel", "thread_ts", "until_ts") and value == "x")
        ):
            assert isinstance(read, PausedRun), (key, value)
        else:
            assert isinstance(read, UnreadableRunError), (key, value)
    # One call that cannot be read keeps the others from going on alone.
    for calls in ([CALL.model_dump(), {}], [None, CALL.model_dump()]):
        assert isinstance(read_run({**run, "tool_calls": calls}), UnreadableRunError)
    assert run == given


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
    for blocks in (None, "x", [], [None], {"type": "actions"}):
        message = {"ts": "1.0", "metadata": kept, "blocks": blocks, "text": None}
        read = read_pressed_question([message], message_ts="1.0")
        assert isinstance(read, IgnoredPress)
        assert read.level == logging.INFO
        # What is no block is not shown again.
        message["blocks"] = [None, *call.blocks, "x"]
        read = read_pressed_question([message], message_ts="1.0")
        assert read == PressedQuestion("", call.blocks, {"run": run})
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
        read = conversation_of(_read(run), replies, bot_user_id="UBOT")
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
            for bucket in (None, "b"):
                found = find_run(metadata["event_payload"], bucket=bucket)
                assert found == _read(run)
    for key in ("runs/1.json", "日本"):
        payload = paused_metadata({"run_key": key})["event_payload"]
        assert find_run(payload, bucket="b") == RunInBucket("b", key)
        # The bucket may no longer be set.
        lost = find_run(payload, bucket=None)
        assert isinstance(lost, UnreadableRunError)
        assert key in str(lost)
    odd: list[dict] = [{}, {"run": None}, {"run": {}}, {"run_key": 1}]
    for payload in odd:
        assert isinstance(find_run(payload, bucket="b"), UnreadableRunError)


def test_a_run_keeps_the_part_of_the_thread_the_model_was_sent():
    [call, *_] = [call for call, *_ in _paused_calls()]
    # The post being answered has no ts when it is outside a thread.
    thread: list[dict] = [{"ts": "1.0"}, {"ts": "2.0"}, {"text": "hi"}]
    tss = ["1.0", "2.0", "9.0"]
    for end in range(1, 4):
        for start in range(end):
            run = build_paused_run(
                call,
                channel="C1",
                thread_ts="1.0",
                user_id=None,
                waiting_ts="9.0",
                read=thread[:end],
                # The oldest are left out when they are more than the model takes.
                sent=thread[start:end],
                request=None,
                turn=[],
            )
            assert (run["from_ts"], run["until_ts"]) == (tss[start], tss[end - 1])


def test_a_message_says_which_key_its_reply_is_kept_under():
    for key in ("runs/1.json", "日本", ""):
        metadata = metadata_pointing_to(key)
        assert metadata["event_type"] == ELICITATION_EVENT_TYPE
        assert metadata["event_payload"] == {"run_key": key}


def test_a_run_of_no_replies_is_kept_from_the_start_to_the_waiting_post():
    replies = [{"ts": "2.0"}, {"ts": "3.0"}]
    for read, sent in product(([], replies), repeat=2):
        run = build_paused_run(
            PausedCall((), "s", {}, (), []),
            channel="C1",
            thread_ts="1.0",
            user_id=None,
            waiting_ts="9.0",
            read=read,
            sent=sent,
            request=None,
            turn=[],
        )
        assert run["from_ts"] == ("2.0" if sent else None)
        assert run["until_ts"] == ("3.0" if read else "9.0")


def test_the_messages_are_those_slack_answered_with_in_order():
    for count in range(4):
        for messages in product(({"ts": "1.0"}, {}, "x", None), repeat=count):
            assert messages_in({"ok": True, "messages": list(messages)}) == [
                message for message in messages if isinstance(message, dict)
            ]
    odd: list = [None, b"", "messages", 1, [], {}, {"messages": None}]
    for data in [*odd, {"messages": "x"}, {"messages": {"ts": "1.0"}}]:
        assert messages_in(data) == []
