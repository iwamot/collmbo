"""Pure logic for resending a conversation the agent could not take.

A reply that fails before anything of it streams may have been handed more
than the model takes, and the part of Collmbo that built the conversation is
the one to make it smaller. It sends the same conversation once more first,
so that a passing failure costs nothing, and then drops the oldest turns: about a
tenth of them, then twice as many on each try, so a conversation that only
just overflows keeps nearly all of it and one far too long still fits in a
few tries. What fitted is recorded on the reply, in its message metadata,
and the next turn starts from there instead of overflowing again. Nothing of
this is shown in the thread.

A turn opens with a reply from someone other than Collmbo and holds Collmbo's
replies to it, so a question is never kept without its answer or the other
way round. Replies before the first such reply count as a turn of their own.
"""

from __future__ import annotations

import math

# The message metadata event Collmbo records where a conversation was cut.
HISTORY_EVENT_TYPE = "collmbo_history"

# The share of the older turns the first dropping try drops; each later try
# drops twice as many.
FIRST_DROP_SHARE = 0.1


def history_cut_metadata(oldest_ts: str) -> dict:
    """
    Build the message metadata recording where a conversation was cut.

    Args:
        oldest_ts (str): The timestamp of the oldest reply that was kept.

    Returns:
        dict: The metadata for chat.stopStream.
    """
    return {"event_type": HISTORY_EVENT_TYPE, "event_payload": {"oldest_ts": oldest_ts}}


def apply_history_cut(replies: list[dict], *, bot_user_id: str | None) -> list[dict]:
    """
    Keep the replies from where Collmbo last cut this conversation.

    The newest of Collmbo's replies that records a cut decides: everything
    older than the reply it names is left out. A conversation never cut is
    returned whole.

    Args:
        replies (list[dict]): Slack replies in chronological order, read with
            their metadata.
        bot_user_id (str | None): The bot's own user ID.

    Returns:
        list[dict]: The replies from the recorded cut onwards.
    """
    oldest = _latest_cut(replies, bot_user_id)
    if oldest is None:
        return replies
    return [
        reply
        for reply in replies
        if isinstance(reply.get("ts"), str) and _ts_key(reply["ts"]) >= oldest
    ]


def _latest_cut(replies: list[dict], bot_user_id: str | None) -> tuple[int, int] | None:
    """Find the cut the newest of Collmbo's replies records, if any does."""
    for reply in reversed(replies):
        if bot_user_id is None or reply.get("user") != bot_user_id:
            continue
        metadata = reply.get("metadata")
        if not isinstance(metadata, dict):
            continue
        if metadata.get("event_type") != HISTORY_EVENT_TYPE:
            continue
        payload = metadata.get("event_payload")
        oldest = payload.get("oldest_ts") if isinstance(payload, dict) else None
        if isinstance(oldest, str) and _is_ts(oldest):
            return _ts_key(oldest)
    return None


def _is_ts(value: str) -> bool:
    """Tell whether a string has the shape of a Slack timestamp."""
    seconds, dot, fraction = value.partition(".")
    return seconds.isdigit() and (not dot or fraction.isdigit())


def _ts_key(ts: str) -> tuple[int, int]:
    """Order Slack timestamps as numbers rather than as text."""
    seconds, _, fraction = ts.partition(".")
    return int(seconds), int(fraction.ljust(6, "0")[:6]) if fraction else 0


def drop_older_turns(
    replies: list[dict], *, bot_user_id: str | None, attempt: int
) -> list[dict] | None:
    """
    Drop the oldest turns of a conversation for one dropping try.

    The newest turn is always kept. Of the turns before it, the first try
    drops a tenth (at least one), and each later try twice as many as the
    one before, counted against the whole conversation rather than what the
    previous try kept.

    Args:
        replies (list[dict]): Slack replies in chronological order.
        bot_user_id (str | None): The bot's own user ID.
        attempt (int): Which dropping try this is, from 1.

    Returns:
        list[dict] | None: The newer replies, or None when the previous try
            already left only the newest turn, so there is nothing more to
            drop.
    """
    turns = _turns(replies, bot_user_id)
    older = len(turns) - 1
    previous = 0 if attempt == 1 else _dropped(older, attempt - 1)
    if previous >= older:
        return None
    kept = turns[_dropped(older, attempt) :]
    return [reply for turn in kept for reply in turn]


def _dropped(older: int, attempt: int) -> int:
    """How many of the older turns a dropping try drops."""
    share = FIRST_DROP_SHARE * 2 ** (attempt - 1)
    return min(older, max(1, math.ceil(older * share)))


def _turns(replies: list[dict], bot_user_id: str | None) -> list[list[dict]]:
    """Group replies into turns, each opening with a reply not from Collmbo."""
    turns: list[list[dict]] = []
    for reply in replies:
        from_bot = bot_user_id is not None and reply.get("user") == bot_user_id
        if not from_bot or not turns:
            turns.append([])
        turns[-1].append(reply)
    return turns
