from itertools import product

from app.mcp.agentcore_logic import (
    create_agentcore_user_id,
    split_agentcore_user_id,
)
from app.mcp.agentcore_service import create_poller_key

SLACK_USER_IDS = ["U12345678", "user123", "test_user", "", "日本"]
# Random suffixes: secrets.token_hex() gives 64 hex characters, and shorter
# ones show where the split falls.
SUFFIXES = [
    "a1b2c3d4e5f6789012345678901234567890123456789012345678901234abcd",
    "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
    "deadbeefcafe1234567890abcdef1234567890abcdef1234567890abcdef1234",
    "f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0",
    "0123456789",
    "abcdef12",
]


def test_a_user_id_is_the_slack_user_id_and_the_suffix_joined_by_an_underscore():
    for slack_user_id, suffix in product(SLACK_USER_IDS, [*SUFFIXES, ""]):
        user_id = create_agentcore_user_id(slack_user_id, suffix)
        assert user_id.startswith(f"{slack_user_id}_"), (slack_user_id, suffix)
        assert user_id.endswith(suffix), (slack_user_id, suffix)
        assert len(user_id) == len(slack_user_id) + 1 + len(suffix)


def test_a_user_id_splits_into_a_state_and_a_code_that_join_back_into_it():
    for slack_user_id, suffix in product(SLACK_USER_IDS, SUFFIXES):
        user_id = f"{slack_user_id}_{suffix}"
        state, code = split_agentcore_user_id(user_id)
        # The code is the end of the random suffix, never the Slack user ID.
        assert code == suffix[-8:], (slack_user_id, suffix)
        assert state + code == user_id, (slack_user_id, suffix)


def test_no_two_sign_ins_are_waited_for_under_one_key():
    # A server may be named anything; a Slack user ID holds no colon.
    pairs = list(product(["U1", "U12", "W1"], ["", "a", "2:a", ":a", "日本"]))
    assert len({create_poller_key(*pair) for pair in pairs}) == len(pairs)
