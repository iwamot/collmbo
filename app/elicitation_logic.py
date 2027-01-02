"""
Pure logic for asking people in Slack what an MCP server asks of them.

A tool call can come back from an MCP server as a request for input
(`InputRequiredResult`) instead of its result: the server's elicitations,
each a form to fill in or a URL to open. Collmbo asks them in one message,
under shared Send (Approve, for URLs alone), Decline, and Cancel buttons, and
keeps the paused reply in the message's metadata. Whoever in the thread
presses a button answers every question at once, and the reply goes on
from there.

A request Collmbo cannot ask in full (a form or a URL Slack cannot show, or
input other than elicitation) is not asked at all: the model is told why instead.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import tzinfo
from decimal import Decimal
from typing import Literal
from urllib.parse import urlsplit

from cobito import (
    Form,
    build_form_blocks,
    describe_answer,
    may_have_gone_through,
    parse_form,
    read_form,
    replace_form_blocks,
    show_form_problems,
)
from litellm.types.utils import ChatCompletionMessageToolCall
from mcp.types import ElicitResult, InputRequiredResult, InputResponses

# The message metadata event that holds a paused reply.
ELICITATION_EVENT_TYPE = "collmbo_elicitation"

# The action_id of every form field. Slack sends an action when some of them
# change, which only needs acknowledging.
FIELD_ACTION_ID = "collmbo_elicitation_field"

Action = Literal["accept", "decline", "cancel"]

# The buttons' action_ids, and the answer each gives.
_BUTTON_PREFIX = "collmbo_elicitation_"
BUTTON_ACTIONS: dict[str, Action] = {
    f"{_BUTTON_PREFIX}accept": "accept",
    f"{_BUTTON_PREFIX}decline": "decline",
    f"{_BUTTON_PREFIX}cancel": "cancel",
}

_ACTIONS_BLOCK_ID = "elicitation.actions"
_MAX_BLOCKS = 50
_SECTION_TEXT_MAX = 3000

# How long to wait, in seconds, before showing an answer again: each time a
# little longer, for Slack to recover, while the person waits.
_SHOW_AGAIN_PAUSES = (1.0, 2.0)


@dataclass(frozen=True)
class Question:
    """One elicitation: a form to fill in, or a URL to open."""

    key: str
    message: str
    form: Form | None = None
    url: str | None = None


@dataclass(frozen=True)
class PausedCall:
    """A tool call that stopped for the user's input, and the calls after it."""

    # The call and the ones the model made after it, as the assistant
    # message holds them.
    tool_calls: tuple[dict, ...]
    server_name: str
    # The server's InputRequiredResult, as JSON.
    result: dict
    questions: tuple[Question, ...]
    blocks: list[dict]


@dataclass(frozen=True)
class Paused:
    """A reply that stopped to ask, and the message that asks."""

    blocks: list[dict]
    text: str
    metadata: dict


@dataclass(frozen=True)
class Resumed:
    """The answer a paused reply goes on with."""

    # The paused call first, then the ones after it.
    tool_calls: tuple[ChatCompletionMessageToolCall, ...]
    # The reply's messages so far.
    turn: list[dict]
    # Each question's ElicitResult by its key, as JSON.
    input_responses: dict[str, dict]
    request_state: str | None


def read_questions(input_requests: object) -> list[Question] | str:
    """
    Read an input request's elicitations as questions Slack can ask.

    Args:
        input_requests (object): The `inputRequests` of an
            `InputRequiredResult`, as JSON.

    Returns:
        list[Question] | str: The questions in the server's order, or why
            they cannot be asked.
    """
    if not isinstance(input_requests, Mapping) or not input_requests:
        return "it asks for nothing Collmbo can show"
    questions: list[Question] = []
    for key, request in input_requests.items():
        method = request.get("method") if isinstance(request, Mapping) else None
        if method != "elicitation/create":
            return f"it asks for {_written(method)}, which Collmbo does not support"
        params = request.get("params")
        params = params if isinstance(params, Mapping) else {}
        message = params.get("message")
        message = message if isinstance(message, str) else ""
        if params.get("mode") == "url":
            url = params.get("url")
            if not isinstance(url, str) or not _domain(url):
                return "it asks to open a URL that is not a web address"
            questions.append(Question(key=str(key), message=message, url=url))
            continue
        form = parse_form(params.get("requestedSchema"))
        if isinstance(form, ValueError):
            return str(form)
        questions.append(Question(key=str(key), message=message, form=form))
    return questions


def _written(value: object) -> str:
    """Write a value as Python does, or say that Python cannot."""
    try:
        return repr(value)
    except ValueError, RecursionError:
        return "(too long to write)"


def _domain(url: str) -> str | None:
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https"):
        return None
    return parts.hostname


def build_question_blocks(
    server_name: str, questions: Sequence[Question]
) -> list[dict] | str:
    """
    Build the message that asks the questions, its buttons under them.

    Args:
        server_name (str): The MCP server that asks.
        questions (Sequence[Question]): What `read_questions` read.

    Returns:
        list[dict] | str: The blocks, or why one message cannot hold them.
    """
    blocks: list[dict] = [
        _section(f"*{_escape(server_name)}* asks:", block_id="elicitation.head")
    ]
    for index, question in enumerate(questions):
        if question.message:
            blocks.append(
                {
                    "type": "section",
                    "block_id": f"message.{index}",
                    "text": {
                        "type": "plain_text",
                        "text": _clip(question.message, _SECTION_TEXT_MAX),
                    },
                }
            )
        if question.form is not None:
            blocks.extend(
                build_form_blocks(
                    question.form,
                    form_id=f"q{index}",
                    field_action_id=FIELD_ACTION_ID,
                    buttons=(),
                )
            )
        if question.url is not None:
            url_block = _url_block(question.url, block_id=f"url.{index}")
            if url_block is None:
                return "it asks to open a URL too long for Slack to show"
            blocks.append(url_block)
    blocks.append(_buttons(questions))
    if len(blocks) > _MAX_BLOCKS:
        return f"it has more fields than one Slack message can hold ({_MAX_BLOCKS})"
    return blocks


def read_input_request(
    result: InputRequiredResult,
    *,
    tool_call: ChatCompletionMessageToolCall,
    server_name: str,
) -> PausedCall | str:
    """
    Read a server's request for the user's input as a call to pause.

    Args:
        result (InputRequiredResult): The server's request.
        tool_call (ChatCompletionMessageToolCall): The call it answers.
        server_name (str): The server's name, to show who asks.

    Returns:
        PausedCall | str: The call to pause, or why Collmbo cannot ask for
            the input in full.
    """
    # What a later call needs back; the result's `_meta` (the server's icons,
    # say) would only take up the asking message's metadata.
    dumped = result.model_dump(
        mode="json",
        by_alias=True,
        exclude_none=True,
        include={"input_requests", "request_state"},
    )
    questions = read_questions(dumped.get("inputRequests"))
    if isinstance(questions, str):
        return questions
    blocks = build_question_blocks(server_name, questions)
    if isinstance(blocks, str):
        return blocks
    return PausedCall(
        tool_calls=(tool_call.model_dump(),),
        server_name=server_name,
        result=dumped,
        questions=tuple(questions),
        blocks=blocks,
    )


def _url_block(url: str, *, block_id: str) -> dict | None:
    # The link shows the whole URL and the domain it opens, so the person can
    # see where it goes before agreeing to open it. Cut short, it would do
    # neither, so a URL too long for one section has no block.
    link = _escape(url).replace("|", "%7C")
    text = f"<{link}|{_escape(url)}>\nOpens *{_escape(str(_domain(url)))}*"
    if len(text) > _SECTION_TEXT_MAX:
        return None
    return _section(text, block_id=block_id)


def _buttons(questions: Sequence[Question]) -> dict:
    only_urls = all(question.url is not None for question in questions)
    labels = ("Approve", "Reject") if only_urls else ("Send", "Decline")
    return {
        "type": "actions",
        "block_id": _ACTIONS_BLOCK_ID,
        "elements": [
            _button("accept", labels[0], style="primary"),
            _button("decline", labels[1], style="danger"),
            _button("cancel", "Cancel"),
        ],
    }


def _button(action: Action, label: str, *, style: str | None = None) -> dict:
    button: dict = {
        "type": "button",
        "action_id": f"{_BUTTON_PREFIX}{action}",
        "text": {"type": "plain_text", "text": label},
        "value": action,
    }
    if style is not None:
        button["style"] = style
    return button


def question_text(server_name: str, questions: Sequence[Question]) -> str:
    """
    Write the questions as the message's text: its notification, and what
    later turns of the thread read of it.

    Args:
        server_name (str): The MCP server that asks.
        questions (Sequence[Question]): The questions.

    Returns:
        str: One line saying who asks, then each question's message.
    """
    lines = [f"{server_name} asks:"]
    for question in questions:
        lines.append(question.message or "")
        if question.url is not None:
            lines.append(question.url)
    return "\n".join(line for line in lines if line)


@dataclass(frozen=True)
class Press:
    """A press of one of the buttons under a question."""

    channel_id: str
    message_ts: str
    # The thread the question is in.
    thread_ts: str
    # Who pressed it.
    user_id: str
    action: Action
    # What the forms above the buttons hold.
    state: dict | None


def read_press(body: object) -> Press | ValueError:
    """
    Read what Slack sends when a button is pressed.

    Args:
        body (object): The block_actions payload.

    Returns:
        Press | ValueError: The press; or the error, returned rather than
            raised, when the payload does not say what was pressed, where or
            by whom.
    """
    channel_id = _text_at(body, "container", "channel_id")
    message_ts = _text_at(body, "container", "message_ts")
    thread_ts = _text_at(body, "message", "thread_ts")
    user_id = _text_at(body, "user", "id")
    actions = body.get("actions") if isinstance(body, Mapping) else None
    first = actions[0] if isinstance(actions, list) and actions else None
    action = BUTTON_ACTIONS.get(_text_at({"action": first}, "action", "action_id"))
    if not (channel_id and message_ts and thread_ts and user_id) or action is None:
        return ValueError("What Slack sent is no press of a question's button")
    state = body.get("state") if isinstance(body, Mapping) else None
    return Press(
        channel_id=channel_id,
        message_ts=message_ts,
        thread_ts=thread_ts,
        user_id=user_id,
        action=action,
        state=state if isinstance(state, dict) else None,
    )


def _text_at(body: object, part: str, key: str) -> str:
    """Read a text of a part of a payload; empty when there is none."""
    inner = body.get(part) if isinstance(body, Mapping) else None
    text = inner.get(key) if isinstance(inner, Mapping) else None
    return text if isinstance(text, str) else ""


def needs_time_zone(questions: Sequence[Question], action: Action) -> bool:
    """
    Tell whether reading the answer needs the presser's time zone.

    Args:
        questions (Sequence[Question]): The questions.
        action (Action): The answer the button gives.

    Returns:
        bool: True when what is sent has a date-time, which Slack's picker
            shows in the viewer's own time zone.
    """
    return action == "accept" and any(
        field.kind == "date_time"
        for question in questions
        if question.form is not None
        for field in question.form.fields
    )


@dataclass(frozen=True)
class Problems:
    """What keeps an answer from being sent, by question key."""

    by_key: dict[str, list[str]]


def read_answers(
    questions: Sequence[Question],
    action: Action,
    *,
    state: object,
    time_zone: tzinfo,
) -> dict[str, dict] | Problems:
    """
    Read a button press as the answer to every question.

    Args:
        questions (Sequence[Question]): The questions.
        action (Action): The button's answer.
        state (object): The press's `state`.
        time_zone (tzinfo): The presser's time zone, for date-times.

    Returns:
        dict[str, dict] | Problems: The `ElicitResult` of each question by
            its key, as JSON; or, when a form is not filled in as its schema
            asks, the problems of each such form.
    """
    if action != "accept":
        return {question.key: {"action": action} for question in questions}
    responses: dict[str, dict] = {}
    problems: dict[str, list[str]] = {}
    for index, question in enumerate(questions):
        if question.form is None:
            responses[question.key] = {"action": "accept"}
            continue
        answer = read_form(
            question.form, form_id=f"q{index}", state=state, time_zone=time_zone
        )
        if isinstance(answer, list):
            problems[question.key] = answer
        else:
            responses[question.key] = {"action": "accept", "content": answer}
    return Problems(problems) if problems else responses


def show_problems(
    blocks: Sequence[dict],
    questions: Sequence[Question],
    problems: Problems,
) -> list[dict]:
    """
    Show under each form what keeps its answer from being sent.

    Args:
        blocks (Sequence[dict]): The message's blocks.
        questions (Sequence[Question]): The questions.
        problems (Problems): What `read_answers` found.

    Returns:
        list[dict]: The blocks with the problems shown.
    """
    shown = list(blocks)
    for index, question in enumerate(questions):
        if question.key in problems.by_key:
            shown = show_form_problems(
                shown, form_id=f"q{index}", problems=problems.by_key[question.key]
            )
    return shown


_RECEIPTS: dict[Action, str] = {
    "accept": "Sent",
    "decline": "Declined",
    "cancel": "Cancelled",
}


def answered_blocks(
    blocks: Sequence[dict],
    questions: Sequence[Question],
    responses: Mapping[str, dict],
    *,
    action: Action,
    user_id: str,
) -> list[dict]:
    """
    Turn the asking message into a record of its answer.

    Each form becomes what was sent, or goes, and the buttons become who
    answered and how, so nobody answers twice.

    Args:
        blocks (Sequence[dict]): The message's blocks.
        questions (Sequence[Question]): The questions.
        responses (Mapping[str, dict]): What `read_answers` read.
        action (Action): The button's answer.
        user_id (str): Who pressed it.

    Returns:
        list[dict]: The blocks of the answered message.
    """
    answered = list(blocks)
    for index, question in enumerate(questions):
        if question.form is None:
            continue
        content = responses.get(question.key, {}).get("content")
        receipt = (
            describe_answer(question.form, content)
            if isinstance(content, Mapping) and content
            else "_Nothing filled in._"
        )
        if action != "accept":
            receipt = f"_{_RECEIPTS[action]}._"
        answered = replace_form_blocks(answered, form_id=f"q{index}", receipt=receipt)
    by = {
        "accept": "Approved" if _only_urls(questions) else "Sent",
        "decline": "Rejected" if _only_urls(questions) else "Declined",
        "cancel": "Cancelled",
    }[action]
    return [
        (
            {
                "type": "context",
                "block_id": _ACTIONS_BLOCK_ID,
                "elements": [{"type": "mrkdwn", "text": f"{by} by <@{user_id}>"}],
            }
            if block.get("block_id") == _ACTIONS_BLOCK_ID
            else block
        )
        for block in answered
    ]


def awaits_answer(blocks: Sequence[dict]) -> bool:
    """
    Tell whether an asking message is still to be answered.

    A press can arrive after the answer, from someone whose Slack still showed
    the buttons, and the message keeps its paused reply all the same.

    Args:
        blocks (Sequence[dict]): The message's blocks, as they are now.

    Returns:
        bool: True while the message has its buttons.
    """
    return any(
        block.get("type") == "actions" and block.get("block_id") == _ACTIONS_BLOCK_ID
        for block in blocks
    )


def pause_before_showing_again(error: Exception, *, tries: int) -> float | None:
    """
    Say how long to wait before showing an answer in its message again.

    An update that got no answer from Slack may have taken the buttons away,
    and then nobody can press again. Sending the same update again changes
    nothing where it had gone through. One that Slack refused would be
    refused again.

    Args:
        error (Exception): What the last try raised.
        tries (int): How many tries there were.

    Returns:
        float | None: The seconds to wait, or None to give up.
    """
    if tries > len(_SHOW_AGAIN_PAUSES) or not may_have_gone_through(error):
        return None
    return _SHOW_AGAIN_PAUSES[max(tries, 1) - 1]


def _only_urls(questions: Sequence[Question]) -> bool:
    return all(question.url is not None for question in questions)


def with_calls_left(
    call: PausedCall, calls: Sequence[ChatCompletionMessageToolCall]
) -> PausedCall:
    """
    Have a paused call hold the calls the reply goes on with.

    Args:
        call (PausedCall): The call that paused.
        calls (Sequence[ChatCompletionMessageToolCall]): The call, and the ones
            the model made after it.

    Returns:
        PausedCall: The call, holding them all.
    """
    return replace(call, tool_calls=tuple(left.model_dump() for left in calls))


def resumed_tool_calls(resumed: Resumed | None) -> list[ChatCompletionMessageToolCall]:
    """
    List the tool calls a paused reply goes on with.

    Args:
        resumed (Resumed | None): The answer, or None for a reply that did
            not pause.

    Returns:
        list[ChatCompletionMessageToolCall]: The paused call first, then the
            ones after it; none when the reply did not pause.
    """
    if resumed is None:
        return []
    return list(resumed.tool_calls)


@dataclass(frozen=True)
class CallToRun:
    """A tool call to run, and what goes with it."""

    tool_call: ChatCompletionMessageToolCall
    # The answer it goes on with, when it paused before.
    answer: Resumed | None
    # The call and the ones after it, which wait with it if it pauses.
    left: tuple[ChatCompletionMessageToolCall, ...]


def calls_to_run(
    tool_calls: Sequence[ChatCompletionMessageToolCall], resumed: Resumed | None
) -> list[CallToRun]:
    """
    Say what goes with each tool call to run.

    Args:
        tool_calls (Sequence[ChatCompletionMessageToolCall]): The calls.
        resumed (Resumed | None): The answer, or None when none paused.

    Returns:
        list[CallToRun]: The calls. The first one is the one that paused, so
            it alone has the answer.
    """
    return [
        CallToRun(
            tool_call=call,
            answer=resumed if index == 0 else None,
            left=tuple(tool_calls[index:]),
        )
        for index, call in enumerate(tool_calls)
    ]


def turn_so_far(resumed: Resumed | None) -> list[dict]:
    """
    List the messages of a reply that came before it goes on.

    Args:
        resumed (Resumed | None): The answer, or None for a reply that did
            not pause.

    Returns:
        list[dict]: The messages; none when the reply did not pause.
    """
    return [] if resumed is None else list(resumed.turn)


def elicit_result(response: Mapping[str, object]) -> ElicitResult:
    """
    Read the answer to a question as its server takes it.

    Args:
        response (Mapping[str, object]): The `ElicitResult`, as JSON.

    Returns:
        ElicitResult: The answer; one that gives nothing ("cancel") when it
            does not read as an answer.
    """
    try:
        return ElicitResult.model_validate(response)
    except ValueError:
        return ElicitResult(action="cancel")


def resumed_inputs(
    resumed: Resumed | None,
) -> tuple[InputResponses | None, str | None]:
    """
    Read the answer a paused call goes on with as its server takes it.

    Args:
        resumed (Resumed | None): The answer, or None for a call that did
            not pause.

    Returns:
        tuple[InputResponses | None, str | None]: The answer to each question
            by its key, and the state the server gave; None for both when
            the call did not pause.
    """
    if resumed is None:
        return None, None
    responses: InputResponses = {
        key: elicit_result(response)
        for key, response in resumed.input_responses.items()
    }
    return responses, resumed.request_state


def unanswerable_text(reason: str) -> str:
    """
    Write what the model is told about a request for input nobody was asked.

    Args:
        reason (str): Why it was not asked.

    Returns:
        str: The tool result the model reads.
    """
    return (
        "The tool asked for the user's input, which Collmbo did not ask for: "
        f"{reason}. The tool did not run."
    )


def replies_between(
    replies: Sequence[dict], *, from_ts: str | None, until_ts: str
) -> list[dict]:
    """
    Keep the replies a paused reply was answering: those the model was sent.

    What came before was more than the model takes. What came after (the
    reply itself, the question, people's posts while it waited) is not part
    of the conversation it goes on with.

    Args:
        replies (Sequence[dict]): The thread's replies.
        from_ts (str | None): The ts of the first reply the model was sent;
            None when the paused reply does not say, which keeps them from
            the start.
        until_ts (str): The ts of the last reply it was answering.

    Returns:
        list[dict]: The replies from the first to the last, both included. A
            first ts that is none keeps them from the start, a last one that
            is none keeps no reply, and a reply without a ts is left out.
    """
    since = _time_of(from_ts) or Decimal(0)
    until = _time_of(until_ts)
    if until is None:
        return []
    return [
        reply
        for reply in replies
        if (time := _time_of(reply.get("ts"))) is not None and since <= time <= until
    ]


def _time_of(ts: object) -> Decimal | None:
    """Read a Slack ts as a time; None when it is not one."""
    if not isinstance(ts, str) or not re.fullmatch(r"[0-9]{1,20}(\.[0-9]+)?", ts):
        return None
    return Decimal(ts)


def paused_metadata(payload: dict) -> dict:
    """
    Build the message metadata that keeps a paused reply.

    Args:
        payload (dict): The paused reply, or the key it is kept under.

    Returns:
        dict: The `metadata` argument of chat.postMessage.
    """
    return {"event_type": ELICITATION_EVENT_TYPE, "event_payload": payload}


def read_paused_metadata(message: object) -> dict | None:
    """
    Read back what an asking message keeps.

    Args:
        message (object): The message, fetched with its metadata.

    Returns:
        dict | None: Its payload: the paused reply under "run", or its key
            under "run_key"; None for a message that keeps neither.
    """
    if not isinstance(message, Mapping):
        return None
    metadata = message.get("metadata")
    if (
        not isinstance(metadata, Mapping)
        or metadata.get("event_type") != ELICITATION_EVENT_TYPE
    ):
        return None
    payload = metadata.get("event_payload")
    if isinstance(payload, dict) and (
        isinstance(payload.get("run"), dict) or isinstance(payload.get("run_key"), str)
    ):
        return payload
    return None


def _section(text: str, *, block_id: str) -> dict:
    return {
        "type": "section",
        "block_id": block_id,
        "text": {"type": "mrkdwn", "text": _clip(text, _SECTION_TEXT_MAX)},
    }


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"
