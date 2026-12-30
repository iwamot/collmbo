from __future__ import annotations

import html
import json
from collections.abc import Iterator
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC
from decimal import Decimal
from itertools import permutations, product
from typing import Literal
from zoneinfo import ZoneInfo

import aiohttp
import pytest
from cobito import Form, build_form_blocks, parse_form
from litellm.types.utils import ChatCompletionMessageToolCall, Function
from mcp.types import InputRequiredResult
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from app.elicitation_logic import (
    BUTTON_ACTIONS,
    PausedCall,
    Press,
    Problems,
    Question,
    Resumed,
    _buttons,
    _clip,
    _domain,
    _escape,
    _only_urls,
    _section,
    _text_at,
    _time_of,
    _url_block,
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
from app.elicitation_logic import _button as build_button


def response(data: dict[str, object], status_code: int = 200) -> AsyncSlackResponse:
    return AsyncSlackResponse(
        client=None,
        http_verb="POST",
        api_url="https://slack.com/api/",
        req_args={},
        data=data,
        headers={},
        status_code=status_code,
    )


def slack_error(reason: str) -> SlackApiError:
    return SlackApiError(reason, response({"ok": False, "error": reason}))


# What the SDK raises when a gateway's page comes in place of Slack's answer:
# it keeps nothing of an HTML one. A plain-text one that comes with status 200
# it takes for a JSON object.
GATEWAY_PAGE = SlackApiError("The request to the Slack API failed.", response({}, 504))
TEXT_PAGE = AttributeError("'str' object has no attribute 'get'")

# --- the questions a server may ask -------------------------------------------------


@dataclass(frozen=True)
class Filling:
    """One way to fill in a form, with what it is read as."""

    # The first field's part of the press's state, if it was filled in.
    state: dict | None
    content: dict | None = None
    problems: tuple[str, ...] = ()
    # What the answered message says of it.
    receipt: str = "_Nothing filled in._"


@dataclass(frozen=True)
class Asked:
    """One question, as the server sends it and as Collmbo is to ask it."""

    key: str
    message: str
    schema: dict | None = None
    fillings: tuple[Filling, ...] = ()
    url: str | None = None
    # The link that opens the URL, and the domain it is said to open.
    link: str = ""

    def request(self) -> dict:
        params: dict = {"mode": "form", "requestedSchema": self.schema}
        if self.url is not None:
            params = {"mode": "url", "url": self.url}
        params["message"] = self.message
        return {"method": "elicitation/create", "params": params}

    def question(self) -> Question:
        form = None
        if self.schema is not None:
            form = parse_form(self.schema)
            assert isinstance(form, Form)
        return Question(key=self.key, message=self.message, form=form, url=self.url)


def _schema(properties: dict, *required: str) -> dict:
    return {"type": "object", "properties": properties, "required": list(required)}


def _typed(text: str | None) -> dict:
    return {"type": "plain_text_input", "value": text}


NAME = Asked(
    "n",
    "Who?",
    _schema({"name": {"type": "string", "title": "Name"}}, "name"),
    (
        Filling(_typed("Ann"), {"name": "Ann"}, receipt="*Name*: Ann"),
        Filling(None, problems=("Name: required.",)),
    ),
)
# Its message is shown as it is, not as mrkdwn.
AGE = Asked(
    "a",
    "*Age* <?>",
    _schema({"age": {"type": "integer", "title": "Age"}}),
    (
        Filling(_typed("7"), {"age": 7}, receipt="*Age*: 7"),
        Filling(_typed("x"), problems=("Age: A whole number.",)),
        Filling(None, {}),
    ),
)
WHEN = Asked(
    "w",
    "",
    _schema(
        {"at": {"type": "string", "format": "date-time"}, "note": {"type": "string"}}
    ),
    (
        Filling(
            {"type": "datetimepicker", "selected_date_time": 1797195600},
            {"at": "2026-12-14T06:00:00+09:00"},
            receipt="*at*: 2026-12-14T06:00:00+09:00",
        ),
        Filling(None, {}),
    ),
)
DAY = Asked(
    "d",
    "Which day?",
    _schema({"day": {"type": "string", "format": "date"}}),
    (Filling(None, {}),),
)
LOGIN = Asked(
    "u",
    "Sign in",
    url="https://auth.example.com/login?x=<1>&y=|",
    link=(
        "<https://auth.example.com/login?x=&lt;1&gt;&amp;y=%7C"
        "|https://auth.example.com/login?x=&lt;1&gt;&amp;y=|>"
        "\nOpens *auth.example.com*"
    ),
)
# What a URL shows of the domain before "@" is not the domain it opens.
TRICK = Asked(
    "t",
    "",
    url="http://bank.example@evil.example:8080/",
    link=(
        "<http://bank.example@evil.example:8080/"
        "|http://bank.example@evil.example:8080/>\nOpens *evil.example*"
    ),
)
ALL = (NAME, AGE, WHEN, DAY, LOGIN, TRICK)


def _asks(largest: int = 3) -> Iterator[tuple[Asked, ...]]:
    """Every order of up to so many of the questions."""
    for size in range(1, largest + 1):
        yield from permutations(ALL, size)


def _questions(asks: tuple[Asked, ...]) -> list[Question]:
    return [ask.question() for ask in asks]


SERVERS = [
    ("Tickets", "Tickets"),
    ("Tick<ets>", "Tick&lt;ets&gt;"),
    ("日&本", "日&amp;本"),
]


def _mrkdwn(block_id: str, text: str) -> dict:
    return {
        "type": "section",
        "block_id": block_id,
        "text": {"type": "mrkdwn", "text": text},
    }


def _button(name: str, label: str, style: str | None) -> dict:
    button = {
        "type": "button",
        "action_id": f"collmbo_elicitation_{name}",
        "text": {"type": "plain_text", "text": label},
        "value": name,
    }
    return button if style is None else {**button, "style": style}


def _parts(asks: tuple[Asked, ...], server: str = "Tickets") -> list[list[dict]]:
    """
    The message that asks: who asks, each question's message and form or
    link, and the buttons they share. A form's own part stands by itself.
    """
    parts = [[_mrkdwn("elicitation.head", f"*{server}* asks:")]]
    for i, ask in enumerate(asks):
        said = {"type": "plain_text", "text": ask.message}
        parts.append(
            [{"type": "section", "block_id": f"message.{i}", "text": said}]
            if ask.message
            else []
        )
        form = ask.question().form
        parts.append(
            [_mrkdwn(f"url.{i}", ask.link)]
            if form is None
            else build_form_blocks(
                form,
                form_id=f"q{i}",
                field_action_id="collmbo_elicitation_field",
                buttons=(),
            )
        )
    # Links alone are approved, not sent.
    send, decline = ("Send", "Decline")
    if all(ask.url is not None for ask in asks):
        send, decline = ("Approve", "Reject")
    buttons = [
        _button("accept", send, "primary"),
        _button("decline", decline, "danger"),
        _button("cancel", "Cancel", None),
    ]
    actions = {
        "type": "actions",
        "block_id": "elicitation.actions",
        "elements": buttons,
    }
    return [*parts, [actions]]


def _message(parts: list[list[dict]]) -> list[dict]:
    return [block for part in parts for block in part]


# --- reading the questions ------------------------------------------------------------


def test_a_request_is_read_as_its_questions_in_the_servers_order():
    for asks in _asks():
        requests = {ask.key: ask.request() for ask in asks}
        given = deepcopy(requests)
        assert read_questions(requests) == _questions(asks)
        assert requests == given
        for request in requests.values():
            # One with no message to show.
            request["params"]["message"] = None
        read = read_questions(requests)
        assert isinstance(read, list)
        assert [question.message for question in read] == [""] * len(asks)


NOT_WEB = "it asks to open a URL that is not a web address"


def _opens(url: object) -> dict:
    return {"method": "elicitation/create", "params": {"mode": "url", "url": url}}


UNASKABLE: list[tuple[object, str]] = [
    (
        {"method": "sampling/createMessage", "params": {}},
        "it asks for 'sampling/createMessage', which Collmbo does not support",
    ),
    (
        {"method": "roots/list"},
        "it asks for 'roots/list', which Collmbo does not support",
    ),
    ("x", "it asks for None, which Collmbo does not support"),
    *(
        (_opens(url), NOT_WEB)
        for url in ("javascript:alert(1)", "https://", "ftp://x", "/login", "", None, 5)
    ),
    (
        {
            "method": "elicitation/create",
            "params": {"requestedSchema": _schema({"x": {"type": "object"}})},
        },
        "field 'x': its type 'object' cannot be asked",
    ),
]


def test_a_request_with_anything_that_cannot_be_asked_says_why_and_asks_nothing():
    for nothing in (None, {}, [], "x"):
        assert read_questions(nothing) == "it asks for nothing Collmbo can show"
    for (request, reason), asks in product(UNASKABLE, [(), *_asks(2)]):
        for place in range(len(asks) + 1):
            requests: list[tuple[str, object]] = [
                (ask.key, ask.request()) for ask in asks
            ]
            requests.insert(place, ("bad", request))
            assert read_questions(dict(requests)) == reason, (request, place)


# --- asking them ------------------------------------------------------------------------


def test_the_message_names_the_server_and_asks_everything_under_shared_buttons():
    for asks, (name, shown) in product(_asks(), SERVERS):
        questions = _questions(asks)
        assert build_question_blocks(name, questions) == _message(_parts(asks, shown))


def test_a_message_slack_would_refuse_is_cut_short_or_not_asked():
    # 50 blocks, and 3000 characters in one.
    for fields, message, link in product(range(44, 51), ["", "m"], [False, True]):
        properties = {f"f{i}": {"type": "string"} for i in range(fields)}
        questions = [Asked("a", message, _schema(properties)).question()]
        if link:
            questions.append(TRICK.question())
        blocks = build_question_blocks("S", questions)
        # Who asks, and the buttons.
        needed = 2 + fields + bool(message) + link
        if needed <= 50:
            assert isinstance(blocks, list)
            assert len(blocks) == needed
        else:
            assert blocks == "it has more fields than one Slack message can hold (50)"
    for length in (2999, 3000, 3001, 9000):
        message = "日" * length
        blocks = build_question_blocks(
            "S", [Asked("a", message, url="http://x").question()]
        )
        assert isinstance(blocks, list)
        shown = blocks[1]["text"]["text"]
        if length <= 3000:
            assert shown == message
        else:
            assert len(shown) == 3000
            assert shown == message[:2999] + "…"


def test_a_url_is_shown_whole_with_its_domain_or_not_asked():
    for length, character, others in product(
        (1, 290, 1400, 1460, 1480, 9000), ("x", "&"), ((), (NAME,))
    ):
        url = "https://a.example/?" + character * length
        asks = (*others, Asked("u", "Sign in", url=url))
        blocks = build_question_blocks("S", _questions(asks))
        # The link and the words around it, "&" being written as "&amp;".
        needed = 2 * len(html.escape(url)) + len("<|>\nOpens *a.example*")
        if needed > 3000:
            assert blocks == "it asks to open a URL too long for Slack to show"
            continue
        assert isinstance(blocks, list)
        shown = html.unescape(blocks[-2]["text"]["text"])
        assert shown == f"<{url}|{url}>\nOpens *a.example*"


CALL = ChatCompletionMessageToolCall(
    id="c1", function=Function(name="n_0_delete", arguments='{"file": "a"}')
)


def _required(requests: dict | None, state: str | None) -> InputRequiredResult:
    return InputRequiredResult.model_validate(
        {
            "resultType": "input_required",
            "inputRequests": requests,
            "requestState": state,
            "_meta": {"icons": ["large"]},
        }
    )


def test_a_call_that_asks_is_paused_with_what_it_takes_to_go_on():
    for asks, (name, shown), state in product(_asks(2), SERVERS, (None, "s1")):
        result = _required({ask.key: ask.request() for ask in asks}, state)
        given = result.model_copy(deep=True)
        paused = read_input_request(result, tool_call=CALL, server_name=name)
        assert isinstance(paused, PausedCall)
        assert paused.tool_calls == (CALL.model_dump(),)
        assert paused.server_name == name
        assert paused.questions == tuple(_questions(asks))
        assert paused.blocks == _message(_parts(asks, shown))
        # What is kept reads back as the same questions, and as JSON.
        assert json.loads(json.dumps(paused.result)) == paused.result
        assert read_questions(paused.result["inputRequests"]) == _questions(asks)
        assert paused.result.get("requestState") == state
        assert "_meta" not in paused.result
        assert result == given


def test_a_call_that_asks_what_cannot_be_asked_says_why():
    unaskable = {
        "method": "elicitation/create",
        "params": {
            "message": "",
            "requestedSchema": _schema(
                {f"f{i}": {"type": "string"} for i in range(49)}
            ),
        },
    }
    script = _opens("javascript:alert(1)")
    script["params"]["message"] = ""
    cases: list[tuple[dict | None, str]] = [
        (None, "it asks for nothing Collmbo can show"),
        ({"k": script}, NOT_WEB),
        (
            {"k": unaskable},
            "it has more fields than one Slack message can hold (50)",
        ),
    ]
    for (requests, reason), (name, _) in product(cases, SERVERS):
        result = _required(requests, "s1")
        assert read_input_request(result, tool_call=CALL, server_name=name) == reason


def test_the_text_says_who_asks_and_everything_asked():
    for asks, (name, _) in product(_asks(), SERVERS):
        lines = question_text(name, _questions(asks)).split("\n")
        assert lines.pop(0) == f"{name} asks:"
        for ask in asks:
            for said in (ask.message, ask.url):
                if said:
                    assert lines.pop(0) == said
        assert lines == []


def test_the_time_zone_is_needed_only_to_send_a_date_time():
    for asks, action in product(_asks(), BUTTON_ACTIONS.values()):
        needed = action == "accept" and WHEN in asks
        assert needs_time_zone(_questions(asks), action) is needed, (asks, action)


# --- the answer --------------------------------------------------------------------------

Fillings = tuple[Filling | None, ...]


def _filled(asks: tuple[Asked, ...]) -> Iterator[Fillings]:
    """Every way to fill in the forms; None stands for a link."""
    yield from product(*(ask.fillings or (None,) for ask in asks))


def _state(fillings: Fillings) -> dict:
    return {
        "values": {
            f"q{i}.0": {"v": filling.state}
            for i, filling in enumerate(fillings)
            if filling is not None and filling.state is not None
        }
    }


def test_declining_or_cancelling_answers_every_question_whatever_is_filled_in():
    actions: list[Literal["decline", "cancel"]] = ["decline", "cancel"]
    for asks in _asks(2):
        for fillings, action in product(_filled(asks), actions):
            assert read_answers(
                _questions(asks), action, state=_state(fillings), time_zone=UTC
            ) == {ask.key: {"action": action} for ask in asks}


def test_sending_answers_every_question_or_says_what_is_wrong_with_each():
    for asks in _asks():
        for fillings in _filled(asks):
            state = _state(fillings)
            given = deepcopy(state)
            read = read_answers(
                _questions(asks),
                "accept",
                state=state,
                time_zone=ZoneInfo("Asia/Tokyo"),
            )
            pairs = list(zip(asks, fillings, strict=True))
            wrong = {
                ask.key: list(filling.problems)
                for ask, filling in pairs
                if filling is not None and filling.problems
            }
            # One form not filled in as asked keeps everything from being sent.
            assert read == (
                Problems(wrong)
                if wrong
                else {
                    ask.key: {"action": "accept"}
                    if filling is None
                    else {"action": "accept", "content": filling.content}
                    for ask, filling in pairs
                }
            ), (asks, fillings)
            assert state == given


def test_the_problems_of_each_form_are_shown_right_under_it():
    texts = [["Name: required."], ["Age: A whole number.", "日本 <x>"]]
    for asks in _asks():
        forms = [i for i, ask in enumerate(asks) if ask.schema is not None]
        for told in product([None, *texts], repeat=len(forms)):
            problems = {i: said for i, said in zip(forms, told, strict=True) if said}
            parts = _parts(asks)
            blocks = _message(parts)
            given = deepcopy(blocks)
            for i, said in problems.items():
                # Parts are the head, then two for each question.
                parts[2 * i + 2].append(
                    {
                        "type": "context",
                        "block_id": f"q{i}.problems",
                        "elements": [
                            {
                                "type": "mrkdwn",
                                "text": "\n".join(
                                    f":warning: {s.replace('<x>', '&lt;x&gt;')}"
                                    for s in said
                                ),
                                "verbatim": True,
                            }
                        ],
                    }
                )
            by_key = Problems({asks[i].key: said for i, said in problems.items()})
            shown = show_problems(blocks, _questions(asks), by_key)
            assert shown == _message(parts), (asks, told)
            # Sent again just as wrong, the message stays the same.
            assert show_problems(shown, _questions(asks), by_key) == shown
            assert blocks == given


def test_an_answered_message_records_the_answer_and_who_gave_it():
    actions: list[tuple[Literal["accept", "decline", "cancel"], str, str]] = [
        ("accept", "Sent", "Approved"),
        ("decline", "Declined", "Rejected"),
        ("cancel", "Cancelled", "Cancelled"),
    ]
    for asks in _asks():
        links_alone = all(ask.url is not None for ask in asks)
        for fillings, (action, sent, approved) in product(_filled(asks), actions):
            if any(filling is not None and filling.problems for filling in fillings):
                continue
            pairs = list(zip(asks, fillings, strict=True))
            parts = _parts(asks)
            blocks = _message(parts)
            responses: dict[str, dict] = {}
            for i, (ask, filling) in enumerate(pairs):
                responses[ask.key] = {"action": action}
                if filling is None:
                    continue
                if action == "accept":
                    responses[ask.key]["content"] = filling.content
                receipt = filling.receipt if action == "accept" else f"_{sent}._"
                parts[2 * i + 2] = [
                    {
                        "type": "context",
                        "block_id": f"q{i}.receipt",
                        "elements": [
                            {"type": "mrkdwn", "text": receipt, "verbatim": True}
                        ],
                    }
                ]
            # No buttons are left to press.
            by = f"{approved if links_alone else sent} by <@U1>"
            parts[-1] = [
                {
                    "type": "context",
                    "block_id": "elicitation.actions",
                    "elements": [{"type": "mrkdwn", "text": by}],
                }
            ]
            given = deepcopy((blocks, responses))
            assert answered_blocks(
                blocks, _questions(asks), responses, action=action, user_id="U1"
            ) == _message(parts), (asks, fillings, action)
            assert (blocks, responses) == given


def test_a_message_awaits_an_answer_until_it_records_one():
    actions: list[Literal["accept", "decline", "cancel"]] = [
        "accept",
        "decline",
        "cancel",
    ]
    for asks in _asks():
        blocks, questions = _message(_parts(asks)), _questions(asks)
        assert awaits_answer(blocks)
        # What is wrong with a form is shown for the person to press again.
        problems = Problems({ask.key: ["Fix it."] for ask in asks if ask.schema})
        assert awaits_answer(show_problems(blocks, questions, problems))
        for action in actions:
            responses = {ask.key: {"action": action} for ask in asks}
            answered = answered_blocks(
                blocks, questions, responses, action=action, user_id="U1"
            )
            assert not awaits_answer(answered), (asks, action)
    # Buttons of something else are not the question's.
    assert not awaits_answer([])
    assert not awaits_answer([{"type": "actions", "elements": []}, {"type": "divider"}])


def test_an_answer_is_shown_again_after_longer_pauses_unless_slack_refused_it():
    lost = [
        aiohttp.ServerDisconnectedError(),
        aiohttp.ClientConnectionError("connection reset"),
        TimeoutError(),
        GATEWAY_PAGE,
        TEXT_PAGE,
        # Slack says that part of what was asked may have been done.
        slack_error("internal_error"),
        slack_error("fatal_error"),
    ]
    # The SDK has waited out a rate limit already.
    refusals = ["message_not_found", "cant_update_message", "ratelimited"]
    for error in lost:
        pauses = [pause_before_showing_again(error, tries=n) for n in range(1, 6)]
        first, second, *rest = pauses
        assert first is not None and second is not None
        # The person who pressed is waiting meanwhile.
        assert 0 < first < second < 5
        assert rest == [None] * 3, "three tries in all"
        for none_yet in (0, -9):
            assert pause_before_showing_again(error, tries=none_yet) == first
    for reason, tries in product(refusals, range(1, 6)):
        assert pause_before_showing_again(slack_error(reason), tries=tries) is None


# --- the paused reply ---------------------------------------------------------------------


def test_a_paused_call_holds_itself_and_the_calls_after_it():
    call = PausedCall(
        tool_calls=({"id": "before"},),
        server_name="Tickets",
        result={"inputRequests": {}},
        questions=(),
        blocks=[{"type": "divider"}],
    )
    given = deepcopy(call)
    calls = [
        ChatCompletionMessageToolCall(
            id=f"c{i}", function=Function(name=f"n_{i}_run", arguments='{"a": "日"}')
        )
        for i in range(3)
    ]
    for start in range(4):
        held = with_calls_left(call, calls[start:])
        assert held == replace(given, tool_calls=held.tool_calls)
        # They come back from JSON as the calls they were.
        kept = json.loads(json.dumps(held.tool_calls))
        assert [ChatCompletionMessageToolCall(**left) for left in kept] == calls[start:]
        assert call == given


def test_only_the_call_that_paused_has_the_answer():
    calls = [
        ChatCompletionMessageToolCall(
            id=f"c{i}", function=Function(name=f"n_{i}_run", arguments="{}")
        )
        for i in range(3)
    ]
    answer = Resumed(tool_calls=(), turn=[], input_responses={}, request_state=None)
    for size, resumed in product(range(4), [None, answer]):
        to_run = calls_to_run(calls[:size], resumed)
        assert [call.tool_call for call in to_run] == calls[:size]
        assert [call.answer for call in to_run] == [resumed, None, None][:size]
        for index, call in enumerate(to_run):
            # What waits with a call is itself and all that come after it.
            assert calls[:index] + list(call.left) == calls[:size]


def test_a_paused_reply_goes_on_with_its_calls_in_order():
    assert resumed_tool_calls(None) == []
    calls = [
        ChatCompletionMessageToolCall(
            id=f"c{i}", function=Function(name=name, arguments=arguments)
        )
        for i, (name, arguments) in enumerate(
            [("n_0_delete", '{"file": "a"}'), ("weather", "{}"), ("gone", "{")]
        )
    ]
    for size in range(1, 4):
        for picked in permutations(calls, size):
            resumed = Resumed(
                tool_calls=picked,
                turn=[],
                input_responses={},
                request_state=None,
            )
            assert resumed_tool_calls(resumed) == list(picked)


def test_the_server_is_given_the_answers_and_the_state_it_left():
    assert resumed_inputs(None) == (None, None)
    answers: list[dict] = [
        {"action": "accept", "content": {"name": "Ann", "age": 7, "ok": True}},
        {"action": "accept"},
        {"action": "decline"},
        {"action": "cancel"},
    ]
    for size, state in product(range(3), (None, "", "s1")):
        for given in product(answers, repeat=size):
            kept = {f"q{i}": answer for i, answer in enumerate(given)}
            resumed = Resumed(
                tool_calls=(),
                turn=[],
                input_responses=deepcopy(kept),
                request_state=state,
            )
            responses, request_state = resumed_inputs(resumed)
            assert responses is not None
            sent = {
                key: response.model_dump(mode="json", by_alias=True, exclude_none=True)
                for key, response in responses.items()
            }
            # Each answer reaches the server as it was kept.
            assert {
                key: {name: response[name] for name in kept[key]}
                for key, response in sent.items()
            } == kept
            assert request_state == state
            assert resumed.input_responses == kept


def test_an_answer_that_does_not_read_as_one_gives_the_server_nothing():
    for action, content in product(
        ("accept", "decline", "cancel"), (None, {}, {"n": 1, "日": ["a"]})
    ):
        read = elicit_result({"action": action, "content": content})
        assert (read.action, read.content) == (action, content)
    odd: list = [{}, {"action": "send"}, {"action": None}]
    odd += [{"action": "accept", "content": content} for content in ("x", {"a": {}})]
    for response in odd:
        read = elicit_result(response)
        assert (read.action, read.content) == ("cancel", None), response


def test_the_model_is_told_why_nobody_was_asked():
    for reason in ["it asks for 'roots/list'", "日本", *(r for _, r in UNASKABLE)]:
        assert unanswerable_text(reason) == (
            "The tool asked for the user's input, which Collmbo did not ask for: "
            f"{reason}. The tool did not run."
        )


def test_the_replies_kept_are_those_from_the_first_sent_to_the_last():
    # Seconds and microseconds; as text, 10 comes before 9.
    times = [(1, 100), (1, 200), (1, 300), (9, 999_999), (10, 0), (10, 1)]
    replies = [{"ts": f"{s}.{us:06}", "text": f"{s} {us}"} for s, us in times]
    given = deepcopy(replies)
    ends = [*times, (0, 0), (1, 150), (9, 500_000), (100, 0)]
    for since, until, short in product([None, *ends], ends, [False, True]):
        first, last = (
            None if end is None else _written(*end, short=short)
            for end in (since, until)
        )
        assert last is not None
        assert replies_between(replies, from_ts=first, until_ts=last) == [
            reply
            for reply, time in zip(replies, times, strict=True)
            if (since is None or since <= time) and time <= until
        ], (first, last)
        assert replies == given


def test_a_ts_is_read_as_the_time_it_is_written_as():
    for seconds, micros in product((0, 9, 10, 1_700_000_000), (0, 1, 999_999)):
        for short in (False, True):
            time = _time_of(_written(seconds, micros, short=short))
            assert time == Decimal(seconds) + Decimal(micros) / 1_000_000
    odd: list = ["", "x", "nan", "-1", "1e9", "1.", ".5", " 1", "9" * 5000, None, 1]
    for ts in odd:
        assert _time_of(ts) is None, ts


def test_what_is_no_time_keeps_no_reply_or_does_not_narrow_them():
    replies = [{"ts": "1.0"}, {"ts": "2.0"}]
    odd: list = ["", "x", "nan", "-1", "1e9", "9" * 5000, None, 1, {}]
    for ts in odd:
        assert replies_between(replies, from_ts=ts, until_ts="2.0") == replies
        assert replies_between(replies, from_ts=None, until_ts=ts) == []
        for given in ([{"ts": ts}, *replies], [*replies, {}, {"ts": ts}]):
            assert replies_between(given, from_ts=None, until_ts="2.0") == replies


def _written(seconds: int, micros: int, *, short: bool) -> str:
    text = f"{seconds}.{micros:06}"
    # The same time can be written without the zeros at its end.
    return text.rstrip("0").rstrip(".") if short else text


EVENT = "collmbo_elicitation"
KEPT: list[dict] = [
    {"run": {}},
    {"run": {"turn": [], "日": None}},
    {"run_key": "paused-runs/a.json"},
    {"run_key": ""},
]


def test_a_paused_reply_is_kept_as_it_is_in_the_messages_metadata():
    for payload in KEPT:
        given = deepcopy(payload)
        metadata = paused_metadata(payload)
        assert metadata == {"event_type": EVENT, "event_payload": given}
        assert json.loads(json.dumps(metadata)) == metadata


@pytest.mark.parametrize("around", [{}, {"ts": "1.0", "text": "asks"}])
def test_only_a_message_that_keeps_a_paused_reply_reads_as_one(around: dict):
    nothing_kept = [None, {}, [], "run", {"run": []}, {"run": None}, {"run_key": 3}]
    events = [EVENT, "collmbo_history", "", None]
    for event, payload in product(events, [*KEPT, *nothing_kept]):
        message = {
            **around,
            "metadata": {"event_type": event, "event_payload": payload},
        }
        given = deepcopy(message)
        kept = event == EVENT and payload in KEPT
        assert read_paused_metadata(message) == (payload if kept else None), message
        assert message == given
    for message in (None, "x", around, {**around, "metadata": None}):
        assert read_paused_metadata(message) is None


# --- the parts, one by one -------------------------------------------------------------


def test_the_domain_is_the_one_a_web_address_opens():
    for scheme, before, port, path in product(
        ("http", "https", "HTTPS"),
        ("", "bank.example@", "user:pass@"),
        ("", ":8080"),
        ("", "/", "/a?b=c@d.example", "#x@d.example"),
    ):
        for host in ("evil.example", "EVIL.example", "日本.example"):
            url = f"{scheme}://{before}{host}{port}{path}"
            assert _domain(url) == host.lower(), url
    for url in (
        "",
        "/login",
        "evil.example",
        "ftp://x",
        "javascript:alert(1)",
        "https://",
        "https://[",
        "https://[x]/",
    ):
        assert not _domain(url), url


def test_a_link_opens_and_shows_the_whole_url_with_its_domain():
    paths = ("", "?a=1&b=<2>", "?y=|", "?q=日本", "|x|")
    for domain, path in product(("a.example", "日本.example"), paths):
        url = f"https://{domain}/{path}"
        block = _url_block(url, block_id="url.3")
        # A "|" would end the link where the words it shows begin.
        link = url.replace("|", "%7C")
        text = html.escape(f"{link}|{url}", quote=False)
        assert block == _mrkdwn("url.3", f"<{text}>\nOpens *{domain}*")


def test_the_buttons_give_each_answer_once():
    for asks in _asks():
        actions = _buttons(_questions(asks))
        assert actions["type"] == "actions"
        given = {button["action_id"]: button["value"] for button in actions["elements"]}
        assert given == BUTTON_ACTIONS
        accept, decline, cancel = (
            button["text"]["text"] for button in actions["elements"]
        )
        # What is filled in is sent, and a link alone is approved.
        filled_in = any(ask.schema is not None for ask in asks)
        assert accept == ("Send" if filled_in else "Approve")
        assert decline == ("Decline" if filled_in else "Reject")
        assert cancel == "Cancel"


def test_a_button_answers_as_its_action_does():
    for (action_id, action), label, style in product(
        BUTTON_ACTIONS.items(), ("Send", "送る"), (None, "primary", "danger")
    ):
        name = action_id.removeprefix("collmbo_elicitation_")
        assert name == action
        built = build_button(action, label, style=style)
        assert built == _button(name, label, style)


def test_questions_are_urls_alone_until_one_is_a_form():
    links = [LOGIN.question(), TRICK.question()]
    for size in range(4):
        for picked in product(links, repeat=size):
            assert _only_urls(picked)
            for place in range(size + 1):
                mixed = [*picked[:place], NAME.question(), *picked[place:]]
                assert not _only_urls(mixed)


def test_a_section_holds_its_text_up_to_what_slack_takes():
    for block_id, length in product(("elicitation.head", "url.0"), (1, 2999, 3000)):
        assert _section("日" * length, block_id=block_id) == _mrkdwn(
            block_id, "日" * length
        )
    for length in (3001, 9000):
        cut = _section("日" * length, block_id="url.0")["text"]["text"]
        assert len(cut) == 3000
        assert cut.strip("日") == "…"


def test_escaped_text_holds_no_markup_and_reads_as_written():
    for pieces in product(("&", "<", ">", "&lt;", "<@U1>", "日"), repeat=3):
        text = "".join(pieces)
        escaped = _escape(text)
        assert "<" not in escaped
        assert ">" not in escaped
        assert html.unescape(escaped) == text


def test_clipped_text_fits_and_shows_as_much_as_it_can():
    for text, limit in product(("", "a", "abc", "日本語です", "x" * 50), (1, 3, 5, 49)):
        clipped = _clip(text, limit)
        if len(text) <= limit:
            assert clipped == text
        else:
            assert len(clipped) == limit
            assert clipped[-1] == "…"
            assert text.startswith(clipped[:-1])


def test_a_reply_goes_on_after_the_messages_it_had():
    assert turn_so_far(None) == []
    said = [{"role": "assistant", "content": "Hm"}, {"role": "tool", "content": "7"}]
    for size in range(4):
        for turn in product(said, repeat=size):
            resumed = Resumed(
                tool_calls=(), turn=list(turn), input_responses={}, request_state=None
            )
            messages = turn_so_far(resumed)
            assert messages == list(turn)
            # The reply adds its own, which are not the kept one's.
            messages.append({"role": "assistant", "content": "More"})
            assert resumed.turn == list(turn)


def test_a_press_says_who_pressed_what_and_where():
    states: list[dict | None] = [None, {"values": {}}, {"values": {"q0": {"a": {}}}}]
    for (action_id, action), user, state in product(
        BUTTON_ACTIONS.items(), ["U1", "U2"], states
    ):
        body = {
            "type": "block_actions",
            "user": {"id": user, "username": "ann"},
            "container": {
                "type": "message",
                "channel_id": "C1",
                "message_ts": "2.000200",
                "thread_ts": "1.000100",
            },
            "message": {"ts": "2.000200", "thread_ts": "1.000100"},
            "actions": [{"action_id": action_id, "type": "button", "value": action}],
        }
        if state is not None:
            body["state"] = state
        given = deepcopy(body)
        assert read_press(body) == Press(
            channel_id="C1",
            message_ts="2.000200",
            thread_ts="1.000100",
            user_id=user,
            action=action,
            state=state,
        )
        assert body == given


def test_what_does_not_say_who_pressed_what_and_where_is_no_press():
    body: dict = {
        "user": {"id": "U1"},
        "container": {"channel_id": "C1", "message_ts": "2.0"},
        "message": {"thread_ts": "1.0"},
        "actions": [{"action_id": "collmbo_elicitation_accept"}],
    }
    assert isinstance(read_press(body), Press)
    odd: list = [None, "x", 1, [], {}, [None], ["x"], [{}], [{"action_id": "other"}]]
    for key, value in product(body, odd):
        assert isinstance(read_press({**body, key: value}), ValueError), (key, value)
    texts = [
        ("user", "id"),
        ("container", "channel_id"),
        ("container", "message_ts"),
        ("message", "thread_ts"),
    ]
    for (part, key), value in product(texts, (None, "", 1, [])):
        changed = deepcopy(body)
        changed[part][key] = value
        assert isinstance(read_press(changed), ValueError), (part, key, value)
    for value in odd:
        assert isinstance(read_press(value), ValueError)
        read = read_press({**body, "state": value})
        assert isinstance(read, Press)
        assert read.state == (value if isinstance(value, dict) else None)


def test_a_text_of_a_payload_is_read_where_there_is_one():
    for text in ("U1", "日本", ""):
        assert _text_at({"user": {"id": text, "name": "x"}}, "user", "id") == text
    odd: list = [None, "x", 1, [], ["id"], {}, {"id": None}, {"id": 1}, {"ID": "U1"}]
    for value in odd:
        assert _text_at(value, "user", "id") == ""
        assert _text_at({"user": value}, "user", "id") == ""
