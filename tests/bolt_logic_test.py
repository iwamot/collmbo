import logging

import litellm
import pytest
from litellm.exceptions import MidStreamFallbackError
from slack_bolt import BoltContext
from slack_bolt.authorization import AuthorizeResult

from app.bolt_logic import (
    Bot,
    Post,
    ReplyFailure,
    acting_user,
    bot_of,
    is_asked_directly,
    is_to_be_answered,
    read_bot,
    read_post,
    read_reply_failure,
    should_skip_event,
    why_to_skip,
)
from app.tools_logic import UserFacingError

EVENT = {"type": "event_callback", "event": {"type": "message"}}
EDIT = {"type": "message", "subtype": "message_changed"}
XOXB = "xoxb-1"
FAILED = ":warning: Failed to reply. Please check the app logs."
TIMED_OUT = (
    ":warning: Nothing came back for too long, so this reply was ended. "
    "It may just be slow — please ask again."
)
TIMEOUT = litellm.Timeout("s-1", model="m", llm_provider="openai")


@pytest.mark.parametrize(
    ("body", "payload", "expected"),
    [
        (EVENT, {"type": "message", "subtype": "message_changed"}, True),
        (EVENT, {"type": "message", "subtype": "message_deleted"}, True),
        (EVENT, {"type": "message", "subtype": "message_replied"}, False),
        (EVENT, {"type": "message", "subtype": "bot_message"}, False),
        (EVENT, {"type": "message", "subtype": "file_share"}, False),
        (EVENT, {"type": "message"}, False),
        (EVENT, {"type": "app_mention", "subtype": "message_changed"}, False),
        (EVENT, {"type": "reaction_added"}, False),
        (EVENT, {"subtype": "message_changed"}, False),
        (EVENT, {}, False),
        # What is no delivery of an event.
        ({"type": "event_callback", "event": {}}, EDIT, False),
        ({"type": "event_callback"}, EDIT, False),
        ({"type": "block_actions", "event": {"type": "message"}}, EDIT, False),
        ({}, EDIT, False),
        (None, EDIT, False),
    ],
)
def test_should_skip_event(body: dict, payload: dict, expected: bool):
    assert should_skip_event(body, payload) is expected


@pytest.mark.parametrize(
    ("headers", "payload", "expected"),
    [
        ({}, {"type": "message"}, None),
        ({}, {"type": "message", "subtype": "file_share"}, None),
        (
            {},
            {"type": "message", "subtype": "message_changed"},
            "message event (subtype: message_changed)",
        ),
        (
            {},
            {"type": "message", "subtype": "message_deleted"},
            "message event (subtype: message_deleted)",
        ),
        # Over Socket Mode the header is there, as 0, on the first delivery.
        ({"x-slack-retry-num": ["0"]}, {"type": "message"}, None),
        (
            {"x-slack-retry-num": ["0"]},
            {"type": "message", "subtype": "message_changed"},
            "message event (subtype: message_changed)",
        ),
        ({"x-slack-retry-num": ["1"]}, {"type": "message"}, "retried delivery"),
        ({"x-slack-retry-num": ["3"]}, {"type": "message"}, "retried delivery"),
        (
            {"x-slack-retry-num": ["1"]},
            {"type": "message", "subtype": "message_changed"},
            "retried delivery",
        ),
    ],
)
def test_why_to_skip(
    headers: dict[str, list[str]], payload: dict, expected: str | None
):
    assert why_to_skip(headers, EVENT, payload) == expected


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            UserFacingError("Please sign in again."),
            ReplyFailure("Please sign in again.", "Failed to reply", logging.ERROR),
        ),
        (UserFacingError(""), ReplyFailure("", "Failed to reply", logging.ERROR)),
        # What any other error says stays in the log.
        (RuntimeError("s-1"), ReplyFailure(FAILED, "Failed to reply", logging.ERROR)),
        (ValueError("s-1"), ReplyFailure(FAILED, "Failed to reply", logging.ERROR)),
        (TimeoutError("s-1"), ReplyFailure(FAILED, "Failed to reply", logging.ERROR)),
        # A model that went quiet is no fault of Collmbo's.
        (TIMEOUT, ReplyFailure(TIMED_OUT, "The model went quiet", logging.WARNING)),
        (
            MidStreamFallbackError(
                "s-1", model="m", llm_provider="openai", original_exception=TIMEOUT
            ),
            ReplyFailure(TIMED_OUT, "The model went quiet", logging.WARNING),
        ),
        (
            MidStreamFallbackError(
                "s-1",
                model="m",
                llm_provider="openai",
                original_exception=RuntimeError("s-1"),
            ),
            ReplyFailure(FAILED, "Failed to reply", logging.ERROR),
        ),
    ],
)
def test_read_reply_failure(error: Exception, expected: ReplyFailure):
    assert read_reply_failure(error) == expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"text": "<@U0BOT0001> hi", "channel_type": "channel"}, True),
        ({"text": "thanks, <@U0BOT0001>", "channel_type": "group"}, True),
        (
            {
                "text": "<@U0BOT0001> hi",
                "channel_type": "channel",
                "thread_ts": "1700000000.000100",
            },
            True,
        ),
        # Someone else, a longer ID, a name typed out, and nobody.
        ({"text": "<@U0AAA0001> lunch?", "channel_type": "channel"}, False),
        ({"text": "<@U0BOT00012> lunch?", "channel_type": "channel"}, False),
        ({"text": "@collmbo lunch?", "channel_type": "channel"}, False),
        ({"text": "U0BOT0001", "channel_type": "channel"}, False),
        ({"text": "", "channel_type": "channel"}, False),
        # A DM needs no mention; a group DM does.
        ({"text": "lunch?", "channel_type": "im"}, True),
        ({"text": "", "channel_type": "im"}, True),
        ({"text": "<@U0AAA0001> lunch?", "channel_type": "im"}, True),
        ({"text": "lunch?", "channel_type": "mpim"}, False),
        ({"text": "<@U0BOT0001> hi", "channel_type": "mpim"}, True),
    ],
)
def test_is_asked_directly(payload: dict, expected: bool):
    assert is_asked_directly(payload, bot_user_id="U0BOT0001") is expected


@pytest.mark.parametrize(
    ("context", "expected"),
    [
        (BoltContext(actor_user_id="U_ACTOR", user_id="U_USER"), "U_ACTOR"),
        (BoltContext(actor_user_id="U_ACTOR", user_id=None), "U_ACTOR"),
        (BoltContext(actor_user_id=None, user_id="U_USER"), "U_USER"),
        (BoltContext(actor_user_id="", user_id="U_USER"), "U_USER"),
        (BoltContext(actor_user_id=None, user_id=None), None),
        (BoltContext(actor_user_id="", user_id=""), None),
        (BoltContext(), None),
    ],
)
def test_acting_user(context: BoltContext, expected: str | None):
    assert acting_user(context) == expected


@pytest.mark.parametrize(
    ("payload", "user_id", "expected"),
    [
        # A post outside a thread starts one.
        ({"channel": "C1", "ts": "2.0"}, "U1", Post("C1", "2.0", "2.0", "U1")),
        (
            {"channel": "C1", "ts": "2.0", "thread_ts": "1.0"},
            "U1",
            Post("C1", "2.0", "1.0", "U1"),
        ),
        # Nobody made it.
        ({"channel": "C1", "ts": "2.0"}, None, None),
        ({"channel": "C1", "ts": "2.0", "thread_ts": "1.0"}, None, None),
        # It does not say where it was made.
        ({"ts": "2.0"}, "U1", None),
        ({"channel": "C1"}, "U1", None),
        ({"channel": "C1", "thread_ts": "1.0"}, "U1", None),
        ({"channel": None, "ts": "2.0"}, "U1", None),
        ({"channel": 1, "ts": "2.0"}, "U1", None),
        ({"channel": ["C1"], "ts": "2.0"}, "U1", None),
        ({"channel": {}, "ts": "2.0"}, "U1", None),
        ({"channel": "C1", "ts": None}, "U1", None),
        ({"channel": "C1", "ts": 2.0, "thread_ts": "1.0"}, "U1", None),
        ({"channel": "C1", "ts": []}, "U1", None),
    ],
)
def test_read_post(payload: dict, user_id: str | None, expected: Post | None):
    assert read_post(payload, user_id=user_id) == expected


def _authorized(
    *,
    bot_user_id: str | None = "UBOT",
    bot_token: str | None = XOXB,
    bot_scopes: list[str] | None = None,
) -> AuthorizeResult:
    return AuthorizeResult(
        enterprise_id=None,
        team_id="T1",
        bot_user_id=bot_user_id,
        bot_token=bot_token,
        bot_scopes=bot_scopes,
    )


@pytest.mark.parametrize(
    ("authorized", "expected"),
    [
        (
            _authorized(bot_scopes=["files:read", "chat:write"]),
            Bot("UBOT", XOXB, ["files:read", "chat:write"]),
        ),
        (_authorized(bot_scopes=[]), Bot("UBOT", XOXB, [])),
        # Slack does not say what the token may do.
        (_authorized(bot_scopes=None), Bot("UBOT", XOXB, None)),
    ],
)
def test_read_bot(authorized: AuthorizeResult, expected: Bot):
    assert read_bot(authorized) == expected


@pytest.mark.parametrize(
    "authorized",
    [
        None,
        _authorized(bot_token=None),
        _authorized(bot_token=""),
        _authorized(bot_user_id=None),
        _authorized(bot_user_id=""),
    ],
)
def test_read_bot_without_a_bot_or_its_token(authorized: AuthorizeResult | None):
    refused = read_bot(authorized)

    assert isinstance(refused, ValueError)
    assert str(refused) == "Slack did not say which bot Collmbo is"


@pytest.mark.parametrize(
    ("bot", "expected"),
    [
        # Without its token.
        (
            Bot("UBOT", XOXB, ["files:read"]),
            "Bot(user_id='UBOT', scopes=['files:read'])",
        )
    ],
)
def test_the_repr_of_a_bot(bot: Bot, expected: str):
    assert repr(bot) == expected


@pytest.mark.parametrize(
    ("context", "expected"),
    [
        (
            BoltContext(authorize_result=_authorized(bot_scopes=["files:read"])),
            Bot("UBOT", XOXB, ["files:read"]),
        )
    ],
)
def test_bot_of(context: BoltContext, expected: Bot):
    assert bot_of(context) == expected


@pytest.mark.parametrize(
    "context", [BoltContext(), BoltContext(authorize_result=_authorized(bot_token=""))]
)
def test_bot_of_a_context_without_a_bot(context: BoltContext):
    refused = bot_of(context)

    assert isinstance(refused, ValueError)
    assert str(refused) == "Slack did not say which bot Collmbo is"


@pytest.mark.parametrize(
    ("told", "expected"),
    [
        (True, True),
        (False, False),
        (RuntimeError("x"), False),
        (TimeoutError(), False),
    ],
)
def test_is_to_be_answered(told: bool | Exception, expected: bool):
    assert is_to_be_answered(told) is expected
