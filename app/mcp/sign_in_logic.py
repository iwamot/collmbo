"""
Logic functions for what a sign-in to an MCP server shows.
"""

from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class SignInPrompt:
    """What a person signing in to a server is shown."""

    # The link they sign in with, or what stands for it.
    url: str
    # The code to type once they have.
    code: str = ""


def prompts_of(
    prompts: Mapping[tuple[str, str], SignInPrompt | None], user_id: str
) -> dict[str, SignInPrompt]:
    """
    Pick what a person is shown of their sign-ins.

    Args:
        prompts (Mapping[tuple[str, str], SignInPrompt | None]): What every
            sign-in shows, by user ID and server name; None for one that is
            over.
        user_id (str): The user ID.

    Returns:
        dict[str, SignInPrompt]: What the person's sign-ins show, by server
            name.
    """
    return {
        server_name: prompt
        for (of_user, server_name), prompt in prompts.items()
        if of_user == user_id and prompt is not None
    }
