from copy import deepcopy
from itertools import product

from slack_bolt import BoltContext
from slack_bolt.authorization import AuthorizeResult

from app.bolt_logic import (
    extract_bot_scopes_from_context,
    extract_user_id_from_context,
    is_asked_directly,
    should_skip_event,
)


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


def test_whoever_acted_comes_before_the_user_of_the_event():
    ids = [None, "", "U_ACTOR", "U_USER"]
    for actor, user in product(ids, repeat=2):
        found = extract_user_id_from_context(
            BoltContext(actor_user_id=actor, user_id=user)
        )
        assert found == (user if actor in (None, "") else actor), (actor, user)


def test_the_scopes_are_those_the_bot_was_authorized_with_if_it_was():
    assert extract_bot_scopes_from_context(BoltContext()) is None
    for scopes in (None, [], ["files:read"], ["files:read", "chat:write"]):
        authorized = AuthorizeResult(
            enterprise_id=None, team_id="T1", bot_scopes=scopes
        )
        context = BoltContext(authorize_result=authorized)
        assert extract_bot_scopes_from_context(context) == scopes
