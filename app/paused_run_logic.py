"""
Pure logic for keeping a reply that waits for someone's answer, and for going
on with it.

What is kept is a JSON object (the run): where the reply goes, who it is for,
which part of the conversation it answers, its messages so far, and what the
server asked. `paused_run_service` says where it is kept.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass

from cobito import (
    METADATA_MAX_BYTES,
    NotARequestError,
    QueuedRequest,
    add_request,
    metadata_bytes,
    parse_queued_request,
)
from litellm.types.utils import ChatCompletionMessageToolCall

from app.elicitation_logic import (
    Paused,
    PausedCall,
    Question,
    Resumed,
    awaits_answer,
    paused_metadata,
    question_text,
    read_paused_metadata,
    read_questions,
    replies_between,
)
from app.litellm_logic import without_thinking


def ts_of(reply: dict, *, waiting_ts: str) -> str:
    """
    Tell the ts of a reply of the conversation.

    Args:
        reply (dict): The reply. A post outside a thread is read as a reply of
            its own without a ts; it is the waiting post.
        waiting_ts (str): The ts of the post being answered.

    Returns:
        str: The reply's ts.
    """
    ts = reply.get("ts")
    return ts if isinstance(ts, str) else waiting_ts


@dataclass(frozen=True)
class PausedRun:
    """A paused reply, read back."""

    channel: str
    thread_ts: str
    # Who the reply is for; None for nobody.
    user_id: str | None
    # The first reply the model was sent; None when the run does not say.
    from_ts: str | None
    # The last reply being answered.
    until_ts: str
    # The request from outside Slack the reply answers, if any.
    request: QueuedRequest | None
    # The reply's messages so far.
    turn: tuple[dict, ...]
    # The paused call first, then the ones after it.
    tool_calls: tuple[ChatCompletionMessageToolCall, ...]
    # What the server asked, in its order, and the state it gave.
    questions: tuple[Question, ...]
    request_state: str | None


class UnreadableRunError(ValueError):
    """What was kept does not read as a paused reply."""


def build_paused_run(
    call: PausedCall,
    *,
    channel: str,
    thread_ts: str,
    user_id: str | None,
    waiting_ts: str,
    read: Sequence[dict],
    sent: Sequence[dict],
    request: QueuedRequest | None,
    turn: list[dict],
) -> dict:
    """
    Build what is kept of a paused reply.

    Args:
        call (PausedCall): The call that paused it.
        channel (str): The channel the reply is in.
        thread_ts (str): The thread the reply is in.
        user_id (str | None): Who the reply is for; None for nobody.
        waiting_ts (str): The ts of the post being answered.
        read (Sequence[dict]): The replies of the conversation.
        sent (Sequence[dict]): The replies the model was sent. The reply goes
            on with these, not with what was left out for the model to take
            it.
        request (QueuedRequest | None): The request from outside Slack the
            reply answers, if any.
        turn (list[dict]): The reply's messages so far.

    Returns:
        dict: The run, as JSON.
    """
    return {
        "channel": channel,
        "thread_ts": thread_ts,
        "user_id": user_id,
        "from_ts": ts_of(sent[0], waiting_ts=waiting_ts) if sent else None,
        "until_ts": ts_of(read[-1], waiting_ts=waiting_ts) if read else waiting_ts,
        "request": None if request is None else asdict(request),
        "turn": without_thinking(turn),
        "tool_calls": list(call.tool_calls),
        "server": call.server_name,
        "result": call.result,
    }


def metadata_holding(run: dict) -> dict | None:
    """
    Keep a paused reply in the asking message itself, if it fits there.

    Args:
        run (dict): The paused reply, as JSON.

    Returns:
        dict | None: The message's metadata, or None when the run is more than
            Slack takes, or no JSON.
    """
    metadata = paused_metadata({"run": run})
    size = metadata_bytes(metadata)
    return metadata if isinstance(size, int) and size <= METADATA_MAX_BYTES else None


@dataclass(frozen=True)
class KeepInBucket:
    """That a paused reply is to be kept in S3."""

    bucket: str


def place_to_keep(run: dict, *, bucket: str | None) -> dict | KeepInBucket | None:
    """
    Choose where a paused reply is kept: in the asking message if it fits.

    Args:
        run (dict): The paused reply, as JSON.
        bucket (str | None): The bucket for those that do not fit, if one is set.

    Returns:
        dict | KeepInBucket | None: The message's metadata with the reply in it;
            the bucket to keep it in; or None when there is no place for it.
    """
    metadata = metadata_holding(run)
    if metadata is not None:
        return metadata
    return None if bucket is None else KeepInBucket(bucket)


def metadata_pointing_to(key: str) -> dict:
    """
    Say in the asking message where its paused reply is kept.

    Args:
        key (str): The key in the bucket.

    Returns:
        dict: The message's metadata.
    """
    return paused_metadata({"run_key": key})


def build_question(call: PausedCall, *, metadata: dict) -> Paused:
    """
    Build the message that asks what a call stopped for.

    Args:
        call (PausedCall): The call.
        metadata (dict): The metadata that keeps the reply, or says where.

    Returns:
        Paused: The message.
    """
    return Paused(
        blocks=call.blocks,
        text=question_text(call.server_name, call.questions),
        metadata=metadata,
    )


@dataclass(frozen=True)
class PressedQuestion:
    """An asking message that still waits for its answer."""

    text: str
    blocks: list[dict]
    # The paused reply, or the key it is kept under.
    payload: dict


@dataclass(frozen=True)
class IgnoredPress:
    """A press that answers nothing."""

    reason: str
    # The logging level the reason is worth.
    level: int


def messages_in(data: object) -> list[dict]:
    """
    List the messages of what Slack answered.

    Args:
        data (object): The answer's body.

    Returns:
        list[dict]: The messages, in order; empty when it holds none.
    """
    messages = data.get("messages") if isinstance(data, Mapping) else None
    if not isinstance(messages, list):
        return []
    return [message for message in messages if isinstance(message, dict)]


def read_pressed_question(
    messages: Sequence[dict], *, message_ts: str
) -> PressedQuestion | IgnoredPress:
    """
    Read the message whose button was pressed as the question it asks.

    Args:
        messages (Sequence[dict]): What Slack gives for the message's ts.
        message_ts (str): The message's ts.

    Returns:
        PressedQuestion | IgnoredPress: The question, or why there is none to
            answer.
    """
    message = next((m for m in messages if m.get("ts") == message_ts), None)
    payload = read_paused_metadata(message)
    if message is None or payload is None:
        return IgnoredPress(
            "Pressed a question that keeps no paused reply", logging.WARNING
        )
    blocks = message.get("blocks")
    blocks = blocks if isinstance(blocks, list) else []
    blocks = [block for block in blocks if isinstance(block, dict)]
    if not awaits_answer(blocks):
        return IgnoredPress(
            "Pressed a question that was answered already", logging.INFO
        )
    text = message.get("text")
    return PressedQuestion(
        text=text if isinstance(text, str) else "", blocks=blocks, payload=payload
    )


def read_tool_call(kept: object) -> ChatCompletionMessageToolCall | None:
    """
    Read back a tool call.

    Args:
        kept (object): The call, as JSON.

    Returns:
        ChatCompletionMessageToolCall | None: The call; None when what is kept
            is no call that can be answered.
    """
    function = kept.get("function") if isinstance(kept, dict) else None
    if (
        not isinstance(kept, dict)
        or not isinstance(function, dict)
        or not isinstance(kept.get("id"), str)
        or not isinstance(function.get("arguments"), str)
    ):
        return None
    try:
        return ChatCompletionMessageToolCall(**kept)
    except TypeError, ValueError:
        return None


def read_request(kept: object) -> QueuedRequest | NotARequestError | None:
    """
    Read back the request from outside Slack a paused reply answers.

    Args:
        kept (object): The request, as JSON; None when the reply answers a
            post.

    Returns:
        QueuedRequest | NotARequestError | None: The request, or None when
            there is none; or the error, returned rather than raised, when
            what is kept is no request.
    """
    if kept is None:
        return None
    try:
        text = json.dumps(kept)
    except TypeError, ValueError, RecursionError:
        return NotARequestError("What is kept is no JSON value")
    return parse_queued_request(text)


def read_run(kept: object) -> PausedRun | UnreadableRunError:
    """
    Read back a paused reply.

    Args:
        kept (object): What `build_paused_run` built, back from JSON. One
            paused by a version that did not keep "from_ts" has none.

    Returns:
        PausedRun | UnreadableRunError: The reply; or the error, returned
            rather than raised, that says what of it cannot be read.
    """
    if not isinstance(kept, dict):
        return UnreadableRunError("The paused reply is no JSON object")
    channel, thread_ts = kept.get("channel"), kept.get("thread_ts")
    until_ts = kept.get("until_ts")
    if not (
        isinstance(channel, str)
        and isinstance(thread_ts, str)
        and isinstance(until_ts, str)
    ):
        return UnreadableRunError("The paused reply does not say where it goes on")
    request = read_request(kept.get("request"))
    if isinstance(request, NotARequestError):
        return UnreadableRunError(f"The paused reply's request: {request}")
    turn, calls = kept.get("turn"), kept.get("tool_calls")
    if not isinstance(turn, list) or not all(isinstance(m, dict) for m in turn):
        return UnreadableRunError("The paused reply's messages are no list of objects")
    calls = calls if isinstance(calls, list) else []
    tool_calls = [read_tool_call(call) for call in calls]
    readable = tuple(call for call in tool_calls if call is not None)
    if not readable or len(readable) < len(tool_calls):
        return UnreadableRunError("The paused reply has no tool calls to go on with")
    result = kept.get("result")
    result = result if isinstance(result, dict) else {}
    questions = read_questions(result.get("inputRequests"))
    if isinstance(questions, str):
        return UnreadableRunError(f"The paused reply's question: {questions}")
    user_id, from_ts = kept.get("user_id"), kept.get("from_ts")
    request_state = result.get("requestState")
    return PausedRun(
        channel=channel,
        thread_ts=thread_ts,
        user_id=user_id if isinstance(user_id, str) else None,
        from_ts=from_ts if isinstance(from_ts, str) else None,
        until_ts=until_ts,
        request=request,
        turn=tuple(turn),
        tool_calls=readable,
        questions=tuple(questions),
        request_state=request_state if isinstance(request_state, str) else None,
    )


def conversation_of(
    run: PausedRun, replies: list[dict], *, bot_user_id: str | None
) -> list[dict]:
    """
    Cut a thread down to the conversation a paused reply was answering.

    Args:
        run (PausedRun): The paused reply.
        replies (list[dict]): The thread's replies, as they are now.
        bot_user_id (str | None): Collmbo's own user ID.

    Returns:
        list[dict]: The replies, ending on the request when the reply answers
            one from outside Slack.
    """
    kept = replies_between(replies, from_ts=run.from_ts, until_ts=run.until_ts)
    if run.request is None:
        return kept
    return add_request(kept, run.request, bot_user_id=bot_user_id)


def resume(run: PausedRun, responses: dict[str, dict]) -> Resumed:
    """
    Put an answer to the calls a paused reply goes on with.

    Args:
        run (PausedRun): The paused reply.
        responses (dict[str, dict]): The answer to each question by its key.

    Returns:
        Resumed: The answer the reply goes on with.
    """
    return Resumed(
        tool_calls=run.tool_calls,
        turn=list(run.turn),
        input_responses=responses,
        request_state=run.request_state,
    )


@dataclass(frozen=True)
class RunInBucket:
    """Where a paused reply is kept in S3."""

    bucket: str
    key: str


def find_run(
    payload: dict, *, bucket: str | None
) -> PausedRun | RunInBucket | UnreadableRunError:
    """
    Find the paused reply an asking message is about.

    Args:
        payload (dict): What the message's metadata keeps.
        bucket (str | None): The bucket paused replies are kept in, if any.

    Returns:
        PausedRun | RunInBucket | UnreadableRunError: The paused reply, or
            where it is; or the error, returned rather than raised, when it
            cannot be read or got at.
    """
    if "run" in payload:
        return read_run(payload["run"])
    key = payload.get("run_key")
    if not isinstance(key, str):
        return UnreadableRunError("The message keeps no paused reply")
    if bucket is None:
        return UnreadableRunError(
            f"The paused reply is in a bucket, as {key}, and PAUSED_RUN_BUCKET is "
            "not set"
        )
    return RunInBucket(bucket, key)
