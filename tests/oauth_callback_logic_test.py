"""How the callback app reads a request, and the pages it answers with."""

from __future__ import annotations

import base64
from html.parser import HTMLParser
from itertools import product
from urllib.parse import quote, urlencode

import callback_logic as callback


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


def _event(method: str, path: str, **fields: object) -> dict:
    return {
        "requestContext": {"http": {"method": method}},
        "rawPath": path,
        **fields,
    }


def _posted(body: str, *, encoded: bool) -> dict:
    # Lambda hands over some bodies in base64.
    sent = base64.b64encode(body.encode()).decode() if encoded else body
    return _event("POST", "/verify", body=sent, isBase64Encoded=encoded)


def test_a_form_is_read_as_it_was_filled_in():
    for first, second, encoded in product([*VALUES, ""], VALUES, [False, True]):
        fields = {"session_id": first, "last_8_chars": second}
        # A browser writes a space as a plus, other clients as %20.
        for body in (urlencode(fields), urlencode(fields, quote_via=quote)):
            assert callback.read_form(_posted(body, encoded=encoded)) == fields


def test_the_sign_in_is_of_the_person_the_code_completes():
    for prefix, session_id, code in product(VALUES, VALUES, ["", "e9f0a1b2"]):
        body = urlencode(
            {
                "agentcore_user_id_prefix": prefix,
                "session_id": session_id,
                "last_8_chars": code,
            }
        )
        request = callback.read_request(_posted(body, encoded=False))
        assert request == callback.SignIn(prefix + code, session_id)


def test_only_a_form_with_a_session_is_a_sign_in():
    form = urlencode({"agentcore_user_id_prefix": "u", "session_id": "s"})
    query = {"state": "u", "session_id": "s"}
    for method, path in product(["GET", "POST", "PUT"], ["/", "/callback", "/verify"]):
        event = _event(method, path, body=form, queryStringParameters=query)
        request = callback.read_request(event)
        if (method, path) == ("POST", "/verify"):
            assert isinstance(request, callback.SignIn)
        else:
            assert not isinstance(request, callback.SignIn)
            shown = (method, path) == ("GET", "/callback")
            assert request["statusCode"] == (200 if shown else 404)
    for body in ("", "session_id=", "last_8_chars=e9f0a1b2", "session_id"):
        request = callback.read_request(_posted(body, encoded=False))
        assert not isinstance(request, callback.SignIn)
        assert request["statusCode"] == 400
        assert "Missing session information" in request["body"]


def test_the_form_is_shown_only_to_who_comes_with_a_session():
    for state, session_id in product([None, "", "u"], [None, "", "s"]):
        given = {"state": state, "session_id": session_id}
        query = {key: value for key, value in given.items() if value is not None}
        # Lambda leaves the parameters out, or gives None, when there are none.
        for event in (
            _event("GET", "/callback", queryStringParameters=query or None),
            _event(
                "GET",
                "/callback",
                **({"queryStringParameters": query} if query else {}),
            ),
        ):
            page = callback.read_request(event)
            assert not isinstance(page, callback.SignIn)
            assert page["statusCode"] == (200 if state and session_id else 400)
            assert ("<form" in page["body"]) is bool(state and session_id)


def test_the_form_sends_back_what_it_was_given():
    for prefix, session_id in product(VALUES, VALUES):
        form = Form()
        page = callback.build_form_page(prefix, session_id)
        form.feed(page["body"])
        assert form.values == {
            "agentcore_user_id_prefix": prefix,
            "session_id": session_id,
        }
        assert "script" not in form.tags


def test_a_page_holds_its_title_and_content():
    for status, title, content in product(
        [200, 400], ["Done", "a &amp; b"], ["<p>x</p>", "<p>日本 {}</p>"]
    ):
        page = callback.build_page(status, title, content)
        assert page["statusCode"] == status
        assert page["headers"]["Content-Type"].startswith("text/html")
        assert f"<title>{title}</title>" in page["body"]
        assert content in page["body"]
