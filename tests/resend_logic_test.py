from __future__ import annotations

import math
from copy import deepcopy
from itertools import product

import pytest

from app.resend_logic import (
    HISTORY_EVENT_TYPE,
    apply_history_cut,
    drop_older_turns,
    history_cut_metadata,
)

BOT = "UCOLLMBO01"
PERSON = "UPERSON001"


def _reply(ts: str, user: str = PERSON, **extra) -> dict:
    return {"ts": ts, "user": user, "text": ts, **extra}


def _ts(replies: list[dict] | None) -> list[str] | None:
    return None if replies is None else [reply["ts"] for reply in replies]


# --- history_cut_metadata / apply_history_cut ---------------------------------


def test_the_cut_is_recorded_as_message_metadata():
    assert history_cut_metadata("1795.000002") == {
        "event_type": "collmbo_history",
        "event_payload": {"oldest_ts": "1795.000002"},
    }


def test_a_thread_never_cut_is_kept_whole():
    replies = [_reply("1.1"), _reply("2.1", BOT), _reply("3.1")]

    assert apply_history_cut(replies, bot_user_id=BOT) == replies


def test_the_newest_recorded_cut_decides():
    replies = [
        _reply("1.000001"),
        _reply("2.000001", BOT, metadata=history_cut_metadata("1.000001")),
        _reply("3.000001"),
        _reply("4.000001", BOT, metadata=history_cut_metadata("3.000001")),
        _reply("5.000001"),
        # A later reply of Collmbo's that did not cut keeps the cut before it.
        _reply("6.000001", BOT),
        _reply("7.000001"),
    ]
    original = deepcopy(replies)

    assert _ts(apply_history_cut(replies, bot_user_id=BOT)) == [
        "3.000001",
        "4.000001",
        "5.000001",
        "6.000001",
        "7.000001",
    ]
    assert replies == original


def test_timestamps_are_compared_as_numbers():
    # As text, "10.5" sorts before "9.5"; as a time it comes after.
    replies = [
        _reply("9.500000"),
        _reply("10.500000"),
        _reply("11.000000", BOT, metadata=history_cut_metadata("10.5")),
    ]

    assert _ts(apply_history_cut(replies, bot_user_id=BOT)) == [
        "10.500000",
        "11.000000",
    ]


@pytest.mark.parametrize(
    "reply",
    [
        # Someone else's message carrying the same event is not Collmbo's cut.
        _reply("2.1", PERSON, metadata=history_cut_metadata("2.0")),
        _reply("2.1", BOT, metadata={"event_type": "other", "event_payload": {}}),
        _reply("2.1", BOT, metadata={"event_type": HISTORY_EVENT_TYPE}),
        _reply("2.1", BOT, metadata=history_cut_metadata("not-a-ts")),
        _reply("2.1", BOT, metadata=history_cut_metadata("")),
        _reply("2.1", BOT, metadata="not a dict"),
    ],
)
def test_metadata_that_is_not_a_cut_is_ignored(reply):
    replies = [_reply("1.1"), reply, _reply("3.1")]

    assert apply_history_cut(replies, bot_user_id=BOT) == replies


def test_without_a_bot_id_no_cut_is_read():
    replies = [
        _reply("1.1"),
        _reply("2.1", BOT, metadata=history_cut_metadata("2.1")),
    ]

    assert apply_history_cut(replies, bot_user_id=None) == replies


# --- drop_older_turns ---------------------------------------------------------


def _thread(turns: int, answers: tuple[int, ...] | None = None) -> list[dict]:
    """A thread of `turns` turns, each a question and `answers[i]` replies."""
    replies = []
    for i in range(turns):
        replies.append(_reply(f"{i}.1"))
        for j in range(answers[i] if answers else 1):
            replies.append(_reply(f"{i}.{j + 2}", BOT))
    return replies


@pytest.mark.parametrize(
    "turns, attempt, kept_turns",
    [
        # A tenth of the older turns, at least one, then twice as many.
        (2, 1, 1),
        (2, 2, None),
        (11, 1, 10),
        (11, 2, 9),
        (11, 3, 7),
        (11, 4, 3),
        (11, 5, 1),
        (11, 6, None),
        (101, 1, 91),
        (101, 2, 81),
        (101, 3, 61),
        (101, 4, 21),
        (101, 5, 1),
        (1, 1, None),
    ],
)
def test_drop_older_turns(turns, attempt, kept_turns):
    replies = _thread(turns)
    original = deepcopy(replies)

    result = drop_older_turns(replies, bot_user_id=BOT, attempt=attempt)

    assert replies == original
    if kept_turns is None:
        assert result is None
    else:
        assert result == replies[len(replies) - 2 * kept_turns :]


def test_dropping_keeps_whole_turns_and_ends_at_the_newest_one():
    for count in range(1, 7):
        for answers in product((0, 1, 2), repeat=count):
            for leading in (0, 1):
                head = [_reply(f"0.{k}", BOT) for k in range(1, leading + 1)]
                replies = head + _thread(count, answers)
                older = count - 1 + leading
                newest = replies[len(replies) - 1 - answers[-1] :]
                for attempt in range(1, 8):
                    result = drop_older_turns(replies, bot_user_id=BOT, attempt=attempt)
                    if attempt == 1 and older == 0:
                        assert result is None
                    if result is None:
                        continue
                    share = 0.1 * 2 ** (attempt - 1)
                    dropped = min(older, max(1, math.ceil(older * share)))
                    # A suffix of the thread, opening on someone's question,
                    # with the newest turn whole and the dropped share gone.
                    assert result == replies[len(replies) - len(result) :]
                    assert result[0]["user"] == PERSON
                    assert result[-len(newest) :] == newest
                    kept_turns = sum(reply["user"] == PERSON for reply in result)
                    assert kept_turns == count - (
                        dropped - leading if leading else dropped
                    )


def test_the_tries_end_once_only_the_newest_turn_is_left():
    replies = _thread(37)
    kept = [
        len(result)
        for attempt in range(1, 20)
        if (result := drop_older_turns(replies, bot_user_id=BOT, attempt=attempt))
        is not None
    ]

    assert kept == sorted(kept, reverse=True)
    assert kept[-1] == 2
    assert len(kept) < 8
