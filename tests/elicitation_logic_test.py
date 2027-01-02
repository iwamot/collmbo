from __future__ import annotations

from datetime import UTC, tzinfo
from decimal import Decimal
from string import ascii_letters
from zoneinfo import ZoneInfo

import aiohttp
import pytest
from cobito import Form, FormField
from litellm.types.utils import ChatCompletionMessageToolCall, Function
from mcp.types import ElicitResult, InputRequiredResult, InputResponses
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from app.elicitation_logic import (
    Action,
    CallToRun,
    PausedCall,
    Press,
    Problems,
    Question,
    Resumed,
    _button,
    _buttons,
    _clip,
    _domain,
    _escape,
    _only_urls,
    _section,
    _text_at,
    _time_of,
    _url_block,
    _written,
    answered_blocks,
    awaits_answer,
    build_question_blocks,
    calls_to_run,
    elicit_result,
    needs_time_zone,
    pause_before_showing_again,
    paused_metadata,
    question_text,
    read_answers,
    read_input_request,
    read_paused_metadata,
    read_press,
    read_questions,
    replies_between,
    resumed_inputs,
    resumed_tool_calls,
    show_problems,
    turn_so_far,
    unanswerable_text,
    with_calls_left,
)

TOKYO = ZoneInfo("Asia/Tokyo")

# --- the questions a server may ask -------------------------------------------


def _asks_form(message: object, properties: dict, required: list[str]) -> dict:
    return {
        "method": "elicitation/create",
        "params": {
            "mode": "form",
            "message": message,
            "requestedSchema": {
                "type": "object",
                "properties": properties,
                "required": required,
            },
        },
    }


def _asks_url(message: object, url: object) -> dict:
    return {
        "method": "elicitation/create",
        "params": {"mode": "url", "message": message, "url": url},
    }


NAME_REQUEST = _asks_form(
    "Who?", {"name": {"type": "string", "title": "Name"}}, ["name"]
)
NAME = Question(
    "n",
    "Who?",
    form=Form((FormField(name="name", title="Name", kind="text", required=True),)),
)
AGE_REQUEST = _asks_form("*Age* <?>", {"age": {"type": "integer", "title": "Age"}}, [])
AGE = Question(
    "a",
    "*Age* <?>",
    form=Form((FormField(name="age", title="Age", kind="integer", required=False),)),
)
WHEN = Question(
    "w",
    "",
    form=Form(
        (
            FormField(name="at", title="at", kind="date_time", required=False),
            FormField(name="note", title="note", kind="text", required=False),
        )
    ),
)
DAY = Question(
    "d",
    "Which day?",
    form=Form((FormField(name="day", title="day", kind="date", required=False),)),
)
LOGIN_URL = "https://auth.example.com/login?x=<1>&y=|"
LOGIN_REQUEST = _asks_url("Sign in", LOGIN_URL)
LOGIN = Question("u", "Sign in", url=LOGIN_URL)
# What a URL shows of the domain before "@" is not the domain it opens.
TRICK = Question("t", "", url="http://bank.example@evil.example:8080/")

NOTHING = "it asks for nothing Collmbo can show"
NOT_WEB = "it asks to open a URL that is not a web address"
TOO_LONG = "it asks to open a URL too long for Slack to show"
TOO_MANY = "it has more fields than one Slack message can hold (50)"


@pytest.mark.parametrize(
    ("input_requests", "expected"),
    [
        # The server's order is kept.
        (
            {"u": LOGIN_REQUEST, "n": NAME_REQUEST, "a": AGE_REQUEST},
            [LOGIN, NAME, AGE],
        ),
        (
            {"w": _asks_form("", {"at": {"type": "string", "format": "date"}}, [])},
            [
                Question(
                    "w",
                    "",
                    form=Form(
                        (FormField(name="at", title="at", kind="date", required=False),)
                    ),
                )
            ],
        ),
        # A message that is none is not shown.
        (
            {"u": _asks_url(None, "https://a.example/")},
            [Question("u", "", url="https://a.example/")],
        ),
        (
            {"u": _asks_url(5, "https://a.example/")},
            [Question("u", "", url="https://a.example/")],
        ),
        (None, NOTHING),
        ({}, NOTHING),
        ([], NOTHING),
        ("x", NOTHING),
        # Input other than elicitation.
        (
            {"k": {"method": "sampling/createMessage", "params": {}}},
            "it asks for 'sampling/createMessage', which Collmbo does not support",
        ),
        (
            {"k": {"method": "roots/list"}},
            "it asks for 'roots/list', which Collmbo does not support",
        ),
        ({"k": "x"}, "it asks for None, which Collmbo does not support"),
        pytest.param(
            {"k": {"method": 10**5000}},
            "it asks for (too long to write), which Collmbo does not support",
            id="method of 5001 digits",
        ),
        ({"k": _asks_url("", "javascript:alert(1)")}, NOT_WEB),
        ({"k": _asks_url("", "https://")}, NOT_WEB),
        ({"k": _asks_url("", "ftp://x")}, NOT_WEB),
        ({"k": _asks_url("", "/login")}, NOT_WEB),
        ({"k": _asks_url("", "")}, NOT_WEB),
        ({"k": _asks_url("", None)}, NOT_WEB),
        ({"k": _asks_url("", 5)}, NOT_WEB),
        (
            {"k": _asks_form("", {"x": {"type": "object"}}, [])},
            "field 'x': its type 'object' cannot be asked",
        ),
        # One question that cannot be asked keeps the others from being asked.
        ({"n": NAME_REQUEST, "k": _asks_url("", "")}, NOT_WEB),
        ({"k": _asks_url("", ""), "n": NAME_REQUEST}, NOT_WEB),
    ],
)
def test_read_questions(input_requests: object, expected: list[Question] | str):
    assert read_questions(input_requests) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, "None"),
        ("roots/list", "'roots/list'"),
        ([1], "[1]"),
        pytest.param(10**5000, "(too long to write)", id="5001 digits"),
        pytest.param([10**5000], "(too long to write)", id="list of 5001 digits"),
    ],
)
def test_written(value: object, expected: str):
    assert _written(value) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://a.example", "a.example"),
        ("http://a.example/", "a.example"),
        ("HTTPS://A.example/x", "a.example"),
        ("https://日本.example/", "日本.example"),
        ("https://a.example:8080/x", "a.example"),
        # What comes before "@", or after the path starts, is not the domain.
        ("https://bank.example@evil.example/", "evil.example"),
        ("https://user:pass@evil.example:8080", "evil.example"),
        ("https://evil.example/a?b=c@bank.example", "evil.example"),
        ("https://evil.example#x@bank.example", "evil.example"),
        ("", None),
        ("/login", None),
        ("a.example", None),
        ("ftp://a.example", None),
        ("javascript:alert(1)", None),
        ("https://", None),
        ("https://[", None),
        ("https://[x]/", None),
    ],
)
def test_domain(url: str, expected: str | None):
    assert _domain(url) == expected


# --- asking them --------------------------------------------------------------


def _mrkdwn(block_id: str, text: str) -> dict:
    return {
        "type": "section",
        "block_id": block_id,
        "text": {"type": "mrkdwn", "text": text},
    }


def _message(index: int, text: str) -> dict:
    return {
        "type": "section",
        "block_id": f"message.{index}",
        "text": {"type": "plain_text", "text": text},
    }


def _field(block_id: str, label: str, type_: str, **more: dict) -> dict:
    return {
        "type": "input",
        "block_id": block_id,
        "label": {"type": "plain_text", "text": label},
        "element": {"action_id": "collmbo_elicitation_field", "type": type_},
        **more,
    }


def _press_button(name: str, label: str, **style: str) -> dict:
    return {
        "type": "button",
        "action_id": f"collmbo_elicitation_{name}",
        "text": {"type": "plain_text", "text": label},
        "value": name,
        **style,
    }


HEAD = _mrkdwn("elicitation.head", "*Tickets* asks:")
SEND = {
    "type": "actions",
    "block_id": "elicitation.actions",
    "elements": [
        _press_button("accept", "Send", style="primary"),
        _press_button("decline", "Decline", style="danger"),
        _press_button("cancel", "Cancel"),
    ],
}
# Links alone are approved, not sent.
APPROVE = {
    "type": "actions",
    "block_id": "elicitation.actions",
    "elements": [
        _press_button("accept", "Approve", style="primary"),
        _press_button("decline", "Reject", style="danger"),
        _press_button("cancel", "Cancel"),
    ],
}
NAME_FIELD = _field("q0.0", "Name (required)", "plain_text_input")
AGE_FIELD = _field(
    "q1.0",
    "Age",
    "plain_text_input",
    hint={"type": "plain_text", "text": "A whole number."},
)
LOGIN_LINK = (
    "<https://auth.example.com/login?x=&lt;1&gt;&amp;y=%7C"
    "|https://auth.example.com/login?x=&lt;1&gt;&amp;y=|>"
    "\nOpens *auth.example.com*"
)
TRICK_LINK = (
    "<http://bank.example@evil.example:8080/"
    "|http://bank.example@evil.example:8080/>\nOpens *evil.example*"
)


@pytest.mark.parametrize(
    ("server_name", "questions", "expected"),
    [
        ("Tickets", [NAME], [HEAD, _message(0, "Who?"), NAME_FIELD, SEND]),
        # The server's name holds no markup, and a message is shown as it is.
        (
            "日&本 <x>",
            [NAME, AGE],
            [
                _mrkdwn("elicitation.head", "*日&amp;本 &lt;x&gt;* asks:"),
                _message(0, "Who?"),
                NAME_FIELD,
                _message(1, "*Age* <?>"),
                AGE_FIELD,
                SEND,
            ],
        ),
        (
            "Tickets",
            [LOGIN, WHEN],
            [
                HEAD,
                _message(0, "Sign in"),
                _mrkdwn("url.0", LOGIN_LINK),
                _field("q1.0", "at", "datetimepicker"),
                _field("q1.1", "note", "plain_text_input"),
                SEND,
            ],
        ),
        (
            "Tickets",
            [LOGIN, TRICK],
            [
                HEAD,
                _message(0, "Sign in"),
                _mrkdwn("url.0", LOGIN_LINK),
                _mrkdwn("url.1", TRICK_LINK),
                APPROVE,
            ],
        ),
        # A message longer than one section takes is cut short.
        (
            "Tickets",
            [Question("t", "日" * 3000, url=TRICK.url)],
            [HEAD, _message(0, "日" * 3000), _mrkdwn("url.0", TRICK_LINK), APPROVE],
        ),
        (
            "Tickets",
            [Question("t", "日" * 3001, url=TRICK.url)],
            [
                HEAD,
                _message(0, "日" * 2999 + "…"),
                _mrkdwn("url.0", TRICK_LINK),
                APPROVE,
            ],
        ),
        # A URL that cannot be shown whole is not asked.
        ("Tickets", [NAME, Question("u", "", url="https://x/" + "a" * 9000)], TOO_LONG),
    ],
    ids=[
        "one form",
        "two forms",
        "link and form",
        "links",
        "longest message",
        "long message",
        "long URL",
    ],
)
def test_build_question_blocks(
    server_name: str, questions: list[Question], expected: list[dict] | str
):
    assert build_question_blocks(server_name, questions) == expected


FIELD = FormField(name="f", title="f", kind="text", required=False)


# Slack takes 50 blocks: who asks, the buttons, and what is between.
@pytest.mark.parametrize(
    ("questions", "expected"),
    [
        ([Question("a", "", form=Form((FIELD,) * 47))], 49),
        ([Question("a", "", form=Form((FIELD,) * 48))], 50),
        ([Question("a", "m", form=Form((FIELD,) * 47))], 50),
        ([Question("a", "", form=Form((FIELD,) * 47)), TRICK], 50),
    ],
)
def test_build_question_blocks_up_to_what_slack_takes(
    questions: list[Question], expected: int
):
    assert len(build_question_blocks("Tickets", questions)) == expected


@pytest.mark.parametrize(
    "questions",
    [
        [Question("a", "", form=Form((FIELD,) * 49))],
        [Question("a", "m", form=Form((FIELD,) * 48))],
        [Question("a", "", form=Form((FIELD,) * 48)), TRICK],
    ],
)
def test_build_question_blocks_of_more_than_slack_takes(questions: list[Question]):
    assert build_question_blocks("Tickets", questions) == TOO_MANY


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (LOGIN_URL, _mrkdwn("url.3", LOGIN_LINK)),
        ("http://bank.example@evil.example:8080/", _mrkdwn("url.3", TRICK_LINK)),
        (
            "https://日本.example/?q=日本",
            _mrkdwn(
                "url.3",
                "<https://日本.example/?q=日本|https://日本.example/?q=日本>\n"
                "Opens *日本.example*",
            ),
        ),
        # The URL is there twice, with 21 characters around it: 2999 in all.
        (
            "https://a.example/?" + "x" * 1470,
            _mrkdwn(
                "url.3",
                "<https://a.example/?" + "x" * 1470 + "|"
                "https://a.example/?" + "x" * 1470 + ">\nOpens *a.example*",
            ),
        ),
        ("https://a.example/?" + "x" * 1471, None),
        # "&" is written with five characters.
        (
            "https://a.example/?" + "&" * 294,
            _mrkdwn(
                "url.3",
                "<https://a.example/?" + "&amp;" * 294 + "|"
                "https://a.example/?" + "&amp;" * 294 + ">\nOpens *a.example*",
            ),
        ),
        ("https://a.example/?" + "&" * 295, None),
    ],
    ids=["login", "trick", "日本", "longest", "too long", "longest &", "too long &"],
)
def test_url_block(url: str, expected: dict | None):
    assert _url_block(url, block_id="url.3") == expected


@pytest.mark.parametrize(
    ("questions", "expected"),
    [
        ([NAME], SEND),
        ([LOGIN, NAME], SEND),
        ([LOGIN], APPROVE),
        ([LOGIN, TRICK], APPROVE),
    ],
)
def test_buttons(questions: list[Question], expected: dict):
    assert _buttons(questions) == expected


@pytest.mark.parametrize(
    ("action", "label", "style", "expected"),
    [
        ("accept", "送る", "primary", _press_button("accept", "送る", style="primary")),
        ("decline", "No", "danger", _press_button("decline", "No", style="danger")),
        ("cancel", "Cancel", None, _press_button("cancel", "Cancel")),
    ],
)
def test_button(action: Action, label: str, style: str | None, expected: dict):
    assert _button(action, label, style=style) == expected


@pytest.mark.parametrize(
    ("questions", "expected"),
    [
        ([], True),
        ([LOGIN], True),
        ([LOGIN, TRICK], True),
        ([NAME], False),
        ([LOGIN, NAME], False),
        ([NAME, LOGIN], False),
    ],
)
def test_only_urls(questions: list[Question], expected: bool):
    assert _only_urls(questions) is expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("*x*", _mrkdwn("url.0", "*x*")),
        ("日" * 3000, _mrkdwn("url.0", "日" * 3000)),
        ("日" * 3001, _mrkdwn("url.0", "日" * 2999 + "…")),
    ],
    ids=["short", "longest", "too long"],
)
def test_section(text: str, expected: dict):
    assert _section(text, block_id="url.0") == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("日本", "日本"),
        ("<@U1> & <b>", "&lt;@U1&gt; &amp; &lt;b&gt;"),
        # What reads as escaped already is what was given.
        ("&lt;", "&amp;lt;"),
        ("", ""),
    ],
)
def test_escape(text: str, expected: str):
    assert _escape(text) == expected


@pytest.mark.parametrize(
    ("text", "limit", "expected"),
    [
        ("", 1, ""),
        ("a", 1, "a"),
        ("ab", 1, "…"),
        ("日本語", 3, "日本語"),
        ("日本語です", 3, "日本…"),
        ("日本語です", 4, "日本語…"),
    ],
)
def test_clip(text: str, limit: int, expected: str):
    assert _clip(text, limit) == expected


@pytest.mark.parametrize(
    ("server_name", "questions", "expected"),
    [
        ("Tickets", [NAME], "Tickets asks:\nWho?"),
        # A question without a message has no line.
        ("Tick<ets>", [WHEN], "Tick<ets> asks:"),
        (
            "日本",
            [AGE, LOGIN, TRICK],
            (
                "日本 asks:\n*Age* <?>\nSign in\n"
                "https://auth.example.com/login?x=<1>&y=|\n"
                "http://bank.example@evil.example:8080/"
            ),
        ),
    ],
)
def test_question_text(server_name: str, questions: list[Question], expected: str):
    assert question_text(server_name, questions) == expected


# --- pausing the call ---------------------------------------------------------


def _call(id_: str, name: str, arguments: str = "{}") -> ChatCompletionMessageToolCall:
    return ChatCompletionMessageToolCall(
        id=id_, function=Function(name=name, arguments=arguments)
    )


def _kept(id_: str, name: str, arguments: str = "{}") -> dict:
    """A call as JSON."""
    return {
        "id": id_,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


DELETE = _call("c1", "n_0_delete", '{"file": "a"}')
# One for each of 52 letters.
MANY_FIELDS = {letter: {"type": "string"} for letter in ascii_letters}


def _required(requests: dict | None, **state: str) -> InputRequiredResult:
    return InputRequiredResult.model_validate(
        {
            "resultType": "input_required",
            "inputRequests": requests,
            "_meta": {"icons": ["large"]},
            **state,
        }
    )


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        # The server's `_meta` is not kept.
        (
            _required({"n": NAME_REQUEST, "u": LOGIN_REQUEST}, requestState="s1"),
            PausedCall(
                tool_calls=(_kept("c1", "n_0_delete", '{"file": "a"}'),),
                server_name="Tickets",
                result={
                    "inputRequests": {"n": NAME_REQUEST, "u": LOGIN_REQUEST},
                    "requestState": "s1",
                },
                questions=(NAME, LOGIN),
                blocks=[
                    HEAD,
                    _message(0, "Who?"),
                    NAME_FIELD,
                    _message(1, "Sign in"),
                    _mrkdwn("url.1", LOGIN_LINK),
                    SEND,
                ],
            ),
        ),
        (
            _required({"u": LOGIN_REQUEST}),
            PausedCall(
                tool_calls=(_kept("c1", "n_0_delete", '{"file": "a"}'),),
                server_name="Tickets",
                result={"inputRequests": {"u": LOGIN_REQUEST}},
                questions=(LOGIN,),
                blocks=[
                    HEAD,
                    _message(0, "Sign in"),
                    _mrkdwn("url.0", LOGIN_LINK),
                    APPROVE,
                ],
            ),
        ),
        # What cannot be asked.
        (_required(None, requestState="s1"), NOTHING),
        (_required({"k": _asks_url("", "javascript:alert(1)")}), NOT_WEB),
        (_required({"k": _asks_form("", MANY_FIELDS, [])}), TOO_MANY),
    ],
)
def test_read_input_request(result: InputRequiredResult, expected: PausedCall | str):
    paused = read_input_request(result, tool_call=DELETE, server_name="Tickets")

    assert paused == expected


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        (
            NOT_WEB,
            (
                "The tool asked for the user's input, which Collmbo did not ask for: "
                "it asks to open a URL that is not a web address. The tool did not run."
            ),
        ),
        (
            "日本",
            (
                "The tool asked for the user's input, which Collmbo did not ask for: "
                "日本. The tool did not run."
            ),
        ),
    ],
)
def test_unanswerable_text(reason: str, expected: str):
    assert unanswerable_text(reason) == expected


# --- the press ----------------------------------------------------------------

USER = {"id": "U1", "username": "ann"}
CONTAINER = {"type": "message", "channel_id": "C1", "message_ts": "2.0"}
MESSAGE = {"ts": "2.0", "thread_ts": "1.0"}
ACCEPT = [{"type": "button", "action_id": "collmbo_elicitation_accept"}]
BODY = {"user": USER, "container": CONTAINER, "message": MESSAGE, "actions": ACCEPT}


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (BODY, Press("C1", "2.0", "1.0", "U1", "accept", None)),
        (
            {**BODY, "actions": [{"action_id": "collmbo_elicitation_decline"}]},
            Press("C1", "2.0", "1.0", "U1", "decline", None),
        ),
        (
            {**BODY, "actions": [{"action_id": "collmbo_elicitation_cancel"}]},
            Press("C1", "2.0", "1.0", "U1", "cancel", None),
        ),
        (
            {**BODY, "state": {"values": {"q0.0": {}}}},
            Press("C1", "2.0", "1.0", "U1", "accept", {"values": {"q0.0": {}}}),
        ),
        ({**BODY, "state": {}}, Press("C1", "2.0", "1.0", "U1", "accept", {})),
        ({**BODY, "state": "x"}, Press("C1", "2.0", "1.0", "U1", "accept", None)),
        ({**BODY, "state": [1]}, Press("C1", "2.0", "1.0", "U1", "accept", None)),
    ],
)
def test_read_press(body: object, expected: Press):
    assert read_press(body) == expected


@pytest.mark.parametrize(
    "body",
    [
        None,
        "x",
        1,
        [],
        {},
        # Nobody pressed it.
        {**BODY, "user": None},
        {**BODY, "user": "U1"},
        {**BODY, "user": {}},
        {**BODY, "user": {"id": None}},
        {**BODY, "user": {"id": ""}},
        {**BODY, "user": {"id": 1}},
        # It does not say where.
        {**BODY, "container": None},
        {**BODY, "container": ["C1"]},
        {**BODY, "container": {"message_ts": "2.0"}},
        {**BODY, "container": {"channel_id": "", "message_ts": "2.0"}},
        {**BODY, "container": {"channel_id": 1, "message_ts": "2.0"}},
        {**BODY, "container": {"channel_id": "C1"}},
        {**BODY, "container": {"channel_id": "C1", "message_ts": ""}},
        {**BODY, "container": {"channel_id": "C1", "message_ts": 2.0}},
        {**BODY, "message": None},
        {**BODY, "message": {"ts": "2.0"}},
        {**BODY, "message": {"thread_ts": ""}},
        {**BODY, "message": {"thread_ts": []}},
        # It does not say what.
        {**BODY, "actions": None},
        {**BODY, "actions": "x"},
        {**BODY, "actions": {}},
        {**BODY, "actions": []},
        {**BODY, "actions": [None]},
        {**BODY, "actions": ["x"]},
        {**BODY, "actions": [{}]},
        {**BODY, "actions": [{"action_id": 1}]},
        {**BODY, "actions": [{"action_id": "collmbo_elicitation_field"}]},
    ],
)
def test_read_press_of_no_press(body: object):
    read = read_press(body)

    assert isinstance(read, ValueError)
    assert str(read) == "What Slack sent is no press of a question's button"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"user": {"id": "日本", "name": "x"}}, "日本"),
        ({"user": {"id": ""}}, ""),
        ({"user": {"id": None}}, ""),
        ({"user": {"id": 1}}, ""),
        ({"user": {"ID": "U1"}}, ""),
        ({"user": {}}, ""),
        ({"user": None}, ""),
        ({"user": "id"}, ""),
        ({"user": ["id"]}, ""),
        ({"id": "U1"}, ""),
        ({}, ""),
        (None, ""),
        ("x", ""),
        (1, ""),
        (["user"], ""),
    ],
)
def test_text_at(body: object, expected: str):
    assert _text_at(body, "user", "id") == expected


# --- the answer ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("questions", "action", "expected"),
    [
        ([NAME, WHEN], "accept", True),
        ([WHEN], "decline", False),
        ([WHEN], "cancel", False),
        # A date is the same everywhere.
        ([NAME, DAY, LOGIN], "accept", False),
        ([LOGIN], "accept", False),
    ],
)
def test_needs_time_zone(questions: list[Question], action: Action, expected: bool):
    assert needs_time_zone(questions, action) is expected


def _state(**fields: dict) -> dict:
    return {"values": fields}


def _typed(text: str) -> dict:
    return {"v": {"type": "plain_text_input", "value": text}}


PICKED = {"v": {"type": "datetimepicker", "selected_date_time": 1797195600}}


@pytest.mark.parametrize(
    ("questions", "action", "state", "time_zone", "expected"),
    [
        (
            [NAME, AGE],
            "accept",
            _state(**{"q0.0": _typed("Ann"), "q1.0": _typed("7")}),
            UTC,
            {
                "n": {"action": "accept", "content": {"name": "Ann"}},
                "a": {"action": "accept", "content": {"age": 7}},
            },
        ),
        # A date-time is in the presser's time zone.
        (
            [WHEN],
            "accept",
            _state(**{"q0.0": PICKED}),
            TOKYO,
            {
                "w": {
                    "action": "accept",
                    "content": {"at": "2026-12-14T06:00:00+09:00"},
                }
            },
        ),
        # What need not be filled in.
        (
            [LOGIN, AGE],
            "accept",
            _state(),
            UTC,
            {"u": {"action": "accept"}, "a": {"action": "accept", "content": {}}},
        ),
        ([LOGIN], "accept", None, UTC, {"u": {"action": "accept"}}),
        # One form not filled in as asked keeps everything from being sent.
        (
            [NAME, AGE],
            "accept",
            _state(**{"q0.0": _typed("Ann"), "q1.0": _typed("x")}),
            UTC,
            Problems({"a": ["Age: A whole number."]}),
        ),
        (
            [NAME, LOGIN, AGE],
            "accept",
            _state(**{"q2.0": _typed("x")}),
            UTC,
            Problems({"n": ["Name: required."], "a": ["Age: A whole number."]}),
        ),
        ([NAME], "accept", None, UTC, Problems({"n": ["Name: required."]})),
        # Declining and cancelling answer every question, whatever is filled in.
        (
            [NAME, LOGIN],
            "decline",
            _state(**{"q0.0": _typed("Ann")}),
            UTC,
            {"n": {"action": "decline"}, "u": {"action": "decline"}},
        ),
        (
            [NAME, AGE],
            "cancel",
            _state(**{"q1.0": _typed("x")}),
            UTC,
            {"n": {"action": "cancel"}, "a": {"action": "cancel"}},
        ),
    ],
)
def test_read_answers(
    questions: list[Question],
    action: Action,
    state: object,
    time_zone: tzinfo,
    expected: dict[str, dict] | Problems,
):
    read = read_answers(questions, action, state=state, time_zone=time_zone)

    assert read == expected


def _note(block_id: str, text: str) -> dict:
    return {
        "type": "context",
        "block_id": block_id,
        "elements": [{"type": "mrkdwn", "text": text, "verbatim": True}],
    }


ASKING = [
    HEAD,
    _message(0, "Who?"),
    NAME_FIELD,
    _message(1, "*Age* <?>"),
    AGE_FIELD,
    SEND,
]
WRONG_AGE = Problems({"a": ["Age: A whole number.", "日本 <x>"]})
WRONG_AGE_SHOWN = [
    HEAD,
    _message(0, "Who?"),
    NAME_FIELD,
    _message(1, "*Age* <?>"),
    AGE_FIELD,
    _note("q1.problems", ":warning: Age: A whole number.\n:warning: 日本 &lt;x&gt;"),
    SEND,
]


@pytest.mark.parametrize(
    ("blocks", "problems", "expected"),
    [
        (ASKING, WRONG_AGE, WRONG_AGE_SHOWN),
        (
            ASKING,
            Problems({"n": ["Name: required."], "a": ["Age: A whole number."]}),
            [
                HEAD,
                _message(0, "Who?"),
                NAME_FIELD,
                _note("q0.problems", ":warning: Name: required."),
                _message(1, "*Age* <?>"),
                AGE_FIELD,
                _note("q1.problems", ":warning: Age: A whole number."),
                SEND,
            ],
        ),
        # Sent again just as wrong, the message stays the same.
        (WRONG_AGE_SHOWN, WRONG_AGE, WRONG_AGE_SHOWN),
        (ASKING, Problems({}), ASKING),
    ],
)
def test_show_problems(blocks: list[dict], problems: Problems, expected: list[dict]):
    assert show_problems(blocks, (NAME, AGE), problems) == expected


def _by(text: str) -> dict:
    return {
        "type": "context",
        "block_id": "elicitation.actions",
        "elements": [{"type": "mrkdwn", "text": text}],
    }


LINKS = [HEAD, _message(0, "Sign in"), _mrkdwn("url.0", LOGIN_LINK), APPROVE]


@pytest.mark.parametrize(
    ("blocks", "questions", "responses", "action", "expected"),
    [
        (
            ASKING,
            [NAME, AGE],
            {
                "n": {"action": "accept", "content": {"name": "Ann"}},
                "a": {"action": "accept", "content": {}},
            },
            "accept",
            [
                HEAD,
                _message(0, "Who?"),
                _note("q0.receipt", "*Name*: Ann"),
                _message(1, "*Age* <?>"),
                _note("q1.receipt", "_Nothing filled in._"),
                _by("Sent by <@U1>"),
            ],
        ),
        # A form of two fields becomes one record, and a problem goes.
        (
            [
                HEAD,
                _field("q0.0", "at", "datetimepicker"),
                _field("q0.1", "note", "plain_text_input"),
                _note("q0.problems", ":warning: x"),
                _mrkdwn("url.1", LOGIN_LINK),
                SEND,
            ],
            [WHEN, LOGIN],
            {
                "w": {
                    "action": "accept",
                    "content": {"at": "2026-12-14T06:00:00+09:00"},
                },
                "u": {"action": "accept"},
            },
            "accept",
            [
                HEAD,
                _note("q0.receipt", "*at*: 2026-12-14T06:00:00+09:00"),
                _mrkdwn("url.1", LOGIN_LINK),
                _by("Sent by <@U1>"),
            ],
        ),
        (
            ASKING,
            [NAME, AGE],
            {"n": {"action": "decline"}, "a": {"action": "decline"}},
            "decline",
            [
                HEAD,
                _message(0, "Who?"),
                _note("q0.receipt", "_Declined._"),
                _message(1, "*Age* <?>"),
                _note("q1.receipt", "_Declined._"),
                _by("Declined by <@U1>"),
            ],
        ),
        (
            ASKING,
            [NAME, AGE],
            {"n": {"action": "cancel"}, "a": {"action": "cancel"}},
            "cancel",
            [
                HEAD,
                _message(0, "Who?"),
                _note("q0.receipt", "_Cancelled._"),
                _message(1, "*Age* <?>"),
                _note("q1.receipt", "_Cancelled._"),
                _by("Cancelled by <@U1>"),
            ],
        ),
        # Links alone are approved or rejected, and stay.
        (
            LINKS,
            [LOGIN],
            {"u": {"action": "accept"}},
            "accept",
            [
                HEAD,
                _message(0, "Sign in"),
                _mrkdwn("url.0", LOGIN_LINK),
                _by("Approved by <@U1>"),
            ],
        ),
        (
            LINKS,
            [LOGIN],
            {"u": {"action": "decline"}},
            "decline",
            [
                HEAD,
                _message(0, "Sign in"),
                _mrkdwn("url.0", LOGIN_LINK),
                _by("Rejected by <@U1>"),
            ],
        ),
        (
            LINKS,
            [LOGIN],
            {"u": {"action": "cancel"}},
            "cancel",
            [
                HEAD,
                _message(0, "Sign in"),
                _mrkdwn("url.0", LOGIN_LINK),
                _by("Cancelled by <@U1>"),
            ],
        ),
    ],
)
def test_answered_blocks(
    blocks: list[dict],
    questions: list[Question],
    responses: dict[str, dict],
    action: Action,
    expected: list[dict],
):
    answered = answered_blocks(
        blocks, questions, responses, action=action, user_id="U1"
    )

    assert answered == expected


@pytest.mark.parametrize(
    ("blocks", "expected"),
    [
        (ASKING, True),
        (LINKS, True),
        # What is wrong is shown for the person to press again.
        (WRONG_AGE_SHOWN, True),
        ([HEAD, _by("Sent by <@U1>")], False),
        ([], False),
        # Buttons of something else.
        ([{"type": "actions", "elements": []}, {"type": "divider"}], False),
        ([{"type": "actions", "block_id": "other", "elements": []}], False),
    ],
)
def test_awaits_answer(blocks: list[dict], expected: bool):
    assert awaits_answer(blocks) is expected


def _slack_error(status_code: int, **data: object) -> SlackApiError:
    return SlackApiError(
        "The request to the Slack API failed.",
        AsyncSlackResponse(
            client=None,
            http_verb="POST",
            api_url="https://slack.com/api/",
            req_args={},
            data=data,
            headers={},
            status_code=status_code,
        ),
    )


@pytest.mark.parametrize(
    ("error", "tries", "expected"),
    [
        # Each time a little longer, for three tries in all.
        (TimeoutError(), 1, 1.0),
        (TimeoutError(), 2, 2.0),
        (TimeoutError(), 3, None),
        (TimeoutError(), 4, None),
        (TimeoutError(), 0, 1.0),
        (TimeoutError(), -9, 1.0),
        # Slack may have done what was asked.
        (aiohttp.ServerDisconnectedError(), 1, 1.0),
        (aiohttp.ClientConnectionError("connection reset"), 1, 1.0),
        (_slack_error(200, ok=False, error="internal_error"), 1, 1.0),
        (_slack_error(200, ok=False, error="fatal_error"), 2, 2.0),
        # A gateway's page came in place of the answer: the SDK keeps nothing of
        # an HTML one, and takes a plain-text one for a JSON object.
        (_slack_error(504), 1, 1.0),
        (AttributeError("'str' object has no attribute 'get'"), 1, 1.0),
        # Slack refused.
        (_slack_error(200, ok=False, error="message_not_found"), 1, None),
        (_slack_error(200, ok=False, error="cant_update_message"), 2, None),
        # The SDK has waited out a rate limit already.
        (_slack_error(429, ok=False, error="ratelimited"), 1, None),
    ],
)
def test_pause_before_showing_again(
    error: Exception, tries: int, expected: float | None
):
    assert pause_before_showing_again(error, tries=tries) == expected


# --- the paused reply ---------------------------------------------------------

FIRST = _call("c1", "n_0_delete", '{"file": "日"}')
SECOND = _call("c2", "weather")
THIRD = _call("c3", "gone", "{")


@pytest.mark.parametrize(
    ("call", "calls", "expected"),
    [
        (
            PausedCall((_kept("c0", "x"),), "Tickets", {"a": 1}, (NAME,), [HEAD]),
            [FIRST, THIRD],
            PausedCall(
                (_kept("c1", "n_0_delete", '{"file": "日"}'), _kept("c3", "gone", "{")),
                "Tickets",
                {"a": 1},
                (NAME,),
                [HEAD],
            ),
        ),
        (
            PausedCall((_kept("c0", "x"),), "Tickets", {}, (), []),
            [],
            PausedCall((), "Tickets", {}, (), []),
        ),
    ],
)
def test_with_calls_left(
    call: PausedCall,
    calls: list[ChatCompletionMessageToolCall],
    expected: PausedCall,
):
    assert with_calls_left(call, calls) == expected


HM = {"role": "assistant", "content": "Hm"}
NOON = {"role": "tool", "content": "Noon."}
RESUMED = Resumed(
    tool_calls=(FIRST, SECOND, THIRD),
    turn=[HM, NOON],
    input_responses={
        "n": {"action": "accept", "content": {"name": "Ann", "age": 7, "ok": True}},
        "u": {"action": "accept"},
        "a": {"action": "decline"},
        "w": {"action": "cancel"},
    },
    request_state="s1",
)


@pytest.mark.parametrize(
    ("resumed", "expected"), [(None, []), (RESUMED, [FIRST, SECOND, THIRD])]
)
def test_resumed_tool_calls(
    resumed: Resumed | None, expected: list[ChatCompletionMessageToolCall]
):
    assert resumed_tool_calls(resumed) == expected


@pytest.mark.parametrize(
    ("tool_calls", "resumed", "expected"),
    [
        ([], None, []),
        # Only the call that paused has the answer.
        (
            [FIRST, SECOND, THIRD],
            RESUMED,
            [
                CallToRun(FIRST, RESUMED, (FIRST, SECOND, THIRD)),
                CallToRun(SECOND, None, (SECOND, THIRD)),
                CallToRun(THIRD, None, (THIRD,)),
            ],
        ),
        (
            [FIRST, SECOND],
            None,
            [
                CallToRun(FIRST, None, (FIRST, SECOND)),
                CallToRun(SECOND, None, (SECOND,)),
            ],
        ),
    ],
)
def test_calls_to_run(
    tool_calls: list[ChatCompletionMessageToolCall],
    resumed: Resumed | None,
    expected: list[CallToRun],
):
    assert calls_to_run(tool_calls, resumed) == expected


@pytest.mark.parametrize(("resumed", "expected"), [(None, []), (RESUMED, [HM, NOON])])
def test_turn_so_far(resumed: Resumed | None, expected: list[dict]):
    messages = turn_so_far(resumed)

    assert messages == expected
    # The reply adds its own, which are not the kept one's.
    messages.append(HM)
    assert turn_so_far(resumed) == expected


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (
            {"action": "accept", "content": {"n": 1, "日": ["a"]}},
            ElicitResult(action="accept", content={"n": 1, "日": ["a"]}),
        ),
        (
            {"action": "accept", "content": {}},
            ElicitResult(action="accept", content={}),
        ),
        ({"action": "accept", "content": None}, ElicitResult(action="accept")),
        ({"action": "accept"}, ElicitResult(action="accept")),
        ({"action": "decline"}, ElicitResult(action="decline")),
        ({"action": "cancel"}, ElicitResult(action="cancel")),
        # What does not read as an answer gives nothing.
        ({}, ElicitResult(action="cancel")),
        ({"action": "send"}, ElicitResult(action="cancel")),
        ({"action": None}, ElicitResult(action="cancel")),
        ({"action": "accept", "content": "x"}, ElicitResult(action="cancel")),
        ({"action": "accept", "content": {"a": {}}}, ElicitResult(action="cancel")),
    ],
)
def test_elicit_result(response: dict, expected: ElicitResult):
    assert elicit_result(response) == expected


@pytest.mark.parametrize(
    ("resumed", "expected"),
    [
        (None, (None, None)),
        (
            RESUMED,
            (
                {
                    "n": ElicitResult(
                        action="accept", content={"name": "Ann", "age": 7, "ok": True}
                    ),
                    "u": ElicitResult(action="accept"),
                    "a": ElicitResult(action="decline"),
                    "w": ElicitResult(action="cancel"),
                },
                "s1",
            ),
        ),
        (
            Resumed(tool_calls=(), turn=[], input_responses={}, request_state=None),
            ({}, None),
        ),
        (
            Resumed(tool_calls=(), turn=[], input_responses={}, request_state=""),
            ({}, ""),
        ),
    ],
)
def test_resumed_inputs(
    resumed: Resumed | None, expected: tuple[InputResponses | None, str | None]
):
    assert resumed_inputs(resumed) == expected


# As text, 10 comes before 9.
ONE = {"ts": "1.000100"}
TWO = {"ts": "1.000200"}
NINE = {"ts": "9.999999"}
TEN = {"ts": "10.000000"}


@pytest.mark.parametrize(
    ("replies", "from_ts", "until_ts", "expected"),
    [
        # The first and the last are kept.
        ([ONE, TWO, NINE, TEN], "1.000200", "9.999999", [TWO, NINE]),
        ([ONE, TWO, NINE, TEN], "9.999999", "10.000000", [NINE, TEN]),
        ([ONE, TWO, NINE, TEN], "1.000150", "9.500000", [TWO]),
        ([ONE, TWO, NINE, TEN], "10.000001", "100.000000", []),
        ([ONE, TWO, NINE, TEN], "9.999999", "1.000100", []),
        # The same time can be written without the zeros at its end.
        ([ONE, TWO, NINE, TEN], "1.0002", "10", [TWO, NINE, TEN]),
        # A first ts that is none keeps them from the start.
        ([ONE, TWO, NINE], None, "1.000200", [ONE, TWO]),
        ([ONE, TWO, NINE], "", "1.000200", [ONE, TWO]),
        ([ONE, TWO, NINE], "nan", "1.000200", [ONE, TWO]),
        # A last one that is none keeps no reply.
        ([ONE, TWO], None, "", []),
        ([ONE, TWO], None, "x", []),
        ([ONE, TWO], None, "nan", []),
        ([ONE, TWO], None, None, []),
        ([ONE, TWO], None, 1, []),
        # A reply without a ts is left out.
        (
            [{}, {"ts": None}, ONE, {"ts": 1}, {"ts": "x"}, {"ts": {}}, TWO],
            None,
            "9.0",
            [ONE, TWO],
        ),
        ([], None, "9.0", []),
    ],
)
def test_replies_between(
    replies: list[dict], from_ts: str | None, until_ts: str, expected: list[dict]
):
    kept = replies_between(replies, from_ts=from_ts, until_ts=until_ts)

    assert kept == expected


@pytest.mark.parametrize(
    ("ts", "expected"),
    [
        ("1700000000.000100", Decimal("1700000000.0001")),
        ("1700000000.999999", Decimal("1700000000.999999")),
        ("10", Decimal(10)),
        ("0.000000", Decimal(0)),
        ("", None),
        ("x", None),
        ("nan", None),
        ("-1", None),
        ("1e9", None),
        ("1.", None),
        (".5", None),
        (" 1", None),
        ("1\n", None),
        (None, None),
        (1, None),
        pytest.param("9" * 5000, None, id="5000 digits"),
    ],
)
def test_time_of(ts: object, expected: Decimal | None):
    assert _time_of(ts) == expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {"run": {"turn": [], "日": None}},
            {
                "event_type": "collmbo_elicitation",
                "event_payload": {"run": {"turn": [], "日": None}},
            },
        ),
        (
            {"run_key": "paused-runs/a.json"},
            {
                "event_type": "collmbo_elicitation",
                "event_payload": {"run_key": "paused-runs/a.json"},
            },
        ),
    ],
)
def test_paused_metadata(payload: dict, expected: dict):
    assert paused_metadata(payload) == expected


def _keeps(event_type: object, payload: object) -> dict:
    return {
        "ts": "1.0",
        "text": "asks",
        "metadata": {"event_type": event_type, "event_payload": payload},
    }


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (_keeps("collmbo_elicitation", {"run": {}}), {"run": {}}),
        (
            _keeps("collmbo_elicitation", {"run": {"turn": [], "日": None}}),
            {"run": {"turn": [], "日": None}},
        ),
        (
            _keeps("collmbo_elicitation", {"run_key": "paused-runs/a.json"}),
            {"run_key": "paused-runs/a.json"},
        ),
        (_keeps("collmbo_elicitation", {"run_key": ""}), {"run_key": ""}),
        # Another app's or another kind of metadata.
        (_keeps("collmbo_history", {"run": {}}), None),
        (_keeps("", {"run": {}}), None),
        (_keeps(None, {"run": {}}), None),
        # Nothing is kept.
        (_keeps("collmbo_elicitation", None), None),
        (_keeps("collmbo_elicitation", {}), None),
        (_keeps("collmbo_elicitation", []), None),
        (_keeps("collmbo_elicitation", "run"), None),
        (_keeps("collmbo_elicitation", {"run": []}), None),
        (_keeps("collmbo_elicitation", {"run": None}), None),
        (_keeps("collmbo_elicitation", {"run_key": 3}), None),
        ({"ts": "1.0", "metadata": None}, None),
        ({"ts": "1.0"}, None),
        ({}, None),
        (None, None),
        ("x", None),
    ],
)
def test_read_paused_metadata(message: object, expected: dict | None):
    assert read_paused_metadata(message) == expected
