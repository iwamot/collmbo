"""
People's sessions with OAuth-authenticated MCP servers, kept for the life of
the process.
"""

from collections.abc import Mapping

from app.mcp.oauth_tools_logic import Session, find_session, sessions_of


class OAuthSessions:
    """
    Who is signed in to which server.

    A session is changed in place: it stays the one that a caller found.
    """

    def __init__(self) -> None:
        self._by_user: dict[str, dict[str, Session]] = {}

    def all(self) -> Mapping[str, dict[str, Session]]:
        """The sessions of everyone, by user ID and server name."""
        return self._by_user

    def of(self, user_id: str) -> dict[str, Session]:
        """The sessions of a person, by server name."""
        return sessions_of(self._by_user, user_id)

    def find(self, user_id: str, server_name: str) -> Session | None:
        """A person's session with a server; None if there is none."""
        return find_session(self._by_user, user_id, server_name)

    def put(self, user_id: str, server_name: str, session: Session) -> None:
        """Keep a person's session with a server."""
        self._by_user.setdefault(user_id, {})[server_name] = session

    def clear(self, user_id: str, server_name: str) -> None:
        """Forget a person's session with a server, if there is one."""
        sessions_of(self._by_user, user_id).pop(server_name, None)


oauth_sessions = OAuthSessions()
