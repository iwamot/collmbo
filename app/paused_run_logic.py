"""
Pure logic for keeping a reply that waits for someone's answer, and for going
on with it.

What is kept is a JSON object (the run): where the reply goes, who it is for,
which part of the conversation it answers, its messages so far, and what the
server asked. `paused_run_service` says where it is kept.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import cast

from cobito import METADATA_MAX_BYTES, QueuedRequest, add_request, metadata_bytes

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
    return reply.get("ts", waiting_ts)


def build_paused_run(
    call: PausedCall,
    *,
    channel: str,
    thread_ts: str,
    user_id: str | None,
    from_ts: str,
    until_ts: str,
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
        from_ts (str): The ts of the first reply the model was sent.
        until_ts (str): The ts of the last reply of the conversation.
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
        "from_ts": from_ts,
        "until_ts": until_ts,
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
            Slack takes.
    """
    metadata = paused_metadata({"run": run})
    return metadata if metadata_bytes(metadata) <= METADATA_MAX_BYTES else None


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
    if not awaits_answer(message["blocks"]):
        return IgnoredPress(
            "Pressed a question that was answered already", logging.INFO
        )
    return PressedQuestion(
        text=message.get("text", ""), blocks=message["blocks"], payload=payload
    )


def questions_of(run: dict) -> list[Question]:
    """
    Read what a paused reply waits for.

    Args:
        run (dict): The paused reply. Only questions that could be read were
            asked and kept.

    Returns:
        list[Question]: The questions, in the server's order.
    """
    return cast("list[Question]", read_questions(run["result"]["inputRequests"]))


def request_of(run: dict) -> QueuedRequest | None:
    """
    Read the request from outside Slack a paused reply answers.

    Args:
        run (dict): The paused reply.

    Returns:
        QueuedRequest | None: The request, or None when it answers a post.
    """
    request = run.get("request")
    return None if request is None else QueuedRequest(**request)


def conversation_of(
    run: dict, replies: list[dict], *, bot_user_id: str | None
) -> list[dict]:
    """
    Cut a thread down to the conversation a paused reply was answering.

    Args:
        run (dict): The paused reply. One paused by a version that did not
            keep "from_ts" has none.
        replies (list[dict]): The thread's replies, as they are now.
        bot_user_id (str | None): Collmbo's own user ID.

    Returns:
        list[dict]: The replies, ending on the request when the reply answers
            one from outside Slack.
    """
    kept = replies_between(
        replies, from_ts=run.get("from_ts"), until_ts=run["until_ts"]
    )
    request = request_of(run)
    if request is None:
        return kept
    return add_request(kept, request, bot_user_id=bot_user_id)


def resume(run: dict, responses: dict[str, dict]) -> Resumed:
    """
    Put an answer to the calls a paused reply goes on with.

    Args:
        run (dict): The paused reply.
        responses (dict[str, dict]): The answer to each question by its key.

    Returns:
        Resumed: The answer the reply goes on with.
    """
    return Resumed(
        tool_calls=tuple(run["tool_calls"]),
        input_responses=responses,
        request_state=run["result"].get("requestState"),
    )


@dataclass(frozen=True)
class RunInBucket:
    """The key a paused reply is kept under in the bucket."""

    key: str


def find_run(payload: dict) -> dict | RunInBucket:
    """
    Find the paused reply an asking message is about.

    Args:
        payload (dict): What the message's metadata keeps.

    Returns:
        dict | RunInBucket: The paused reply, or where it is.
    """
    if "run" in payload:
        return payload["run"]
    return RunInBucket(payload["run_key"])
