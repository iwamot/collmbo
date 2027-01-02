from __future__ import annotations

import logging

import pytest
from cobito import NotARequestError, QueuedRequest
from litellm.types.utils import ChatCompletionMessageToolCall, Function

from app.elicitation_logic import Paused, PausedCall, Question, Resumed
from app.paused_run_logic import (
    IgnoredPress,
    KeepInBucket,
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
    place_to_keep,
    read_pressed_question,
    read_request,
    read_run,
    read_tool_call,
    resume,
    ts_of,
)

# --- what is kept -------------------------------------------------------------

CALL = ChatCompletionMessageToolCall(
    id="c1", function=Function(name="n_0_book", arguments='{"day": "日"}')
)
CALL_KEPT = {
    "id": "c1",
    "type": "function",
    "function": {"name": "n_0_book", "arguments": '{"day": "日"}'},
}
# Its arguments were cut short.
CUT = ChatCompletionMessageToolCall(
    id="c2", function=Function(name=None, arguments="{")
)
CUT_KEPT = {
    "id": "c2",
    "type": "function",
    "function": {"name": None, "arguments": "{"},
}
QUESTION = Question("u", "Sign in", url="https://a.example/")
REQUESTS = {
    "u": {
        "method": "elicitation/create",
        "params": {"mode": "url", "message": "Sign in", "url": "https://a.example/"},
    }
}
RESULT = {"inputRequests": REQUESTS, "requestState": "s1"}
BUTTONS = {"type": "actions", "block_id": "elicitation.actions", "elements": []}
HEAD = {"type": "section", "text": {"type": "mrkdwn", "text": "*Tickets* asks:"}}
PAUSED_CALL = PausedCall(
    tool_calls=(CALL_KEPT, CUT_KEPT),
    server_name="Tickets",
    result=RESULT,
    questions=(QUESTION,),
    blocks=[HEAD, BUTTONS],
)
HM = {"role": "assistant", "content": "Hm"}
NOON = {"role": "tool", "tool_call_id": "c0", "content": "Noon."}
RUN = {
    "channel": "C1",
    "thread_ts": "1.0",
    "user_id": "U1",
    "from_ts": "2.0",
    "until_ts": "3.0",
    "request": None,
    "turn": [HM, NOON],
    "tool_calls": [CALL_KEPT, CUT_KEPT],
    "server": "Tickets",
    "result": RESULT,
}
PAUSED_RUN = PausedRun(
    channel="C1",
    thread_ts="1.0",
    user_id="U1",
    from_ts="2.0",
    until_ts="3.0",
    request=None,
    turn=(HM, NOON),
    tool_calls=(CALL, CUT),
    questions=(QUESTION,),
    request_state="s1",
)
SUM_UP = QueuedRequest(channel="C1", prompt="Sum up the day.")
SUM_UP_KEPT = {
    "channel": "C1",
    "prompt": "Sum up the day.",
    "slack_message": None,
    "thread_ts": None,
}


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ({"text": "hi", "ts": "1.000100"}, "1.000100"),
        # A post outside a thread is read without its ts.
        ({"text": "hi"}, "9.0"),
        ({"ts": None}, "9.0"),
        ({"ts": 1}, "9.0"),
    ],
)
def test_ts_of(reply: dict, expected: str):
    assert ts_of(reply, waiting_ts="9.0") == expected


@pytest.mark.parametrize(
    ("read", "sent", "user_id", "request_", "turn", "expected"),
    [
        # The oldest reply was more than the model takes.
        (
            [{"ts": "1.0"}, {"ts": "2.0"}, {"ts": "3.0"}],
            [{"ts": "2.0"}, {"ts": "3.0"}],
            "U1",
            None,
            [HM, NOON],
            RUN,
        ),
        # The model's thinking is not kept.
        (
            [{"ts": "2.0"}, {"ts": "3.0"}],
            [{"ts": "2.0"}, {"ts": "3.0"}],
            "U1",
            None,
            [{**HM, "thinking_blocks": [{"type": "thinking", "thinking": "x"}]}, NOON],
            RUN,
        ),
        (
            [{"ts": "2.0"}, {"ts": "3.0"}],
            [{"ts": "2.0"}, {"ts": "3.0"}],
            None,
            SUM_UP,
            [],
            {**RUN, "user_id": None, "request": SUM_UP_KEPT, "turn": []},
        ),
        # The post being answered has no ts when it is outside a thread.
        (
            [{"ts": "2.0"}, {"text": "hi"}],
            [{"text": "hi"}],
            "U1",
            None,
            [HM, NOON],
            {**RUN, "from_ts": "9.0", "until_ts": "9.0"},
        ),
        # A conversation of no replies.
        (
            [],
            [],
            "U1",
            None,
            [HM, NOON],
            {**RUN, "from_ts": None, "until_ts": "9.0"},
        ),
        (
            [{"ts": "3.0"}],
            [],
            "U1",
            None,
            [HM, NOON],
            {**RUN, "from_ts": None, "until_ts": "3.0"},
        ),
    ],
)
def test_build_paused_run(
    read: list[dict],
    sent: list[dict],
    user_id: str | None,
    request_: QueuedRequest | None,
    turn: list[dict],
    expected: dict,
):
    run = build_paused_run(
        PAUSED_CALL,
        channel="C1",
        thread_ts="1.0",
        user_id=user_id,
        waiting_ts="9.0",
        read=read,
        sent=sent,
        request=request_,
        turn=turn,
    )

    assert run == expected


def _metadata(payload: dict) -> dict:
    return {"event_type": "collmbo_elicitation", "event_payload": payload}


# Slack takes 4000 bytes of ASCII JSON with slashes escaped, so "日" takes six
# and "/" two. What is around the text is some 70.
@pytest.mark.parametrize(
    ("run", "expected"),
    [
        ({}, _metadata({"run": {}})),
        ({"x": "a" * 3900}, _metadata({"run": {"x": "a" * 3900}})),
        ({"x": "a" * 4000}, None),
        ({"x": "/" * 1950}, _metadata({"run": {"x": "/" * 1950}})),
        ({"x": "/" * 2000}, None),
        ({"x": "日" * 650}, _metadata({"run": {"x": "日" * 650}})),
        ({"x": "日" * 667}, None),
        ({"x": {1}}, None),
        # Python writes no more than 4300 digits.
        ({"x": 10**5000}, None),
    ],
    ids=[
        "empty",
        "a fits",
        "a",
        "/ fits",
        "/",
        "日 fits",
        "日",
        "no JSON",
        "5001 digits",
    ],
)
def test_metadata_holding(run: dict, expected: dict | None):
    assert metadata_holding(run) == expected


@pytest.mark.parametrize(
    ("run", "bucket", "expected"),
    [
        # The message comes first, with a bucket or without one.
        ({"x": "a"}, None, _metadata({"run": {"x": "a"}})),
        ({"x": "a"}, "runs", _metadata({"run": {"x": "a"}})),
        ({"x": "a" * 4000}, "runs", KeepInBucket("runs")),
        ({"x": "a" * 4000}, None, None),
        ({"x": {1}}, None, None),
    ],
    ids=["fits", "fits, bucket", "too long, bucket", "too long", "no JSON"],
)
def test_place_to_keep(run: dict, bucket: str | None, expected: object):
    assert place_to_keep(run, bucket=bucket) == expected


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("runs/1.json", _metadata({"run_key": "runs/1.json"})),
        ("日本", _metadata({"run_key": "日本"})),
    ],
)
def test_metadata_pointing_to(key: str, expected: dict):
    assert metadata_pointing_to(key) == expected


@pytest.mark.parametrize(
    ("call", "metadata", "expected"),
    [
        (
            PAUSED_CALL,
            _metadata({"run_key": "runs/1.json"}),
            Paused(
                blocks=[HEAD, BUTTONS],
                text="Tickets asks:\nSign in\nhttps://a.example/",
                metadata=_metadata({"run_key": "runs/1.json"}),
            ),
        )
    ],
)
def test_build_question(call: PausedCall, metadata: dict, expected: Paused):
    assert build_question(call, metadata=metadata) == expected


# --- the question that was pressed --------------------------------------------


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (
            {"ok": True, "messages": [{"ts": "1.0"}, "x", {}, None, {"ts": "2.0"}]},
            [{"ts": "1.0"}, {}, {"ts": "2.0"}],
        ),
        ({"messages": []}, []),
        ({"messages": None}, []),
        ({"messages": "x"}, []),
        ({"messages": {"ts": "1.0"}}, []),
        ({}, []),
        ([], []),
        (None, []),
        (b"", []),
        ("messages", []),
        (1, []),
    ],
)
def test_messages_in(data: object, expected: list[dict]):
    assert messages_in(data) == expected


NOT_KEPT = IgnoredPress(
    "Pressed a question that keeps no paused reply", logging.WARNING
)
ANSWERED = IgnoredPress("Pressed a question that was answered already", logging.INFO)
ASKING = {
    "ts": "1.0",
    "text": "asks",
    "blocks": [HEAD, BUTTONS],
    "metadata": _metadata({"run": RUN}),
}


@pytest.mark.parametrize(
    ("messages", "expected"),
    [
        ([ASKING], PressedQuestion("asks", [HEAD, BUTTONS], {"run": RUN})),
        (
            [{"ts": "0.5", "text": "before"}, ASKING, {**ASKING, "text": "later"}],
            PressedQuestion("asks", [HEAD, BUTTONS], {"run": RUN}),
        ),
        (
            [{**ASKING, "metadata": _metadata({"run_key": "runs/1.json"})}],
            PressedQuestion("asks", [HEAD, BUTTONS], {"run_key": "runs/1.json"}),
        ),
        (
            [{**ASKING, "text": None}],
            PressedQuestion("", [HEAD, BUTTONS], {"run": RUN}),
        ),
        # What is no block is not shown again.
        (
            [{**ASKING, "blocks": [None, HEAD, BUTTONS, "x"]}],
            PressedQuestion("asks", [HEAD, BUTTONS], {"run": RUN}),
        ),
        # Another message, or one that keeps nothing.
        ([], NOT_KEPT),
        ([{**ASKING, "ts": "2.0"}], NOT_KEPT),
        ([{**ASKING, "metadata": None}], NOT_KEPT),
        ([{**ASKING, "metadata": {"event_type": "other"}}], NOT_KEPT),
        ([{"ts": "1.0", "blocks": [HEAD, BUTTONS]}], NOT_KEPT),
        ([{**ASKING, "metadata": None, "blocks": []}], NOT_KEPT),
        # Someone's Slack still showed the buttons.
        ([{**ASKING, "blocks": [HEAD]}], ANSWERED),
        ([{**ASKING, "blocks": []}], ANSWERED),
        ([{**ASKING, "blocks": [None]}], ANSWERED),
        ([{**ASKING, "blocks": None}], ANSWERED),
        ([{**ASKING, "blocks": "x"}], ANSWERED),
        ([{**ASKING, "blocks": BUTTONS}], ANSWERED),
    ],
)
def test_read_pressed_question(
    messages: list[dict], expected: PressedQuestion | IgnoredPress
):
    assert read_pressed_question(messages, message_ts="1.0") == expected


# --- reading it back ----------------------------------------------------------


@pytest.mark.parametrize(
    ("kept", "expected"),
    [
        (CALL_KEPT, CALL),
        (CUT_KEPT, CUT),
        # What else the provider gave with it goes back to the model too.
        (
            {**CALL_KEPT, "provider_specific_fields": {"signature": "s"}},
            ChatCompletionMessageToolCall(
                id="c1",
                function=Function(name="n_0_book", arguments='{"day": "日"}'),
                provider_specific_fields={"signature": "s"},
            ),
        ),
        ({**CALL_KEPT, "id": None}, None),
        ({**CALL_KEPT, "id": 1}, None),
        ({**CALL_KEPT, "function": None}, None),
        ({**CALL_KEPT, "function": []}, None),
        ({**CALL_KEPT, "function": {}}, None),
        ({**CALL_KEPT, "function": {"name": "x", "arguments": None}}, None),
        ({**CALL_KEPT, "function": {"name": "x", "arguments": {}}}, None),
        ({**CALL_KEPT, "function": {"name": 1, "arguments": "{}"}}, None),
        ({}, None),
        ([], None),
        (None, None),
        ("x", None),
        (1, None),
    ],
)
def test_read_tool_call(kept: object, expected: ChatCompletionMessageToolCall | None):
    assert read_tool_call(kept) == expected


@pytest.mark.parametrize(
    ("kept", "expected"),
    [
        (None, None),
        (SUM_UP_KEPT, SUM_UP),
        (
            {
                "channel": "C1",
                "prompt": "日本",
                "slack_message": "",
                "thread_ts": "1.0",
            },
            QueuedRequest("C1", "日本", slack_message="", thread_ts="1.0"),
        ),
    ],
)
def test_read_request(kept: object, expected: QueuedRequest | None):
    assert read_request(kept) == expected


@pytest.mark.parametrize(
    "kept",
    [
        "x",
        1,
        [],
        {},
        {"channel": "C1"},
        {"channel": 1, "prompt": "x"},
        # What JSON cannot hold, or Python cannot write as it.
        {"channel": "C1", "prompt": {1}},
        {"channel": "C1", "prompt": 10**5000},
    ],
)
def test_read_request_of_no_request(kept: object):
    assert isinstance(read_request(kept), NotARequestError)


@pytest.mark.parametrize(
    ("kept", "expected"),
    [
        (RUN, PAUSED_RUN),
        (
            {
                "channel": "C1",
                "thread_ts": "1.0",
                "until_ts": "3.0",
                "tool_calls": [CALL_KEPT],
                "turn": [],
                "result": {"inputRequests": REQUESTS},
            },
            PausedRun(
                channel="C1",
                thread_ts="1.0",
                # For nobody, and from the start, as when they are not said.
                user_id=None,
                from_ts=None,
                until_ts="3.0",
                request=None,
                turn=(),
                tool_calls=(CALL,),
                questions=(QUESTION,),
                request_state=None,
            ),
        ),
        (
            {
                **RUN,
                "user_id": 1,
                "from_ts": [],
                "request": SUM_UP_KEPT,
                "server": None,
                "result": {"inputRequests": REQUESTS, "requestState": 1},
            },
            PausedRun(
                channel="C1",
                thread_ts="1.0",
                user_id=None,
                from_ts=None,
                until_ts="3.0",
                request=SUM_UP,
                turn=(HM, NOON),
                tool_calls=(CALL, CUT),
                questions=(QUESTION,),
                request_state=None,
            ),
        ),
        # The state a server gave can be empty.
        (
            {**RUN, "result": {"inputRequests": REQUESTS, "requestState": ""}},
            PausedRun(
                channel="C1",
                thread_ts="1.0",
                user_id="U1",
                from_ts="2.0",
                until_ts="3.0",
                request=None,
                turn=(HM, NOON),
                tool_calls=(CALL, CUT),
                questions=(QUESTION,),
                request_state="",
            ),
        ),
    ],
)
def test_read_run(kept: object, expected: PausedRun):
    assert read_run(kept) == expected


NO_OBJECT = "The paused reply is no JSON object"
NOWHERE = "The paused reply does not say where it goes on"
NO_MESSAGES = "The paused reply's messages are no list of objects"
NO_CALLS = "The paused reply has no tool calls to go on with"
NO_QUESTION = "The paused reply's question: it asks for nothing Collmbo can show"


@pytest.mark.parametrize(
    ("kept", "expected"),
    [
        (None, NO_OBJECT),
        ("x", NO_OBJECT),
        (1, NO_OBJECT),
        ([], NO_OBJECT),
        ({}, NOWHERE),
        ({**RUN, "channel": None}, NOWHERE),
        ({**RUN, "channel": 1}, NOWHERE),
        ({**RUN, "thread_ts": None}, NOWHERE),
        ({**RUN, "thread_ts": 1.0}, NOWHERE),
        ({**RUN, "until_ts": None}, NOWHERE),
        ({**RUN, "until_ts": []}, NOWHERE),
        (
            {**RUN, "request": "x"},
            "The paused reply's request: A queued request is a JSON object.",
        ),
        ({**RUN, "turn": None}, NO_MESSAGES),
        ({**RUN, "turn": "x"}, NO_MESSAGES),
        ({**RUN, "turn": {}}, NO_MESSAGES),
        ({**RUN, "turn": [HM, None]}, NO_MESSAGES),
        ({**RUN, "tool_calls": None}, NO_CALLS),
        ({**RUN, "tool_calls": "x"}, NO_CALLS),
        ({**RUN, "tool_calls": []}, NO_CALLS),
        ({**RUN, "tool_calls": [{}]}, NO_CALLS),
        # One call that cannot be read keeps the others from going on alone.
        ({**RUN, "tool_calls": [CALL_KEPT, {}]}, NO_CALLS),
        ({**RUN, "tool_calls": [None, CALL_KEPT]}, NO_CALLS),
        ({**RUN, "result": None}, NO_QUESTION),
        ({**RUN, "result": []}, NO_QUESTION),
        ({**RUN, "result": {}}, NO_QUESTION),
    ],
)
def test_read_run_of_what_cannot_go_on(kept: object, expected: str):
    read = read_run(kept)

    assert isinstance(read, UnreadableRunError)
    assert str(read) == expected


@pytest.mark.parametrize(
    ("payload", "bucket", "expected"),
    [
        ({"run": RUN}, None, PAUSED_RUN),
        ({"run": RUN}, "b", PAUSED_RUN),
        ({"run_key": "runs/1.json"}, "b", RunInBucket("b", "runs/1.json")),
        ({"run_key": "日本"}, "b", RunInBucket("b", "日本")),
    ],
)
def test_find_run(payload: dict, bucket: str | None, expected: PausedRun | RunInBucket):
    assert find_run(payload, bucket=bucket) == expected


@pytest.mark.parametrize(
    ("payload", "bucket", "expected"),
    [
        # The bucket may no longer be set.
        (
            {"run_key": "runs/1.json"},
            None,
            (
                "The paused reply is in a bucket, as runs/1.json, and PAUSED_RUN_BUCKET "
                "is not set"
            ),
        ),
        ({}, "b", "The message keeps no paused reply"),
        ({"run_key": 1}, "b", "The message keeps no paused reply"),
        ({"run": None}, "b", NO_OBJECT),
        ({"run": {}}, "b", NOWHERE),
    ],
)
def test_find_run_that_cannot_be_got_at(
    payload: dict, bucket: str | None, expected: str
):
    found = find_run(payload, bucket=bucket)

    assert isinstance(found, UnreadableRunError)
    assert str(found) == expected


# --- going on with it ---------------------------------------------------------


def _paused_at(
    from_ts: str | None, until_ts: str, request: QueuedRequest | None = None
) -> PausedRun:
    return PausedRun(
        channel="C1",
        thread_ts="1.0",
        user_id="U1",
        from_ts=from_ts,
        until_ts=until_ts,
        request=request,
        turn=(),
        tool_calls=(CALL,),
        questions=(QUESTION,),
        request_state=None,
    )


ONE = {"ts": "1.0", "text": "one", "user": "U1"}
TWO = {"ts": "2.0", "text": "two", "user": "U1"}
THREE = {"ts": "3.0", "text": "three", "user": "U1"}
# What Collmbo posted for a request from outside Slack.
OPENING = {
    "ts": "2.0",
    "text": "Sum up the day.",
    "user": "UBOT",
    "metadata": {"event_type": "cobito_opening", "event_payload": {}},
}


@pytest.mark.parametrize(
    ("run", "replies", "expected"),
    [
        (_paused_at("1.0", "2.0"), [ONE, TWO, THREE], [ONE, TWO]),
        (_paused_at("2.0", "3.0"), [ONE, TWO, THREE], [TWO, THREE]),
        # One that does not say where it starts.
        (_paused_at(None, "2.0"), [ONE, TWO, THREE], [ONE, TWO]),
        # A request comes last, from nobody.
        (
            _paused_at("1.0", "2.0", SUM_UP),
            [ONE, TWO, THREE],
            [ONE, TWO, {"text": "Sum up the day.", "ts": "2.0"}],
        ),
        # An opening that posted the prompt gives way to it.
        (
            _paused_at("1.0", "2.0", SUM_UP),
            [ONE, OPENING, THREE],
            [ONE, {"text": "Sum up the day.", "ts": "2.0"}],
        ),
    ],
)
def test_conversation_of(run: PausedRun, replies: list[dict], expected: list[dict]):
    assert conversation_of(run, replies, bot_user_id="UBOT") == expected


@pytest.mark.parametrize(
    ("run", "responses", "expected"),
    [
        (
            PAUSED_RUN,
            {"u": {"action": "accept"}},
            Resumed(
                tool_calls=(CALL, CUT),
                turn=[HM, NOON],
                input_responses={"u": {"action": "accept"}},
                request_state="s1",
            ),
        ),
        (
            _paused_at("1.0", "2.0"),
            {},
            Resumed(
                tool_calls=(CALL,), turn=[], input_responses={}, request_state=None
            ),
        ),
    ],
)
def test_resume(run: PausedRun, responses: dict[str, dict], expected: Resumed):
    assert resume(run, responses) == expected
