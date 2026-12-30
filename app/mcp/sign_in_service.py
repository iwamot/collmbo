"""
A person's sign-in to an MCP server.
"""

import asyncio
import contextlib
import logging
from collections.abc import Generator
from contextlib import contextmanager

from app.mcp.agentcore_logic import (
    OAuthPollingCancelled,
    OAuthPollingTimedOut,
)
from app.mcp.oauth_tools_logic import OAUTH_URL_PROCESSING
from app.mcp.sign_in_logic import SignInPrompt, prompts_of

logger = logging.getLogger(__name__)


class SignIn:
    """
    One sign-in of a person to a server, from the press of Enable on.

    It is under way until it ends or is cancelled, and one that was cancelled
    stays so, however far it had got. What it shows the person is its own, so
    it goes when the sign-in does.
    """

    def __init__(self) -> None:
        self._prompt = SignInPrompt(OAUTH_URL_PROCESSING)
        self._cancelled = asyncio.Event()
        self._ended = False

    @property
    def cancelled(self) -> bool:
        """Whether the sign-in was cancelled."""
        return self._cancelled.is_set()

    @property
    def prompt(self) -> SignInPrompt | None:
        """What the person is shown; None once the sign-in is over."""
        return None if self._ended or self.cancelled else self._prompt

    def show(self, prompt: SignInPrompt) -> None:
        """Have the person shown something else, while the sign-in lasts."""
        self._prompt = prompt

    def cancel(self) -> None:
        """Cancel the sign-in."""
        self._cancelled.set()

    def end(self) -> None:
        """End the sign-in."""
        self._ended = True

    async def wait_for_cancel(self, seconds: float) -> None:
        """
        Wait until the sign-in is cancelled or the time runs out.

        Args:
            seconds (float): How long to wait at most.
        """
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(seconds):
                await self._cancelled.wait()


# The latest sign-in of each person to each server, under way or not.
_latest: dict[tuple[str, str], SignIn] = {}


def sign_in_prompts(user_id: str) -> dict[str, SignInPrompt]:
    """
    Get what a person is shown of the sign-ins they have under way.

    Args:
        user_id (str): User ID.

    Returns:
        dict[str, SignInPrompt]: What is shown, by server name.
    """
    return prompts_of({key: one.prompt for key, one in _latest.items()}, user_id)


def cancel_sign_in(user_id: str, server_name: str) -> None:
    """
    Cancel a person's sign-in to a server, if one is under way.

    Args:
        user_id (str): User ID.
        server_name (str): Server name.
    """
    sign_in = _latest.get((user_id, server_name))
    if sign_in is not None:
        sign_in.cancel()


def cancel_all_sign_ins() -> None:
    """Cancel every sign-in under way."""
    for sign_in in _latest.values():
        sign_in.cancel()


@contextmanager
def sign_in_under_way(user_id: str, server_name: str) -> Generator[SignIn]:
    """
    Have a person's sign-in to a server under way while the body runs, in
    place of one still under way.

    Args:
        user_id (str): User ID.
        server_name (str): Server name.

    Yields:
        SignIn: The sign-in.
    """
    cancel_sign_in(user_id, server_name)
    sign_in = _latest[user_id, server_name] = SignIn()
    try:
        yield sign_in
    finally:
        sign_in.end()


@contextmanager
def not_signing_in_allowed(sign_in: SignIn, server_name: str) -> Generator[None]:
    """
    Have the body just end when the person does not sign in.

    A person who cancels or does not sign in in time is no failure, and
    neither is what fails once they have cancelled.

    Args:
        sign_in (SignIn): The sign-in the body waits for.
        server_name (str): Server name.
    """
    try:
        yield
    except (OAuthPollingCancelled, OAuthPollingTimedOut) as error:
        logger.info("The person did not sign in to %s: %r", server_name, error)
    except Exception as error:
        if not sign_in.cancelled:
            raise
        logger.info("The person did not sign in to %s: %r", server_name, error)
