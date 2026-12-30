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

from app.message_logic import FileBlock, build_file_block

logger = logging.getLogger(__name__)

# Whether each thread's parent post mentions the bot, kept for the life of the
# process.
_parent_mentions = ParentMentions()


async def is_for_bot(
    client: AsyncWebClient, payload: dict, *, channel_id: str, bot_user_id: str | None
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
        bot_user_id (str | None): Collmbo's own user ID.

    Returns:
        bool: True if the post is for the bot.
    """
    try:
        return await is_addressed_to_bot(
            client,
            payload,
            channel_id=channel_id,
            bot_user_id=bot_user_id,
            parent_mentions=_parent_mentions,
        )
    except Exception:
        logger.exception(
            "Could not tell whether a post is meant for the bot, so it is "
            "left unanswered (channel: %s, thread: %s)",
            channel_id,
            determine_thread_ts_to_reply(payload),
        )
        return False


async def fetch_file_blocks_for_selections(
    bot_token: str | None,
    selections: list[FileToFetch],
    file_cache: FileCache | None,
) -> dict[str, FileBlock]:
    """
    Download the selected files.

    Args:
        bot_token (str | None): The bot token, for downloading files.
        selections (list[FileToFetch]): The files that survived the trim.
        file_cache (FileCache | None): The copies of files to look in before
            downloading them.

    Returns:
        dict[str, FileBlock]: Content items keyed by Slack file ID.
    """
    if not selections:
        return {}
    if bot_token is None:
        raise ValueError("bot_token cannot be None")
    return await fetch_files(
        selections, bot_token=bot_token, build=build_file_block, cache=file_cache
    )
