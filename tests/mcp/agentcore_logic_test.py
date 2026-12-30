from itertools import product

from botocore.exceptions import ClientError

from app.mcp.agentcore_logic import (
    OAuthPollingCancelled,
    OAuthPollingTimedOut,
    create_agentcore_user_id,
    out_of_time,
    poll_outcome,
    return_urls,
    says_workload_exists,
    split_agentcore_user_id,
)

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


def test_only_the_error_of_a_name_in_use_says_the_workload_exists():
    messages = {
        "WorkloadIdentity with name Collmbo already exists": True,
        "already exists": True,
        "User is not authorized to perform CreateWorkloadIdentity": False,
        "Name does not exist": False,
        "": False,
    }
    for (message, exists), code in product(
        messages.items(), ["ValidationException", "ConflictException"]
    ):
        error = ClientError(
            {"Error": {"Code": code, "Message": message}}, "CreateWorkloadIdentity"
        )
        assert says_workload_exists(error) is exists, (code, message)


def test_a_sign_in_gives_its_token_unless_it_was_cancelled():
    for token, cancelled in product([None, "t", "日本"], [False, True]):
        outcome = poll_outcome(token, cancelled=cancelled)
        if cancelled:
            # Even a token that has arrived is not for the next sign-in.
            assert isinstance(outcome, OAuthPollingCancelled)
        else:
            assert outcome == token


def test_a_person_is_late_only_for_a_sign_in_that_still_waits():
    for cancelled in (False, True):
        error = out_of_time(cancelled=cancelled)
        assert isinstance(error, OAuthPollingCancelled) is cancelled
        assert isinstance(error, OAuthPollingTimedOut) is not cancelled


def test_a_sign_in_returns_to_the_url_configured_if_any():
    assert return_urls("") == []
    for url in ("https://a.example/callback", "http://localhost:8080"):
        assert return_urls(url) == [url]
