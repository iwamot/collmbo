"""
People's sessions with OAuth-authenticated MCP servers, kept for the life of
the process.
"""

from collections.abc import Mapping

from app.mcp.oauth_tools_logic import find_session


class OAuthSessions:
    """
    Who is signed in to which server.

    A session is a dict with its token and when it expires, and with its tools
    and when they are due.
    """

    def __init__(self) -> None:
        self._by_user: dict[str, dict[str, dict]] = {}

    def all(self) -> Mapping[str, dict[str, dict]]:
        """The sessions of everyone, by user ID and server name."""
        return self._by_user

    def of(self, user_id: str) -> dict[str, dict]:
        """The sessions of a person, by server name."""
        return self._by_user.get(user_id, {})

    def find(self, user_id: str, server_name: str) -> dict:
        """A person's session with a server; an empty dict if there is none."""
        return find_session(self._by_user, user_id, server_name)

    def put(self, user_id: str, server_name: str, session: dict) -> None:
        """Keep a person's session with a server."""
        self._by_user.setdefault(user_id, {})[server_name] = session

    def clear(self, user_id: str, server_name: str) -> None:
        """Forget a person's session with a server, if there is one."""
        self._by_user.get(user_id, {}).pop(server_name, None)

    def discard(self, user_id: str, server_name: str, session: dict) -> None:
        """
        Forget this session, and no other.

        Whoever waited for the server with it may find that the person has
        signed in again since, which is a session of its own.
        """
        if self.find(user_id, server_name) is session:
            self.clear(user_id, server_name)


oauth_sessions = OAuthSessions()
