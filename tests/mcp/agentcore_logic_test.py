from itertools import product

from botocore.exceptions import ClientError
from botocore.session import Session
from botocore.validate import ParamValidator

from app.mcp.agentcore_logic import (
    OAuthPollingCancelled,
    OAuthPollingTimedOut,
    _text_of,
    create_agentcore_user_id,
    did_not_sign_in,
    read_access_token,
    read_workload_token,
    return_urls,
    says_workload_exists,
    split_agentcore_user_id,
    token_request,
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


def test_a_person_who_cancels_or_is_late_is_no_failure():
    errors: dict[Exception, bool] = {
        OAuthPollingCancelled("cancelled"): True,
        OAuthPollingTimedOut("late"): True,
        # A call that timed out is not the person's delay.
        TimeoutError(): False,
        RuntimeError("broke"): False,
    }
    for (error, by_person), cancelled in product(errors.items(), [False, True]):
        # Nothing that fails once they have cancelled is one either.
        assert did_not_sign_in(error, cancelled=cancelled) is (by_person or cancelled)


def test_the_request_for_a_token_is_one_aws_takes():
    shape = (
        Session()
        .get_service_model("bedrock-agentcore")
        .operation_model("GetResourceOauth2Token")
        .input_shape
    )
    for scopes, url, token in product(
        [[], ["read"], ["read", "日本"]],
        ["", "https://a.example/callback"],
        ["t-1", "t-2"],
    ):
        given = list(scopes)
        request = token_request(
            provider_name="github",
            scopes=scopes,
            identity_token=token,
            state="U1_abc",
            callback_url=url,
        )
        assert not ParamValidator().validate(request, shape).has_errors(), request
        assert request["scopes"] == given
        assert request["workloadIdentityToken"] == token
        assert request["customState"] == "U1_abc"
        assert request.get("resourceOauth2ReturnUrl", "") == url


def test_a_sign_in_returns_to_the_url_configured_if_any():
    assert return_urls("") == []
    for url in ("https://a.example/callback", "http://localhost:8080"):
        assert return_urls(url) == [url]


def test_a_token_is_read_where_an_answer_holds_one():
    keys = ("workloadAccessToken", "accessToken")
    held: list = ["s-1", "日本", "", None, 1, [], ["s-1"], {}]
    for workload, access in product(held, held):
        # AWS leaves out what it does not give.
        values = zip(keys, (workload, access), strict=True)
        response = {key: value for key, value in values if value is not None}
        given = dict(response)
        for key, value in zip(keys, (workload, access), strict=True):
            token = value if isinstance(value, str) and value else None
            assert _text_of(response, key) == token
        read = read_workload_token(response)
        if workload in ("s-1", "日本"):
            assert read == workload
        else:
            assert isinstance(read, ValueError)
        assert read_access_token(response) == _text_of(response, "accessToken")
        assert response == given
    for response in (None, "accessToken", 1, [], ["accessToken"]):
        assert isinstance(read_workload_token(response), ValueError)
        assert read_access_token(response) is None
