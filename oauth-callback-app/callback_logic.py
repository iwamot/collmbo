"""
Pure logic of the OAuth callback app: the pages it shows and what a request asks.
"""

import base64
import html
import json
from collections.abc import Mapping
from typing import NamedTuple
from urllib.parse import parse_qsl

STYLE = """
body {
    font-family: Arial, sans-serif;
    display: flex;
    justify-content: center;
    align-items: center;
    min-height: 100vh;
    margin: 0;
    background: #f5f5f5;
}
.container {
    background: white;
    padding: 40px;
    border-radius: 8px;
    box-shadow: 0 2px 10px rgba(0,0,0,0.1);
    max-width: 500px;
    width: 100%;
}
.notice { text-align: center; }
.success { color: #28a745; }
.error { color: #dc3545; }
h1 { color: #333; margin-top: 0; }
label { font-weight: bold; display: block; margin-top: 15px; }
input[type="text"] {
    width: 100%;
    padding: 10px;
    margin: 10px 0;
    border: 2px solid #ddd;
    border-radius: 4px;
    font-size: 16px;
    box-sizing: border-box;
}
button {
    background: #007bff;
    color: white;
    padding: 12px 30px;
    border: none;
    border-radius: 4px;
    cursor: pointer;
    font-size: 16px;
    margin-top: 20px;
}
button:hover { background: #0056b3; }
form button { margin-top: 15px; width: 100%; }
"""


def read_region(environ: Mapping[str, str]) -> str:
    """
    Read the region AgentCore Identity is in.

    Args:
        environ (Mapping[str, str]): The process environment (`os.environ`).

    Returns:
        str: The region; us-west-2 when AGENTCORE_REGION is unset or empty.
    """
    return environ.get("AGENTCORE_REGION") or "us-west-2"


class SignIn(NamedTuple):
    """Who says they signed in, and to which session."""

    user_id: str
    session_id: str
    completion_code: str


def build_page(status_code: int, title: str, content: str) -> dict:
    """
    Build the response that shows a page.

    Args:
        status_code (int): The HTTP status code.
        title (str): The page's title, as HTML.
        content (str): What the page shows, as HTML.

    Returns:
        dict: The response for the Function URL.
    """
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "text/html; charset=utf-8"},
        "body": f"""<html>
<head>
<title>{title}</title>
<style>{STYLE}</style>
</head>
<body>
{content}
</body>
</html>
""",
    }


def build_form_page(user_id_prefix: str, session_id: str, completion_code: str) -> dict:
    """
    Build the page that asks for the code Slack shows.

    Args:
        user_id_prefix (str): The user ID up to the code, which completes it.
        session_id (str): The session the person signed in to.
        completion_code (str): The code AgentCore Identity gave the session;
            empty when it gave none.

    Returns:
        dict: The response for the Function URL.
    """
    return build_page(
        200,
        "Complete Authentication",
        f"""<div class="container">
<h1>🔐 Complete Authentication</h1>
<p>Please enter the verification code shown in your Slack app to complete the authentication process.</p>
<form method="post" action="/verify">
<input type="hidden" name="agentcore_user_id_prefix" value="{html.escape(user_id_prefix)}">
<input type="hidden" name="session_id" value="{html.escape(session_id)}">
<input type="hidden" name="completion_code" value="{html.escape(completion_code)}">
<label for="last_8_chars">Verification Code (8 characters):</label>
<input type="text" id="last_8_chars" name="last_8_chars" maxlength="8" pattern="[a-f0-9]{{8}}"
       placeholder="e.g., e9f0a1b2" required autofocus>
<button type="submit">Verify</button>
</form>
</div>""",
    )


INVALID_REQUEST = build_page(
    400,
    "Invalid Request",
    """<div class="container notice">
<h1 class="error">❌ Invalid Request</h1>
<p>Missing required parameters. Please start the authorization process again from your Slack app.</p>
</div>""",
)
NO_SESSION = build_page(
    400,
    "Verification Failed",
    """<div class="container notice">
<h1 class="error">❌ Verification Failed</h1>
<p>Missing session information.</p>
<p>Please go back to your Slack app and start the authorization process again.</p>
</div>""",
)
VERIFIED = build_page(
    200,
    "Verification Successful",
    """<div class="container notice">
<h1 class="success">✅ Verification Successful!</h1>
<p>Your OAuth authentication has been completed successfully.</p>
<p>You can now close this window and return to your Slack app.</p>
</div>""",
)
NOT_VERIFIED = build_page(
    400,
    "Verification Failed",
    """<div class="container notice">
<h1 class="error">❌ Verification Failed</h1>
<p>The verification code you entered is incorrect or the session has expired.</p>
<button onclick="history.back()">Try Again</button>
</div>""",
)
NOT_FOUND = {
    "statusCode": 404,
    "headers": {"Content-Type": "application/json"},
    "body": json.dumps({"error": "Not Found"}),
}


def _part(holder: dict, name: str) -> dict:
    """Give what an event holds under a name; empty when it is no mapping."""
    part = holder.get(name)
    return part if isinstance(part, dict) else {}


def _text(holder: dict, name: str) -> str:
    """Give the text an event holds under a name; empty when it is none."""
    text = holder.get(name)
    return text if isinstance(text, str) else ""


def read_form(event: dict) -> dict[str, str]:
    """
    Read the form a request carries.

    Args:
        event (dict): The Function URL's event.

    Returns:
        dict[str, str]: Each field's value by its name; empty when the body
            is said to be base64 and is not, or holds no text.
    """
    body = _text(event, "body")
    if event.get("isBase64Encoded", False):
        try:
            body = base64.b64decode(body).decode("utf-8")
        except ValueError:
            return {}
    return dict(parse_qsl(body, keep_blank_values=True))


def read_request(event: dict) -> SignIn | dict:
    """
    Read a request as a sign-in to complete, or as what answers it at once.

    Args:
        event (dict): The Function URL's event.

    Returns:
        SignIn | dict: The sign-in to tell AgentCore Identity of, or the
            response.
    """
    method = _part(_part(event, "requestContext"), "http").get("method", "GET")
    route = (method, event.get("rawPath", "/"))
    if route == ("GET", "/callback"):
        query = _part(event, "queryStringParameters")
        user_id_prefix = _text(query, "state")
        session_id = _text(query, "session_id")
        if not user_id_prefix or not session_id:
            return INVALID_REQUEST
        return build_form_page(
            user_id_prefix, session_id, _text(query, "completion_code")
        )
    if route == ("POST", "/verify"):
        form = read_form(event)
        if not form.get("session_id"):
            return NO_SESSION
        return SignIn(
            user_id=form.get("agentcore_user_id_prefix", "")
            + form.get("last_8_chars", ""),
            session_id=form["session_id"],
            completion_code=form.get("completion_code", ""),
        )
    return NOT_FOUND


def build_completion(sign_in: SignIn) -> dict:
    """
    Build what CompleteResourceTokenAuth is called with.

    Args:
        sign_in (SignIn): The sign-in to complete.

    Returns:
        dict: The arguments, with the completion code only when there is one.
    """
    completion = {
        "sessionUri": sign_in.session_id,
        "userIdentifier": {"userId": sign_in.user_id},
    }
    if sign_in.completion_code:
        return {**completion, "completionCode": sign_in.completion_code}
    return completion
