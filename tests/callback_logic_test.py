"""How the callback app reads a request, and the pages it answers with."""

from __future__ import annotations

import callback_logic as callback
import pytest

VERIFY = {"requestContext": {"http": {"method": "POST"}}, "rawPath": "/verify"}
CALLBACK = {"requestContext": {"http": {"method": "GET"}}, "rawPath": "/callback"}
FORM = "agentcore_user_id_prefix=u&session_id=s&last_8_chars=e9f0a1b2"
QUERY = {"state": "u", "session_id": "s"}


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({"AGENTCORE_REGION": "ap-northeast-1"}, "ap-northeast-1"),
        ({"AGENTCORE_REGION": ""}, "us-west-2"),
        # Where the function runs is not where Identity is.
        ({"AWS_REGION": "eu-west-1"}, "us-west-2"),
        ({}, "us-west-2"),
    ],
)
def test_read_region(environ: dict[str, str], expected: str):
    assert callback.read_region(environ) == expected


@pytest.mark.parametrize(
    ("holder", "expected"),
    [
        ({"k": {"a": 1}}, {"a": 1}),
        ({"k": {}}, {}),
        ({"k": None}, {}),
        ({"k": "a"}, {}),
        ({"k": ["a"]}, {}),
        ({"other": {"a": 1}}, {}),
    ],
)
def test_part(holder: dict, expected: dict):
    assert callback._part(holder, "k") == expected


@pytest.mark.parametrize(
    ("holder", "expected"),
    [
        ({"k": "a"}, "a"),
        ({"k": ""}, ""),
        ({"k": None}, ""),
        ({"k": 1}, ""),
        ({"k": ["a"]}, ""),
        ({"other": "a"}, ""),
    ],
)
def test_text(holder: dict, expected: str):
    assert callback._text(holder, "k") == expected


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        (
            {"body": "session_id=s&last_8_chars=e9f0a1b2"},
            {"session_id": "s", "last_8_chars": "e9f0a1b2"},
        ),
        # A browser writes a space as a plus, other clients as %20.
        ({"body": "a=x+y&b=x%20y&c=x%2By"}, {"a": "x y", "b": "x y", "c": "x+y"}),
        (
            {"body": "a=%E6%97%A5%E6%9C%AC&b=%22%3E%3Cb%3E&c=x%3D1%26y%3D2"},
            {"a": "日本", "b": '"><b>', "c": "x=1&y=2"},
        ),
        (
            {
                "body": "session_id=arn%3Aaws%3Abedrock-agentcore%3Aus-west-2%3Asession%2Fx"
            },
            {"session_id": "arn:aws:bedrock-agentcore:us-west-2:session/x"},
        ),
        (
            {"body": "session_id=&last_8_chars=x"},
            {"session_id": "", "last_8_chars": "x"},
        ),
        # Lambda hands over some bodies in base64.
        ({"body": "YT14K3kmYj0x", "isBase64Encoded": True}, {"a": "x y", "b": "1"}),
        ({"body": "a=1", "isBase64Encoded": False}, {"a": "1"}),
        ({"body": "YT0", "isBase64Encoded": True}, {}),
        ({"body": "日本", "isBase64Encoded": True}, {}),
        ({"body": "/w==", "isBase64Encoded": True}, {}),
        ({"body": ""}, {}),
        ({}, {}),
        # A body that is no text holds no form.
        ({"body": None}, {}),
        ({"body": 1}, {}),
        ({"body": {"a": "1"}}, {}),
        ({"body": None, "isBase64Encoded": True}, {}),
    ],
)
def test_read_form(event: dict, expected: dict[str, str]):
    assert callback.read_form(event) == expected


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        # The code completes the user ID.
        ({**VERIFY, "body": FORM}, callback.SignIn("ue9f0a1b2", "s", "")),
        (
            {
                **VERIFY,
                "body": "agentcore_user_id_prefix=%E6%97%A5+a%26b_"
                "&session_id=x%2Fy%3D1&last_8_chars=e9f0a1b2",
            },
            callback.SignIn("日 a&b_e9f0a1b2", "x/y=1", ""),
        ),
        (
            {**VERIFY, "body": "session_id=s&last_8_chars=e9f0a1b2"},
            callback.SignIn("e9f0a1b2", "s", ""),
        ),
        (
            {**VERIFY, "body": "agentcore_user_id_prefix=u&session_id=s"},
            callback.SignIn("u", "s", ""),
        ),
        (
            {**VERIFY, "body": "c2Vzc2lvbl9pZD1z", "isBase64Encoded": True},
            callback.SignIn("", "s", ""),
        ),
        # The completion code is passed on as it came.
        (
            {**VERIFY, "body": FORM + "&completion_code=Ab-9_z"},
            callback.SignIn("ue9f0a1b2", "s", "Ab-9_z"),
        ),
        (
            {**VERIFY, "body": FORM + "&completion_code="},
            callback.SignIn("ue9f0a1b2", "s", ""),
        ),
    ],
)
def test_read_request_of_a_sign_in(event: dict, expected: callback.SignIn):
    assert callback.read_request(event) == expected


@pytest.mark.parametrize(
    ("event", "status", "part"),
    [
        (
            {**CALLBACK, "queryStringParameters": QUERY},
            200,
            '<form method="post" action="/verify">',
        ),
        (
            {
                **CALLBACK,
                "queryStringParameters": {**QUERY, "completion_code": "Ab-9_z"},
            },
            200,
            '<input type="hidden" name="completion_code" value="Ab-9_z">',
        ),
        # AgentCore Identity may give no code.
        (
            {**CALLBACK, "queryStringParameters": QUERY},
            200,
            '<input type="hidden" name="completion_code" value="">',
        ),
        # The form is shown only to who comes with a session.
        (
            {**CALLBACK, "queryStringParameters": {"state": "u"}},
            400,
            "Missing required parameters.",
        ),
        (
            {**CALLBACK, "queryStringParameters": {"session_id": "s"}},
            400,
            "Missing required parameters.",
        ),
        (
            {**CALLBACK, "queryStringParameters": {"state": "", "session_id": "s"}},
            400,
            "Missing required parameters.",
        ),
        (
            {**CALLBACK, "queryStringParameters": {"state": "u", "session_id": ""}},
            400,
            "Missing required parameters.",
        ),
        # Lambda leaves the parameters out, or gives None, when there are none.
        (
            {**CALLBACK, "queryStringParameters": None},
            400,
            "Missing required parameters.",
        ),
        (CALLBACK, 400, "Missing required parameters."),
        (
            {**CALLBACK, "queryStringParameters": ["state"]},
            400,
            "Missing required parameters.",
        ),
        (
            {**CALLBACK, "queryStringParameters": {**QUERY, "state": 1}},
            400,
            "Missing required parameters.",
        ),
        (
            {**CALLBACK, "queryStringParameters": {**QUERY, "completion_code": 1}},
            200,
            '<input type="hidden" name="completion_code" value="">',
        ),
        # Only a form with a session is a sign-in.
        ({**VERIFY, "body": ""}, 400, "Missing session information."),
        ({**VERIFY, "body": "session_id="}, 400, "Missing session information."),
        ({**VERIFY, "body": "session_id"}, 400, "Missing session information."),
        (
            {**VERIFY, "body": "last_8_chars=e9f0a1b2"},
            400,
            "Missing session information.",
        ),
        (VERIFY, 400, "Missing session information."),
        ({**VERIFY, "body": None}, 400, "Missing session information."),
        # No other path, and neither of the two by another method.
        (
            {
                "requestContext": {"http": {"method": "GET"}},
                "rawPath": "/verify",
                "body": FORM,
                "queryStringParameters": QUERY,
            },
            404,
            "Not Found",
        ),
        (
            {
                "requestContext": {"http": {"method": "PUT"}},
                "rawPath": "/verify",
                "body": FORM,
            },
            404,
            "Not Found",
        ),
        (
            {
                "requestContext": {"http": {"method": "POST"}},
                "rawPath": "/callback",
                "body": FORM,
                "queryStringParameters": QUERY,
            },
            404,
            "Not Found",
        ),
        (
            {
                "requestContext": {"http": {"method": "GET"}},
                "rawPath": "/",
                "queryStringParameters": QUERY,
            },
            404,
            "Not Found",
        ),
        (
            {
                "requestContext": {"http": {"method": "POST"}},
                "rawPath": "/",
                "body": FORM,
            },
            404,
            "Not Found",
        ),
        ({}, 404, "Not Found"),
        ({"requestContext": None, "rawPath": "/verify"}, 404, "Not Found"),
        ({"requestContext": {"http": "POST"}, "rawPath": "/verify"}, 404, "Not Found"),
    ],
)
def test_read_request_answered_at_once(event: dict, status: int, part: str):
    page = callback.read_request(event)

    assert not isinstance(page, callback.SignIn)
    assert page["statusCode"] == status
    assert part in page["body"]


@pytest.mark.parametrize(
    ("user_id_prefix", "session_id", "completion_code", "expected"),
    [
        (
            "user_",
            "s-1",
            "Ab-9_z",
            (
                '<input type="hidden" name="agentcore_user_id_prefix" value="user_">\n'
                '<input type="hidden" name="session_id" value="s-1">\n'
                '<input type="hidden" name="completion_code" value="Ab-9_z">\n'
            ),
        ),
        (
            "日本",
            "s-1",
            "Ab-9_z",
            (
                '<input type="hidden" name="agentcore_user_id_prefix" value="日本">\n'
                '<input type="hidden" name="session_id" value="s-1">\n'
                '<input type="hidden" name="completion_code" value="Ab-9_z">\n'
            ),
        ),
        (
            "session/x?y=1&z=2",
            "s-1",
            "Ab-9_z",
            (
                '<input type="hidden" name="agentcore_user_id_prefix" value="session/x?y=1&amp;z=2">\n'
                '<input type="hidden" name="session_id" value="s-1">\n'
                '<input type="hidden" name="completion_code" value="Ab-9_z">\n'
            ),
        ),
        (
            '"><script>alert(1)</script>',
            "s-1",
            "Ab-9_z",
            (
                '<input type="hidden" name="agentcore_user_id_prefix" value="&quot;&gt;&lt;script&gt;alert(1)&lt;/script&gt;">\n'
                '<input type="hidden" name="session_id" value="s-1">\n'
                '<input type="hidden" name="completion_code" value="Ab-9_z">\n'
            ),
        ),
        (
            "' onmouseover='alert(1)",
            "s-1",
            "Ab-9_z",
            (
                '<input type="hidden" name="agentcore_user_id_prefix" value="&#x27; onmouseover=&#x27;alert(1)">\n'
                '<input type="hidden" name="session_id" value="s-1">\n'
                '<input type="hidden" name="completion_code" value="Ab-9_z">\n'
            ),
        ),
        # What reads as escaped already is what was given.
        (
            "&quot;&lt;",
            "s-1",
            "Ab-9_z",
            (
                '<input type="hidden" name="agentcore_user_id_prefix" value="&amp;quot;&amp;lt;">\n'
                '<input type="hidden" name="session_id" value="s-1">\n'
                '<input type="hidden" name="completion_code" value="Ab-9_z">\n'
            ),
        ),
        (
            "u-1",
            '"><script>alert(1)</script>',
            "Ab-9_z",
            (
                '<input type="hidden" name="agentcore_user_id_prefix" value="u-1">\n'
                '<input type="hidden" name="session_id" value="&quot;&gt;&lt;script&gt;alert(1)&lt;/script&gt;">\n'
                '<input type="hidden" name="completion_code" value="Ab-9_z">\n'
            ),
        ),
        (
            "u-1",
            "arn:aws:x/y?a=1&b=日本",
            "Ab-9_z",
            (
                '<input type="hidden" name="agentcore_user_id_prefix" value="u-1">\n'
                '<input type="hidden" name="session_id" value="arn:aws:x/y?a=1&amp;b=日本">\n'
                '<input type="hidden" name="completion_code" value="Ab-9_z">\n'
            ),
        ),
        (
            "u-1",
            "s-1",
            "",
            (
                '<input type="hidden" name="agentcore_user_id_prefix" value="u-1">\n'
                '<input type="hidden" name="session_id" value="s-1">\n'
                '<input type="hidden" name="completion_code" value="">\n'
            ),
        ),
        (
            "u-1",
            "s-1",
            '"><script>alert(1)</script>',
            (
                '<input type="hidden" name="agentcore_user_id_prefix" value="u-1">\n'
                '<input type="hidden" name="session_id" value="s-1">\n'
                '<input type="hidden" name="completion_code" value="&quot;&gt;&lt;script&gt;alert(1)&lt;/script&gt;">\n'
            ),
        ),
    ],
)
def test_build_form_page(
    user_id_prefix: str, session_id: str, completion_code: str, expected: str
):
    page = callback.build_form_page(user_id_prefix, session_id, completion_code)

    assert page["statusCode"] == 200
    assert expected in page["body"]


@pytest.mark.parametrize(
    ("status", "title", "content", "head", "body"),
    [
        (
            200,
            "Done",
            "<p>x</p>",
            "<title>Done</title>",
            "<body>\n<p>x</p>\n</body>",
        ),
        (
            400,
            "a &amp; b",
            "<p>日本 {}</p>",
            "<title>a &amp; b</title>",
            "<body>\n<p>日本 {}</p>\n</body>",
        ),
    ],
)
def test_build_page(status: int, title: str, content: str, head: str, body: str):
    page = callback.build_page(status, title, content)

    assert page["statusCode"] == status
    assert page["headers"]["Content-Type"] == "text/html; charset=utf-8"
    assert head in page["body"]
    assert body in page["body"]


@pytest.mark.parametrize(
    ("sign_in", "expected"),
    [
        (
            callback.SignIn(
                "ue9f0a1b2", "urn:ietf:params:oauth:request_uri:x", "A-9_z"
            ),
            {
                "sessionUri": "urn:ietf:params:oauth:request_uri:x",
                "userIdentifier": {"userId": "ue9f0a1b2"},
                "completionCode": "A-9_z",
            },
        ),
        # An empty code is not one: the API takes at least one character.
        (
            callback.SignIn("ue9f0a1b2", "urn:ietf:params:oauth:request_uri:x", ""),
            {
                "sessionUri": "urn:ietf:params:oauth:request_uri:x",
                "userIdentifier": {"userId": "ue9f0a1b2"},
            },
        ),
    ],
)
def test_build_completion(sign_in: callback.SignIn, expected: dict):
    assert callback.build_completion(sign_in) == expected
