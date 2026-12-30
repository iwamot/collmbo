"""
What a conversation is made of.
"""

import logging

from cobito import (
    FileCache,
    FileToFetch,
    ParentMentions,
    determine_thread_ts_to_reply,
    fetch_files,
    is_addressed_to_bot,
)
from slack_sdk.web.async_client import AsyncWebClient

from app.attempt import attempt
from app.bolt_logic import is_to_be_answered
from app.message_logic import FileBlock, build_file_block

# Whether each thread's parent post mentions the bot, kept for the life of the
# process.
_parent_mentions = ParentMentions()


async def is_for_bot(
    client: AsyncWebClient, payload: dict, *, channel_id: str, bot_user_id: str
) -> bool:
    """
    Tell whether a post is for the bot to answer.

    Only a post that neither mentions the bot nor is in a DM has anything
    looked up, so when that fails, it may well be in a thread among people,
    where a note would be noise: it is taken as not for the bot. In the bot's
    own thread, a person can mention the bot to be answered.

    Args:
        client (AsyncWebClient): The Slack AsyncWebClient instance.
        payload (dict): The Slack post payload.
        channel_id (str): The channel of the post.
        bot_user_id (str): Collmbo's own user ID.

    Returns:
        bool: True if the post is for the bot.
    """
    told = await attempt(
        lambda: is_addressed_to_bot(
            client,
            payload,
            channel_id=channel_id,
            bot_user_id=bot_user_id,
            parent_mentions=_parent_mentions,
        ),
        failure=(
            "Could not tell whether a post is meant for the bot, so it is "
            "left unanswered (channel: %s, thread: %s)"
        ),
        about=[channel_id, determine_thread_ts_to_reply(payload)],
        level=logging.ERROR,
    )
    return is_to_be_answered(told)


async def fetch_file_blocks_for_selections(
    bot_token: str,
    selections: list[FileToFetch],
    file_cache: FileCache | None,
) -> dict[str, FileBlock]:
    """
    Download the selected files.

    Args:
        bot_token (str): The bot token, for downloading files.
        selections (list[FileToFetch]): The files that survived the trim.
        file_cache (FileCache | None): The copies of files to look in before
            downloading them.

    Returns:
        dict[str, FileBlock]: Content items keyed by Slack file ID.
    """
    return await fetch_files(
        selections, bot_token=bot_token, build=build_file_block, cache=file_cache
    )
