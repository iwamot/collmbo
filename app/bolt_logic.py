"""
This module contains logic for handling Slack events and interactions.
"""

import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field

from cobito import (
    REPLY_FAILURE_TEXT,
    TIMEOUT_TEXT,
    determine_thread_ts_to_reply,
    is_post_in_dm,
    is_post_mentioned,
    is_retried_request,
)
from slack_bolt.authorization import AuthorizeResult
from slack_bolt.context.base_context import BaseContext
from slack_bolt.request.payload_utils import is_event

from app.litellm_logic import is_model_timeout
from app.tools_logic import UserFacingError


def should_skip_event(body: dict, payload: dict) -> bool:
    """
    Determine if the event should be skipped based on its type and subtype.

    Args:
        body (dict): The request body.
        payload (dict): The request payload.

    Returns:
        bool: True if the event should be skipped, False otherwise.
    """
    return (
        is_event(body)
        and payload.get("type") == "message"
        and payload.get("subtype") in ["message_changed", "message_deleted"]
    )


def why_to_skip(
    headers: Mapping[str, Sequence[str]], body: dict, payload: dict
) -> str | None:
    """
    Tell why a request from Slack is not to be handled, if it is not.

    Args:
        headers (Mapping[str, Sequence[str]]): The request's headers.
        body (dict): The request body.
        payload (dict): The request payload.

    Returns:
        str | None: What the request is, or None for one to handle.
    """
    if is_retried_request(headers):
        return "retried delivery"
    if should_skip_event(body, payload):
        return f"message event (subtype: {payload.get('subtype')})"
    return None


@dataclass(frozen=True)
class ReplyFailure:
    """A reply that failed: what the thread is told, and what the log is."""

    text: str
    reason: str
    # The logging level the reason is worth.
    level: int


def read_reply_failure(error: Exception) -> ReplyFailure:
    """
    Decide what is said of a reply that failed.

    Args:
        error (Exception): What the reply failed with.

    Returns:
        ReplyFailure: What to say. An error meant for the user says what they
            can do about it; any other stays in the log.
    """
    if is_model_timeout(error):
        return ReplyFailure(TIMEOUT_TEXT, "The model went quiet", logging.WARNING)
    text = str(error) if isinstance(error, UserFacingError) else REPLY_FAILURE_TEXT
    return ReplyFailure(text, "Failed to reply", logging.ERROR)


def is_asked_directly(payload: dict, *, bot_user_id: str) -> bool:
    """
    Tell whether a post turns to the bot itself.

    The bot answers every post in a thread it is part of, and people talk to
    each other there too. A mention or a DM leaves no doubt that whoever posted
    waits for the bot.

    Args:
        payload (dict): The Slack post payload.
        bot_user_id (str): The bot's own user ID.

    Returns:
        bool: True if the post mentions the bot or is in a DM with it.
    """
    return is_post_mentioned(bot_user_id, payload) or is_post_in_dm(payload)


def acting_user(context: BaseContext) -> str | None:
    """
    Tell who made the post or pressed the button Bolt hands over.

    Args:
        context (BaseContext): The Bolt context object.

    Returns:
        str | None: Their user ID; None when Bolt names nobody, as for some
            bots' posts.
    """
    return context.actor_user_id or context.user_id or None


@dataclass(frozen=True)
class Post:
    """A post someone made, and the thread its answer goes into."""

    channel_id: str
    ts: str
    thread_ts: str
    user_id: str


def read_post(payload: dict, *, user_id: str | None) -> Post | None:
    """
    Read a post as one to answer.

    Args:
        payload (dict): The Slack post payload.
        user_id (str | None): Who made it, if anybody.

    Returns:
        Post | None: The post; None when it does not say where it was made, or
            nobody made it, so there is nobody to answer.
    """
    channel_id, ts = payload.get("channel"), payload.get("ts")
    thread_ts = determine_thread_ts_to_reply(payload)
    if not (isinstance(channel_id, str) and isinstance(ts, str)):
        return None
    if thread_ts is None or user_id is None:
        return None
    return Post(channel_id=channel_id, ts=ts, thread_ts=thread_ts, user_id=user_id)


@dataclass(frozen=True)
class Bot:
    """Collmbo as Slack knows it."""

    user_id: str
    # It is not to be shown.
    token: str = field(repr=False)
    # What the token may do; None when Slack does not say.
    scopes: Collection[str] | None


def read_bot(authorized: AuthorizeResult | None) -> Bot | ValueError:
    """
    Read whose the bot token is.

    Args:
        authorized (AuthorizeResult | None): What Slack said of the token.

    Returns:
        Bot | ValueError: Collmbo; or the error, returned rather than raised,
            when Slack did not name a bot and its token.
    """
    if authorized is None or not authorized.bot_user_id or not authorized.bot_token:
        return ValueError("Slack did not say which bot Collmbo is")
    return Bot(
        user_id=authorized.bot_user_id,
        token=authorized.bot_token,
        scopes=authorized.bot_scopes,
    )


def bot_of(context: BaseContext) -> Bot | ValueError:
    """
    Read from a Bolt context who Collmbo is.

    Args:
        context (BaseContext): The Bolt context object.

    Returns:
        Bot | ValueError: Collmbo; or the error, returned rather than raised,
            when the context was not authorized as a bot.
    """
    return read_bot(context.authorize_result)


def is_to_be_answered(told: bool | Exception) -> bool:
    """
    Tell whether to answer a post by what was told of whom it is for.

    Args:
        told (bool | Exception): Whether it is for the bot, or what telling
            that failed with.

    Returns:
        bool: True only when it was told to be for the bot. A post nothing
            could be told of may well be among people, where an answer would
            be noise.
    """
    return told is True
