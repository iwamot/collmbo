"""
This module provides pure logic functions for MCP configuration.
"""

from collections.abc import Mapping, Sequence
from datetime import date
from typing import TypedDict

DEFAULT_AUTH_SESSION_DURATION_MINUTES = 30
DEFAULT_WORKLOAD_NAME = "Collmbo"
DEFAULT_AGENTCORE_REGION = "us-west-2"


class SharedServer(TypedDict):
    """An MCP server Collmbo calls on behalf of every user."""

    name: str
    url: str
    # Whether the files in the server's tool results go to the thread.
    upload_files: bool


class BearerServer(SharedServer):
    """A shared MCP server that takes a token Collmbo holds."""

    # The environment variable that holds the token.
    token_env: str


class OAuthServer(SharedServer):
    """An MCP server each user signs in to."""

    # The AgentCore Identity provider the sign-in goes through; empty when
    # none is named.
    agentcore_provider: str
    # The OAuth scopes the sign-in asks for.
    scopes: list[str]
    # What the server's requests carry besides the token.
    additional_headers: dict[str, str]


class McpConfig(TypedDict):
    """What the MCP configuration says."""

    no_auth_servers: list[SharedServer]
    bearer_servers: list[BearerServer]
    oauth_servers: list[OAuthServer]
    auth_session_duration_minutes: int
    workload_name: str
    agentcore_region: str
    oauth_callback_url: str
    # What of it cannot be used, for the operator to fix.
    problems: list[str]


def uploads_files(server: dict) -> bool:
    """
    Tell whether the files in a server's tool results go to the thread.

    Args:
        server (dict): The server, as configured.

    Returns:
        bool: True only when `upload_files` is true itself.
    """
    return server.get("upload_files") is True


def agentcore_provider(server: OAuthServer) -> str | ValueError:
    """
    Read the AgentCore Identity provider a server's sign-in goes through.

    Args:
        server (OAuthServer): The server.

    Returns:
        str | ValueError: The provider's name; or the error, returned rather
            than raised, when the server names none.
    """
    if not server["agentcore_provider"]:
        return ValueError(f"Invalid AgentCore provider for server: {server['name']}")
    return server["agentcore_provider"]


def scopes_of(server: dict) -> list[str]:
    """
    Read the OAuth scopes a server's sign-in asks for.

    Args:
        server (dict): The server, as configured.

    Returns:
        list[str]: The scopes, in order; empty when it names none.
    """
    scopes = server.get("scopes")
    if not isinstance(scopes, list):
        return []
    return [scope for scope in scopes if isinstance(scope, str)]


def headers_of(server: dict) -> dict[str, str]:
    """
    Read what the requests to a server carry besides the token.

    Args:
        server (dict): The server, as configured.

    Returns:
        dict[str, str]: The headers. YAML reads a value such as 2022-06-28 or
            1.5 as a date or a number, which is written back as text; a header
            with any other value is left out.
    """
    headers = server.get("additional_headers")
    if not isinstance(headers, Mapping):
        return {}
    texts = {name: header_text(value) for name, value in headers.items()}
    return {
        name: text
        for name, text in texts.items()
        if isinstance(name, str) and text is not None
    }


def header_text(value: object) -> str | None:
    """
    Write a header's value as text.

    Args:
        value (object): The value, as YAML read it.

    Returns:
        str | None: The text; None for a value no header can hold, and for a
            whole number longer than Python writes out.
    """
    if isinstance(value, bool) or not isinstance(value, str | int | float | date):
        return None
    try:
        return str(value)
    except ValueError:
        return None


def text_of(keys: Mapping, key: str, default: str = "") -> str:
    """
    Read a text of the configuration.

    Args:
        keys (Mapping): The configuration, or a server in it.
        key (str): The text's key.
        default (str): What stands for one that is not given.

    Returns:
        str: The text, or the default when there is none.
    """
    value = keys.get(key)
    return value if isinstance(value, str) and value else default


def server_problem(server: object) -> str | None:
    """
    Say what keeps a server from being used.

    Args:
        server (object): An entry of the configuration's servers.

    Returns:
        str | None: What is wrong with it; None for one that can be used.
    """
    if not isinstance(server, dict):
        return "it is not a mapping"
    for key in ("name", "url"):
        if not text_of(server, key):
            return f"it has no {key}"
    if server.get("auth_type") not in ("none", "bearer", "user_federation"):
        return "its auth_type is not none, bearer or user_federation"
    return None


def session_minutes(config: Mapping) -> int | None:
    """
    Read how long a session with an OAuth server lasts.

    Args:
        config (Mapping): The configuration.

    Returns:
        int | None: The minutes, the default when none are given; None when
            what is given is not a whole number above zero.
    """
    minutes = config.get("auth_session_duration_minutes")
    if minutes is None:
        return DEFAULT_AUTH_SESSION_DURATION_MINUTES
    if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes < 1:
        return None
    return minutes


def read_config(raw: object) -> McpConfig:
    """
    Read the MCP configuration.

    A key written without a value (`servers:`), which YAML reads as null,
    means the same as a key left out, whether of the file or of a server.

    Args:
        raw (object): What the file holds, as YAML reads it; None without a
            file.

    Returns:
        McpConfig: The configuration, with defaults for what is not given.
            What cannot be used is left out and told of.
    """
    config = raw if isinstance(raw, Mapping) else {}
    given = config.get("servers")
    entries = given if isinstance(given, list) else []
    problems = [
        *([] if raw is None or isinstance(raw, Mapping) else ["It is not a mapping"]),
        *([] if given is None or isinstance(given, list) else ["servers is no list"]),
        *(
            f"Server {place} is left out: {problem}"
            for place, entry in enumerate(entries, 1)
            if (problem := server_problem(entry)) is not None
        ),
    ]
    minutes = session_minutes(config)
    if minutes is None:
        minutes = DEFAULT_AUTH_SESSION_DURATION_MINUTES
        problems.append(
            "auth_session_duration_minutes is not a whole number above zero, so "
            f"it is {minutes}"
        )
    servers = [entry for entry in entries if server_problem(entry) is None]
    return {
        "no_auth_servers": [
            _shared_server(server)
            for server in servers
            if server["auth_type"] == "none"
        ],
        "bearer_servers": [
            {**_shared_server(server), "token_env": text_of(server, "token_env")}
            for server in servers
            if server["auth_type"] == "bearer"
        ],
        "oauth_servers": [
            {
                **_shared_server(server),
                "agentcore_provider": text_of(server, "agentcore_provider"),
                "scopes": scopes_of(server),
                "additional_headers": headers_of(server),
            }
            for server in servers
            if server["auth_type"] == "user_federation"
        ],
        "auth_session_duration_minutes": minutes,
        "workload_name": text_of(config, "workload_name", DEFAULT_WORKLOAD_NAME),
        "agentcore_region": text_of(
            config, "agentcore_region", DEFAULT_AGENTCORE_REGION
        ),
        "oauth_callback_url": text_of(config, "oauth_callback_url"),
        "problems": problems,
    }


def _shared_server(server: dict) -> SharedServer:
    return {
        "name": text_of(server, "name"),
        "url": text_of(server, "url"),
        "upload_files": uploads_files(server),
    }


def oauth_server_at(
    servers: Sequence[OAuthServer], index: int
) -> OAuthServer | ValueError:
    """
    Find an OAuth server by its place.

    Args:
        servers (Sequence[OAuthServer]): The OAuth servers.
        index (int): The place, from 0.

    Returns:
        OAuthServer | ValueError: The server; or the error, returned rather
            than raised, when there is none there.
    """
    if not 0 <= index < len(servers):
        return ValueError(f"There is no MCP server to sign in to at {index}")
    return servers[index]


def oauth_server_place(servers: Sequence[OAuthServer], name: str) -> int | None:
    """
    Find the place of an OAuth server by its name.

    Args:
        servers (Sequence[OAuthServer]): The OAuth servers.
        name (str): The name.

    Returns:
        int | None: The place of the first of that name, from 0; None when
            there is none.
    """
    return next((i for i, s in enumerate(servers) if s["name"] == name), None)


def build_bearer_headers(
    server: BearerServer, env: Mapping[str, str]
) -> dict[str, str] | None:
    """
    Build the Authorization header for a bearer MCP server.

    Args:
        server (BearerServer): Bearer server with a 'token_env' key naming the
            environment variable that holds the token.
        env (Mapping[str, str]): Environment mapping to resolve the token from.

    Returns:
        Optional[dict[str, str]]: A header dict with a bearer Authorization
        header, or None when the token cannot be resolved (missing 'token_env'
        or the named variable is unset/empty).
    """
    token_env = server.get("token_env")
    if not token_env:
        return None
    token = env.get(token_env)
    if not token:
        return None
    return {"Authorization": f"Bearer {token}"}
