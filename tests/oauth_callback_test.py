import importlib.util
import itertools
from html.parser import HTMLParser
from pathlib import Path

HANDLER = Path(__file__).parent.parent / "oauth-callback-app" / "lambda_handler.py"
spec = importlib.util.spec_from_file_location("oauth_callback_handler", HANDLER)
assert spec is not None and spec.loader is not None
handler = importlib.util.module_from_spec(spec)
spec.loader.exec_module(handler)


class HiddenInputs(HTMLParser):
    """Collects the hidden inputs of a page, and every element it opens."""

    def __init__(self) -> None:
        super().__init__()
        self.values: dict[str, str | None] = {}
        self.tags: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(tag)
        fields = dict(attrs)
        if tag == "input" and fields.get("type") == "hidden":
            self.values[fields["name"] or ""] = fields.get("value")


VALUES = [
    "user_",
    '"><script>alert(1)</script>',
    "' onmouseover='alert(1)",
    "&quot;&amp;&lt;",
    "a&b<c>d\"e'f",
    "日本語",
    "arn:aws:bedrock-agentcore:us-west-2:123456789012:session/x?y=1&z=2",
]


def test_callback_form_carries_query_values_verbatim():
    for state, session_id in itertools.product(VALUES, repeat=2):
        query = {"state": state, "session_id": session_id}
        event = {
            "requestContext": {"http": {"method": "GET"}},
            "rawPath": "/callback",
            "queryStringParameters": query,
        }
        response = handler.lambda_handler(event, None)
        page = HiddenInputs()
        page.feed(response["body"])
        assert response["statusCode"] == 200
        assert page.values == {
            "agentcore_user_id_prefix": state,
            "session_id": session_id,
        }
        assert "script" not in page.tags
        assert query == {"state": state, "session_id": session_id}
