import logging
from copy import deepcopy
from itertools import product

import litellm
from cobito import REPLY_FAILURE_TEXT, TIMEOUT_TEXT
from litellm.exceptions import MidStreamFallbackError
from slack_bolt import BoltContext
from slack_bolt.authorization import AuthorizeResult

from app.bolt_logic import (
    Bot,
    Post,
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


def test_only_an_edit_or_a_deletion_of_a_message_is_skipped():
    bodies: list = [
        ({"type": "event_callback", "event": {"type": "message"}}, True),
        ({"type": "event_callback", "event": {"type": "reaction_added"}}, True),
        # None of these is an event.
        ({"type": "event_callback", "event": {}}, False),
        ({"type": "event_callback"}, False),
        ({"type": "block_actions", "event": {"type": "message"}}, False),
        ({}, False),
        (None, False),
    ]
    types = [None, "message", "reaction_added", "app_mention"]
    subtypes = [
        None,
        "message_changed",
        "message_deleted",
        "message_replied",
        "bot_message",
        "file_share",
    ]
    for (body, is_event), type_, subtype in product(bodies, types, subtypes):
        payload = {
            key: value
            for key, value in (("type", type_), ("subtype", subtype))
            if value is not None
        }
        given = deepcopy((body, payload))
        edits = type_ == "message" and subtype in ("message_changed", "message_deleted")
        skipped = should_skip_event(body, payload)
        assert bool(skipped) is (is_event and edits), (body, payload)
        assert (body, payload) == given


def test_the_bot_is_asked_by_a_mention_of_it_or_in_a_dm():
    texts = {
        "<@U0BOT0001> what time is it?": True,
        "thanks, <@U0BOT0001>": True,
        # Someone else, a name typed out, and nobody.
        "<@U0AAA0001> lunch?": False,
        "<@U0BOT00012> lunch?": False,
        "@collmbo lunch?": False,
        "U0BOT0001": False,
        "": False,
    }
    # Slack's names for the kinds of conversation; "mpim" is a group DM.
    kinds = ["channel", "group", "mpim", "im"]
    for (text, mentions), kind, thread in product(
        texts.items(), kinds, [{}, {"thread_ts": "1700000000.000100"}]
    ):
        payload = {"type": "message", "text": text, "channel_type": kind, **thread}
        asked = is_asked_directly(payload, bot_user_id="U0BOT0001")
        assert asked is (mentions or kind == "im"), payload


def _authorized(scopes: list[str] | None, token: str | None) -> AuthorizeResult:
    return AuthorizeResult(
        enterprise_id=None,
        team_id="T1",
        bot_user_id="UBOT",
        bot_token=token,
        bot_scopes=scopes,
    )


def test_whoever_acted_comes_before_the_user_of_the_event():
    ids = [None, "", "U_ACTOR", "U_USER"]
    for actor, user in product(ids, repeat=2):
        found = acting_user(BoltContext(actor_user_id=actor, user_id=user))
        assert found == (actor or user or None), (actor, user)


def test_the_bot_is_the_one_that_was_authorized():
    scope_lists = [None, [], ["files:read"], ["files:read", "chat:write"]]
    for scopes, token in product(scope_lists, ["xoxb-1", "xoxb-2"]):
        authorized = _authorized(scopes, token)
        bot = read_bot(authorized)
        assert isinstance(bot, Bot)
        assert (bot.user_id, bot.token, bot.scopes) == ("UBOT", token, scopes)
        # The token is not to reach a log.
        assert token not in repr(bot)
        assert bot_of(BoltContext(authorize_result=authorized)) == bot
    for authorized in (None, _authorized([], None), _authorized([], "")):
        assert isinstance(read_bot(authorized), ValueError)
        assert isinstance(bot_of(BoltContext(authorize_result=authorized)), ValueError)


def test_a_post_is_answered_in_its_thread_when_someone_made_it_somewhere():
    for thread, user_id in product(({}, {"thread_ts": "1.0"}), (None, "U1")):
        payload = {"channel": "C1", "ts": "2.0", "text": "hi", **thread}
        given = dict(payload)
        post = read_post(payload, user_id=user_id)
        if user_id is None:
            assert post is None
        else:
            assert post == Post("C1", "2.0", thread.get("thread_ts", "2.0"), "U1")
        for key, odd in product(("channel", "ts"), (None, 1, [], {})):
            assert read_post({**payload, key: odd}, user_id=user_id) is None
            rest = {k: v for k, v in payload.items() if k != key}
            assert read_post(rest, user_id=user_id) is None
        assert payload == given


def test_a_request_is_skipped_when_redelivered_or_an_edit():
    # Over Socket Mode the header is there, as 0, on the first delivery.
    headers: dict[str | None, bool] = {None: False, "0": False, "1": True, "3": True}
    body = {"type": "event_callback", "event": {"type": "message"}}
    for (retry, retried), subtype in product(
        headers.items(), [None, "file_share", "message_changed", "message_deleted"]
    ):
        sent = {} if retry is None else {"x-slack-retry-num": [retry]}
        payload = {"type": "message", "subtype": subtype}
        reason = why_to_skip(sent, body, payload)
        edits = subtype in ("message_changed", "message_deleted")
        assert (reason is not None) is (retried or edits), (retry, subtype)
        if retried:
            assert reason == "retried delivery"
        elif reason is not None:
            assert str(subtype) in reason


def test_the_thread_is_told_only_what_is_meant_for_it():
    timeout = litellm.Timeout("t", model="m", llm_provider="openai")
    for told in ("Please sign in again.", "", "日本"):
        failure = read_reply_failure(UserFacingError(told))
        assert (failure.text, failure.level) == (told, logging.ERROR)
        # What an error of anything else says stays in the log.
        for error in (RuntimeError(told), ValueError(told), TimeoutError(told)):
            failure = read_reply_failure(error)
            assert (failure.text, failure.level) == (REPLY_FAILURE_TEXT, logging.ERROR)
    # A model that went quiet is no fault of Collmbo's.
    for cause, text, level in (
        (timeout, TIMEOUT_TEXT, logging.WARNING),
        (RuntimeError("s-1"), REPLY_FAILURE_TEXT, logging.ERROR),
    ):
        wrapped = MidStreamFallbackError(
            "s-1", model="m", llm_provider="openai", original_exception=cause
        )
        for error in (wrapped, cause):
            failure = read_reply_failure(error)
            assert (failure.text, failure.level) == (text, level)
            assert "s-1" not in failure.reason


def test_only_a_post_told_to_be_for_the_bot_is_answered():
    assert is_to_be_answered(True)
    for told in (False, RuntimeError("x"), TimeoutError()):
        assert not is_to_be_answered(told)
