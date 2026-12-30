import pytest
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

# secrets.token_hex() gives 64 hex characters.
SUFFIX = "a1b2c3d4e5f6789012345678901234567890123456789012345678901234abcd"


@pytest.mark.parametrize(
    ("slack_user_id", "suffix", "expected"),
    [
        (
            "U12345678",
            SUFFIX,
            "U12345678_a1b2c3d4e5f6789012345678901234567890123456789012345678901234abcd",
        ),
        ("test_user", "abcdef12", "test_user_abcdef12"),
        ("日本", "abcdef12", "日本_abcdef12"),
        ("", "abcdef12", "_abcdef12"),
        ("U1", "", "U1_"),
    ],
)
def test_create_agentcore_user_id(slack_user_id: str, suffix: str, expected: str):
    assert create_agentcore_user_id(slack_user_id, suffix) == expected


@pytest.mark.parametrize(
    ("agentcore_user_id", "expected"),
    [
        (
            "U12345678_a1b2c3d4e5f6789012345678901234567890123456789012345678901234abcd",
            (
                "U12345678_a1b2c3d4e5f678901234567890123456789012345678901234567890",
                "1234abcd",
            ),
        ),
        ("test_user_0123456789", ("test_user_01", "23456789")),
        # The code is never of the Slack user ID, however short the suffix.
        ("U1_abcdef12", ("U1_", "abcdef12")),
        ("日本_abcdef12", ("日本_", "abcdef12")),
        ("_abcdef12", ("_", "abcdef12")),
    ],
)
def test_split_agentcore_user_id(agentcore_user_id: str, expected: tuple[str, str]):
    assert split_agentcore_user_id(agentcore_user_id) == expected


def _refused(code: str, message: str) -> ClientError:
    return ClientError(
        {"Error": {"Code": code, "Message": message}}, "CreateWorkloadIdentity"
    )


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            _refused(
                "ValidationException",
                "WorkloadIdentity with name Collmbo already exists",
            ),
            True,
        ),
        (_refused("ConflictException", "already exists"), True),
        (_refused("ValidationException", "Name does not exist"), False),
        # The code alone does not say it.
        (_refused("ConflictException", ""), False),
        (
            _refused(
                "AccessDeniedException",
                "User is not authorized to perform CreateWorkloadIdentity",
            ),
            False,
        ),
    ],
)
def test_says_workload_exists(error: Exception, expected: bool):
    assert says_workload_exists(error) is expected


@pytest.mark.parametrize(
    ("error", "cancelled", "expected"),
    [
        (OAuthPollingCancelled("cancelled"), False, True),
        (OAuthPollingTimedOut("late"), False, True),
        # A call that timed out is not the person's delay.
        (TimeoutError(), False, False),
        (RuntimeError("broke"), False, False),
        # Nothing that fails once they have cancelled is a failure.
        (OAuthPollingCancelled("cancelled"), True, True),
        (TimeoutError(), True, True),
        (RuntimeError("broke"), True, True),
    ],
)
def test_did_not_sign_in(error: Exception, cancelled: bool, expected: bool):
    assert did_not_sign_in(error, cancelled=cancelled) is expected


T1 = "t-1"


def _problems_for_aws(request: dict) -> str:
    """What AWS's own description of GetResourceOauth2Token says is wrong."""
    service = Session().get_service_model("bedrock-agentcore")
    shape = service.operation_model("GetResourceOauth2Token").input_shape
    return ParamValidator().validate(request, shape).generate_report()


@pytest.mark.parametrize(
    ("scopes", "callback_url", "expected"),
    [
        (
            ["read", "日本"],
            "https://a.example/callback",
            {
                "resourceCredentialProviderName": "github",
                "scopes": ["read", "日本"],
                "oauth2Flow": "USER_FEDERATION",
                "workloadIdentityToken": "t-1",
                "customState": "U1_abc",
                "resourceOauth2ReturnUrl": "https://a.example/callback",
            },
        ),
        # AWS takes no empty URL.
        (
            [],
            "",
            {
                "resourceCredentialProviderName": "github",
                "scopes": [],
                "oauth2Flow": "USER_FEDERATION",
                "workloadIdentityToken": "t-1",
                "customState": "U1_abc",
            },
        ),
    ],
)
def test_token_request(scopes: list[str], callback_url: str, expected: dict):
    request = token_request(
        provider_name="github",
        scopes=scopes,
        identity_token=T1,
        state="U1_abc",
        callback_url=callback_url,
    )

    assert request == expected
    assert _problems_for_aws(request) == ""


@pytest.mark.parametrize(
    ("callback_url", "expected"),
    [
        ("https://a.example/callback", ["https://a.example/callback"]),
        ("http://localhost:8080", ["http://localhost:8080"]),
        ("", []),
    ],
)
def test_return_urls(callback_url: str, expected: list[str]):
    assert return_urls(callback_url) == expected


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ({"key": "s-1"}, "s-1"),
        ({"key": "日本", "other": "x"}, "日本"),
        ({"key": ""}, None),
        ({"key": None}, None),
        ({"key": 1}, None),
        ({"key": ["s-1"]}, None),
        ({"key": {}}, None),
        ({"other": "x"}, None),
        ({}, None),
        # No answer AWS gives.
        (None, None),
        ("key", None),
        (1, None),
        (["key"], None),
    ],
)
def test_text_of(response: object, expected: str | None):
    assert _text_of(response, "key") == expected


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ({"workloadAccessToken": "s-1"}, "s-1"),
        ({"workloadAccessToken": "日本", "accessToken": "s-2"}, "日本"),
    ],
)
def test_read_workload_token(response: object, expected: str):
    assert read_workload_token(response) == expected


@pytest.mark.parametrize(
    "response",
    [
        {},
        {"accessToken": "s-2"},
        {"workloadAccessToken": ""},
        {"workloadAccessToken": None},
        {"workloadAccessToken": 1},
        {"workloadAccessToken": ["s-1"]},
        None,
        "workloadAccessToken",
        1,
        [],
        ["workloadAccessToken"],
    ],
)
def test_read_workload_token_without_one(response: object):
    assert (
        repr(read_workload_token(response))
        == "ValueError('AgentCore Identity gave no workload access token')"
    )


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ({"accessToken": "s-2"}, "s-2"),
        ({"accessToken": "日本", "workloadAccessToken": "s-1"}, "日本"),
        # The person has not authorized yet, and AWS leaves it out.
        ({"authorizationUrl": "https://a.example"}, None),
        ({"workloadAccessToken": "s-1"}, None),
        ({"accessToken": ""}, None),
        ({"accessToken": 1}, None),
        (None, None),
        ("accessToken", None),
        (["accessToken"], None),
    ],
)
def test_read_access_token(response: object, expected: str | None):
    assert read_access_token(response) == expected
