from __future__ import annotations

from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from app.litellm_logic import ToolUse
from app.slack_stream_logic import (
    PendingAppend,
    PendingAppends,
    is_message_too_long,
    tool_chunks,
)

# --- record ------------------------------------------------------------------


def test_a_fresh_tail_owes_nothing():
    assert PendingAppends().drain() == []


def test_recorded_appends_drain_oldest_first():
    pending = PendingAppends()

    pending.record(markdown_text="first")
    pending.record(markdown_text="second")

    assert pending.drain() == [
        PendingAppend(markdown_text="first", chunks=None),
        PendingAppend(markdown_text="second", chunks=None),
    ]


def test_records_chunks_alongside_markdown():
    pending = PendingAppends()

    pending.record(markdown_text="text", chunks=[{"type": "task_update"}])

    assert pending.drain() == [
        PendingAppend(markdown_text="text", chunks=[{"type": "task_update"}])
    ]


def test_records_an_append_that_carries_neither():
    pending = PendingAppends()

    pending.record()

    assert pending.drain() == [PendingAppend(markdown_text=None, chunks=None)]


# --- clear -------------------------------------------------------------------


def test_clearing_drops_the_whole_tail():
    pending = PendingAppends()
    pending.record(markdown_text="buffered")
    pending.record(markdown_text="delivered with it")

    pending.clear()

    assert pending.drain() == []


def test_clearing_an_empty_tail_is_a_no_op():
    pending = PendingAppends()

    pending.clear()

    assert pending.drain() == []


# --- drain -------------------------------------------------------------------


def test_draining_leaves_nothing_owed():
    pending = PendingAppends()
    pending.record(markdown_text="replayed")

    pending.drain()

    assert pending.drain() == []


def test_a_drained_list_is_the_callers_own():
    pending = PendingAppends()
    pending.record(markdown_text="replayed")
    replay = pending.drain()

    pending.record(markdown_text="recorded during the replay")
    pending.clear()

    assert replay == [PendingAppend(markdown_text="replayed", chunks=None)]


# --- is_message_too_long ------------------------------------------------------


def _stream_error(data: dict) -> SlackApiError:
    response = AsyncSlackResponse(
        client=AsyncWebClient(),
        http_verb="POST",
        api_url="https://slack.com/api/chat.appendStream",
        req_args={},
        data=data,
        headers={},
        status_code=200,
    )
    return SlackApiError("The request to the Slack API failed.", response)


def test_a_full_message_is_recognized():
    assert is_message_too_long(_stream_error({"ok": False, "error": "msg_too_long"}))


def test_another_api_error_is_not_a_full_message():
    assert not is_message_too_long(_stream_error({"ok": False, "error": "ratelimited"}))
    assert not is_message_too_long(_stream_error({"ok": False, "error": 42}))


def test_an_error_without_a_response_is_not_a_full_message():
    assert not is_message_too_long(SlackApiError("connection dropped", None))


# --- tool_chunks --------------------------------------------------------------


def test_a_tool_call_shows_under_the_plan_title_keyed_by_its_id():
    for status in ["in_progress", "complete", "error"]:
        assert tool_chunks(ToolUse(tool_use_id="call_1", name="search"), status) == [
            {"type": "plan_update", "title": "Tool calls"},
            {
                "type": "task_update",
                "id": "call_1",
                "title": "Using search",
                "status": status,
            },
        ]


def test_a_long_tool_name_is_cut_to_the_title_limit():
    for length in [249, 250, 251, 400]:
        chunks = tool_chunks(ToolUse(tool_use_id="c", name="n" * length), "complete")
        title = chunks[1]["title"]
        assert title == ("Using " + "n" * length)[:256]
        assert len(title) == min(256, 6 + length)
