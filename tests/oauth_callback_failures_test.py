"""What the page a person comes back to tells them when finishing fails.

After signing in to a server, the person opens the callback app's page, types
the code Slack shows them, and the app tells AgentCore Identity who signed
in. The handler runs as Lambda calls it, for the page and for the form it
holds, sent as a browser sends it. Each run fails making the client or the
one call to the service, in every way it can fail.

Whatever the address carries, the page holds it as text and the service is
told it unchanged. The person is told they are done only when the service
took it, and that it did not work otherwise.
"""

from __future__ import annotations

import base64
import importlib.util
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode

import boto3
import pytest
from botocore.exceptions import NoCredentialsError
from footfault import Failure, Patch, Result, check, run

from tests.oauth_enable_failures_test import ANY_AWS_CALL

HANDLER = Path(__file__).parent.parent / "oauth-callback-app" / "lambda_handler.py"
spec = importlib.util.spec_from_file_location("oauth_callback_handler", HANDLER)
assert spec is not None and spec.loader is not None
handler = importlib.util.module_from_spec(spec)
spec.loader.exec_module(handler)


class Form(HTMLParser):
    """Collects the hidden inputs of a page, and every element it opens."""

    def __init__(self) -> None:
        super().__init__()
        self.values: dict[str, str] = {}
        self.tags: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(tag)
        fields = dict(attrs)
        if tag == "input" and fields.get("type") == "hidden":
            self.values[fields["name"] or ""] = fields.get("value") or ""


VALUES = [
    "user_",
    '"><script>alert(1)</script>',
    "' onmouseover='alert(1)",
    "&quot;&amp;&lt;",
    "a&b<c>d\"e'f",
    "日本語",
    "arn:aws:bedrock-agentcore:us-west-2:123456789012:session/x?y=1&z=2",
]
CODE = "e9f0a1b2"


class Service:
    """AgentCore Identity, which keeps who signed in to which session."""

    def __init__(self) -> None:
        self.completed: list[tuple[str, str]] = []

    def complete_resource_token_auth(
        self, *, sessionUri: str, userIdentifier: dict[str, str]
    ) -> dict:
        self.completed.append((sessionUri, userIdentifier["userId"]))
        return {}


def opened(state: str, session_id: str) -> Form:
    """The page a browser that comes back with these shows."""
    page = handler.lambda_handler(
        {
            "requestContext": {"http": {"method": "GET"}},
            "rawPath": "/callback",
            "queryStringParameters": {"state": state, "session_id": session_id},
        },
        None,
    )
    assert page["statusCode"] == 200
    form = Form()
    form.feed(page["body"])
    return form


# Every value stands in both places, beside another one.
PAIRS = list(zip(VALUES, [*VALUES[1:], VALUES[0]], strict=True))


@pytest.mark.parametrize(("state", "session_id"), PAIRS)
def test_the_page_holds_what_the_address_carries_as_text(state: str, session_id: str):
    form = opened(state, session_id)
    assert form.values == {"agentcore_user_id_prefix": state, "session_id": session_id}
    assert "script" not in form.tags


@pytest.mark.parametrize("encoded", [False, True])
@pytest.mark.parametrize(("state", "session_id"), PAIRS)
def test_the_person_is_told_they_are_done_only_when_the_service_took_it(
    state: str, session_id: str, encoded: bool
):
    service = Service()

    def client(name: str, *, region_name: str) -> Service:
        assert name == "bedrock-agentcore"
        return service

    body = urlencode({**opened(state, session_id).values, "last_8_chars": CODE})
    sent = {
        "requestContext": {"http": {"method": "POST"}},
        "rawPath": "/verify",
        # Lambda hands over some bodies in base64.
        "body": base64.b64encode(body.encode()).decode() if encoded else body,
        "isBase64Encoded": encoded,
    }
    runs = run(
        handler.lambda_handler,
        args=[sent, None],
        patches=[
            Patch(boto3.client, fake=client, failures=[Failure(NoCredentialsError)]),
            Patch(service.complete_resource_token_auth, failures=ANY_AWS_CALL),
        ],
        reset=[service],
    )
    answer = next(runs).return_value
    assert answer["statusCode"] == 200
    assert "Verification Successful" in answer["body"]
    assert service.completed == [(session_id, state + CODE)]

    def a_failure_is_told_and_nothing_is_said_to_be_done(result: Result):
        assert result.raised is None
        assert result.return_value["statusCode"] == 400
        assert "Verification Failed" in result.return_value["body"]
        assert "Successful" not in result.return_value["body"]
        assert service.completed == []

    check(runs, a_failure_is_told_and_nothing_is_said_to_be_done)
