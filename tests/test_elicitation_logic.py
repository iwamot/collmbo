from copy import deepcopy

import pytest

from app.elicitation_logic import (
    BUTTON_ACTIONS,
    ELICITATION_EVENT_TYPE,
    Problems,
    Question,
    answered_blocks,
    build_question_blocks,
    needs_time_zone,
    paused_metadata,
    question_text,
    read_answers,
    read_paused_metadata,
    read_questions,
    replies_until,
    show_problems,
    unanswerable_text,
)


def _form(message: str, properties: dict, required: list | None = None) -> dict:
    schema: dict = {"type": "object", "properties": properties}
    if required is not None:
        schema["required"] = required
    return {
        "method": "elicitation/create",
        "params": {"mode": "form", "message": message, "requestedSchema": schema},
    }


def _url(message: str, url: str) -> dict:
    return {
        "method": "elicitation/create",
        "params": {"mode": "url", "message": message, "url": url},
    }


NAME_FORM = _form("Who?", {"name": {"type": "string", "title": "Name"}}, ["name"])
WHEN_FORM = _form("When?", {"at": {"type": "string", "format": "date-time"}})
LOGIN = _url("Sign in", "https://auth.example.com/login?x=<1>&y=|")


def _questions(requests: dict) -> list[Question]:
    questions = read_questions(requests)
    assert isinstance(questions, list), questions
    return questions


@pytest.mark.parametrize(
    ("requests", "reason"),
    [
        (None, "it asks for nothing Collmbo can show"),
        ({}, "it asks for nothing Collmbo can show"),
        (
            {"a": {"method": "sampling/createMessage", "params": {}}},
            "it asks for 'sampling/createMessage', which Collmbo does not support",
        ),
        (
            {"a": NAME_FORM, "b": {"method": "roots/list"}},
            "it asks for 'roots/list', which Collmbo does not support",
        ),
        ({"a": "x"}, "it asks for None, which Collmbo does not support"),
        (
            {"a": _url("Go", "javascript:alert(1)")},
            "it asks to open a URL that is not a web address",
        ),
        (
            {"a": _url("Go", "https://")},
            "it asks to open a URL that is not a web address",
        ),
        (
            {"a": _form("Pick", {"x": {"type": "object"}})},
            "field 'x': its type 'object' cannot be asked",
        ),
    ],
)
def test_a_request_that_cannot_be_asked_in_full_says_why(requests, reason):
    assert read_questions(requests) == reason


def test_questions_keep_the_servers_order_and_keys():
    questions = _questions({"b": NAME_FORM, "a": LOGIN})
    assert [
        (q.key, q.message, q.url is not None, q.form is not None) for q in questions
    ] == [
        ("b", "Who?", False, True),
        ("a", "Sign in", True, False),
    ]


def test_the_message_names_the_server_and_asks_everything_under_shared_buttons():
    blocks = build_question_blocks(
        "Tick<ets>", _questions({"n": NAME_FORM, "u": LOGIN})
    )
    assert isinstance(blocks, list)
    assert [b["block_id"] for b in blocks] == [
        "elicitation.head",
        "message.0",
        "q0.0",
        "message.1",
        "url.1",
        "elicitation.actions",
    ]
    assert blocks[0]["text"]["text"] == "*Tick&lt;ets&gt;* asks:"
    # The server's message is shown as it is, not as mrkdwn.
    assert blocks[1]["text"] == {"type": "plain_text", "text": "Who?"}
    url_text = blocks[4]["text"]["text"]
    assert "Opens *auth.example.com*" in url_text
    assert "<https://auth.example.com/login?x=&lt;1&gt;&amp;y=%7C|" in url_text
    buttons = blocks[-1]["elements"]
    assert [
        (b["text"]["text"], b.get("style"), BUTTON_ACTIONS[b["action_id"]])
        for b in buttons
    ] == [
        ("Send", "primary", "accept"),
        ("Decline", "danger", "decline"),
        ("Cancel", None, "cancel"),
    ]


def test_urls_alone_are_approved_or_rejected():
    blocks = build_question_blocks("S", _questions({"u": LOGIN}))
    assert isinstance(blocks, list)
    assert [b["text"]["text"] for b in blocks[-1]["elements"]] == [
        "Approve",
        "Reject",
        "Cancel",
    ]


def test_a_question_without_a_message_shows_only_its_form():
    blocks = build_question_blocks(
        "S", _questions({"n": _form("", {"x": {"type": "string"}})})
    )
    assert isinstance(blocks, list)
    assert [b["block_id"] for b in blocks] == [
        "elicitation.head",
        "q0.0",
        "elicitation.actions",
    ]


@pytest.mark.parametrize(("fields", "fits"), [(47, True), (48, False)])
def test_a_message_holds_at_most_50_blocks(fields, fits):
    properties = {f"f{i}": {"type": "string"} for i in range(fields)}
    # head, message, the fields, actions
    blocks = build_question_blocks("S", _questions({"a": _form("m", properties)}))
    if fits:
        assert isinstance(blocks, list)
        assert len(blocks) == 50
    else:
        assert blocks == "it has more fields than one Slack message can hold (50)"


def test_question_text_says_who_asks_and_what():
    questions = _questions(
        {"n": NAME_FORM, "e": _form("", {"x": {"type": "string"}}), "u": LOGIN}
    )
    assert question_text("Tickets", questions).splitlines() == [
        "Tickets asks:",
        "Who?",
        "Sign in",
        "https://auth.example.com/login?x=<1>&y=|",
    ]


@pytest.mark.parametrize(
    ("requests", "needed"),
    [
        ({"n": NAME_FORM}, False),
        ({"u": LOGIN}, False),
        ({"d": _form("", {"d": {"type": "string", "format": "date"}})}, False),
        ({"n": NAME_FORM, "w": WHEN_FORM}, True),
    ],
)
def test_the_time_zone_is_needed_only_for_a_date_time(requests, needed):
    assert needs_time_zone(_questions(requests)) is needed


def _typed(text: str | None) -> dict:
    return {"type": "plain_text_input", "value": text}


@pytest.mark.parametrize("action", ["decline", "cancel"])
def test_declining_or_cancelling_answers_every_question_without_reading_the_form(
    action,
):
    questions = _questions({"n": NAME_FORM, "u": LOGIN})
    assert read_answers(questions, action, state={}, time_zone=None) == {
        "n": {"action": action},
        "u": {"action": action},
    }


def test_sending_reads_each_form_and_accepts_each_url():
    questions = _questions({"n": NAME_FORM, "u": LOGIN, "w": WHEN_FORM})
    state = {
        "values": {
            "q0.0": {"v": _typed("Ann")},
            "q2.0": {"v": {"type": "datetimepicker", "selected_date_time": 1797195600}},
        }
    }
    assert read_answers(questions, "accept", state=state, time_zone="Asia/Tokyo") == {
        "n": {"action": "accept", "content": {"name": "Ann"}},
        "u": {"action": "accept"},
        "w": {"action": "accept", "content": {"at": "2026-12-14T06:00:00+09:00"}},
    }


def test_an_empty_optional_form_is_sent_empty():
    questions = _questions({"w": WHEN_FORM})
    assert read_answers(questions, "accept", state={}, time_zone=None) == {
        "w": {"action": "accept", "content": {}}
    }


def test_any_form_not_filled_in_as_asked_keeps_everything_from_being_sent():
    other = _form("Age?", {"age": {"type": "integer", "title": "Age"}})
    questions = _questions({"n": NAME_FORM, "a": other, "u": LOGIN})
    state = {"values": {"q1.0": {"v": _typed("x")}}}
    problems = read_answers(questions, "accept", state=state, time_zone=None)
    assert problems == Problems(
        {"n": ["Name: required."], "a": ["Age: A whole number."]}
    )

    blocks = build_question_blocks("S", questions)
    assert isinstance(blocks, list)
    shown = show_problems(blocks, questions, problems)
    assert [b["block_id"] for b in shown] == [
        "elicitation.head",
        "message.0",
        "q0.0",
        "q0.problems",
        "message.1",
        "q1.0",
        "q1.problems",
        "message.2",
        "url.2",
        "elicitation.actions",
    ]


@pytest.mark.parametrize(
    ("action", "receipt", "by"),
    [
        ("accept", "*Name*: Ann", "Sent by <@U1>"),
        ("decline", "_Declined._", "Declined by <@U1>"),
        ("cancel", "_Cancelled._", "Cancelled by <@U1>"),
    ],
)
def test_an_answered_message_records_the_answer_and_who_gave_it(action, receipt, by):
    questions = _questions({"n": NAME_FORM, "u": LOGIN})
    blocks = build_question_blocks("S", questions)
    assert isinstance(blocks, list)
    state = {"values": {"q0.0": {"v": _typed("Ann")}}}
    responses = read_answers(questions, action, state=state, time_zone=None)
    assert not isinstance(responses, Problems)
    before = deepcopy(blocks)
    answered = answered_blocks(
        blocks, questions, responses, action=action, user_id="U1"
    )
    assert blocks == before
    assert [b["block_id"] for b in answered] == [
        "elicitation.head",
        "message.0",
        "q0.receipt",
        "message.1",
        "url.1",
        "elicitation.actions",
    ]
    assert answered[2]["elements"][0]["text"] == receipt
    # No buttons are left to press.
    assert answered[-1] == {
        "type": "context",
        "block_id": "elicitation.actions",
        "elements": [{"type": "mrkdwn", "text": by}],
    }


@pytest.mark.parametrize(
    ("action", "by"),
    [("accept", "Approved by <@U1>"), ("decline", "Rejected by <@U1>")],
)
def test_a_url_is_approved_or_rejected(action, by):
    questions = _questions({"u": LOGIN})
    blocks = build_question_blocks("S", questions)
    assert isinstance(blocks, list)
    responses = read_answers(questions, action, state={}, time_zone=None)
    assert not isinstance(responses, Problems)
    answered = answered_blocks(
        blocks, questions, responses, action=action, user_id="U1"
    )
    assert answered[-1]["elements"][0]["text"] == by


def test_an_empty_form_sent_says_so():
    questions = _questions({"w": WHEN_FORM})
    blocks = build_question_blocks("S", questions)
    assert isinstance(blocks, list)
    responses = read_answers(questions, "accept", state={}, time_zone=None)
    assert not isinstance(responses, Problems)
    answered = answered_blocks(
        blocks, questions, responses, action="accept", user_id="U1"
    )
    assert answered[2]["elements"][0]["text"] == "_Nothing filled in._"


def test_the_model_is_told_why_nobody_was_asked():
    assert unanswerable_text("it asks for 'roots/list'") == (
        "The tool asked for the user's input, which Collmbo did not ask for: "
        "it asks for 'roots/list'. The tool did not run."
    )


def test_replies_until_keeps_the_conversation_the_reply_was_answering():
    replies = [{"ts": ts} for ts in ("1.000100", "1.000200", "1.000300", "10.000000")]
    assert replies_until(replies, "1.0002") == [{"ts": "1.000100"}, {"ts": "1.000200"}]
    # Compared as numbers, not strings.
    assert replies_until(replies, "9.5") == replies[:3]


@pytest.mark.parametrize(
    "payload", [{"run": {"turn": []}}, {"run_key": "paused-runs/a.json"}]
)
def test_a_paused_reply_reads_back_from_its_metadata(payload):
    message = {"metadata": paused_metadata(payload)}
    assert message["metadata"]["event_type"] == ELICITATION_EVENT_TYPE
    assert read_paused_metadata(message) == payload


@pytest.mark.parametrize(
    "message",
    [
        None,
        {},
        {"metadata": None},
        {"metadata": {"event_type": "collmbo_history", "event_payload": {"run": {}}}},
        {"metadata": {"event_type": ELICITATION_EVENT_TYPE, "event_payload": None}},
        {"metadata": {"event_type": ELICITATION_EVENT_TYPE, "event_payload": {}}},
        {
            "metadata": {
                "event_type": ELICITATION_EVENT_TYPE,
                "event_payload": {"run_key": 3},
            }
        },
    ],
)
def test_a_message_that_keeps_no_paused_reply_reads_as_none(message):
    assert read_paused_metadata(message) is None
