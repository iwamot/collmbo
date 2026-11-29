"""
Pure logic for cutting a thread down to what one request payload holds.

`slack_file_logic` decides which files are eligible at all; this module
decides which of them, and which replies, survive once the whole payload has
to fit. It works from Slack's size metadata rather than the files themselves,
so what it discards is never downloaded.
"""

import json
from collections.abc import Mapping

from app.message_logic import build_reply_text
from app.slack_file_logic import FileToFetch

# What Collmbo lets one payload reach. Bedrock Converse refuses a request
# whose whole body passes 32,000,000 bytes (measured 2026-08-26, the same
# boundary on nova-lite and claude-haiku-4-5). The 2,000,000 between that and
# this also holds what is not counted here — the system prompt, the tool
# definitions, and the cache points — and closing it would win nothing: a
# thread carrying this much already takes long enough to transfer that the
# last two megabytes make no odds, and a round number is easier to keep in
# mind than a tight one.
MAX_PAYLOAD_BYTES = 30_000_000

# Added to each file's encoded length for the JSON around it. LiteLLM sends
# Bedrock a file as a Converse block rather than the item Collmbo builds, and
# names a document after its content rather than its file name, so the
# largest is an xlsx document block at 110 bytes; an image block is 54. The
# item Collmbo builds is what other providers receive, and runs longer — a
# docx item is 150 bytes before its file name — but their request ceilings
# are not this budget's to keep.
_FILE_BLOCK_OVERHEAD = 128

# Added to each reply's text for the role, the content list, and the commas,
# which come to 57 bytes for a user message and 34 for an assistant one.
_MESSAGE_OVERHEAD = 64


def file_payload_bytes(size: int) -> int:
    """
    Say what a file of this size costs the payload.

    The request carries base64, which grows 4/3 and pads to a multiple of
    four.

    Args:
        size (int): The file's size in bytes, from Slack's metadata.

    Returns:
        int: The bytes the file's content block adds to the payload.
    """
    return 4 * ((size + 2) // 3) + _FILE_BLOCK_OVERHEAD


def reply_payload_bytes(
    reply: dict,
    *,
    bot_user_id: str | None,
    redact_patterns: list[tuple[str, str]],
    redaction_enabled: bool,
    display_names: Mapping[str, str],
) -> int:
    """
    Say what a reply's text costs the payload.

    `json.dumps` is what LiteLLM encodes the request with, so quoting and
    escaping count as they will travel — a Japanese character leaves as six
    ASCII bytes, not three. The text is the one `build_reply_text` sends,
    because what the payload carries is not what Slack stores: a reply is
    read from its blocks, where a table comes back a table and not the
    summary line Slack left in its `text`, and a person's `*bold*` leaves
    as `**bold**`, growing a reply written mostly in emphasis by half again.

    Args:
        reply (dict): A Slack reply.
        bot_user_id (str | None): The bot's own user ID.
        redact_patterns (list[tuple[str, str]]): (regex, replacement) pairs.
        redaction_enabled (bool): Whether to apply the patterns.
        display_names (Mapping[str, str]): Names by Slack ID, so that what
            is counted is the text as it will be sent — a name is rarely
            the length of the ID it stands in for.

    Returns:
        int: The bytes the reply's message adds to the payload.
    """
    text = build_reply_text(
        reply,
        bot_user_id,
        redact_patterns=redact_patterns,
        redaction_enabled=redaction_enabled,
        display_names=display_names,
    )
    return len(json.dumps(text)) + _MESSAGE_OVERHEAD


def compact_to_payload_budget(
    replies: list[dict],
    selections: list[FileToFetch],
    *,
    bot_user_id: str | None,
    redact_patterns: list[tuple[str, str]],
    redaction_enabled: bool,
    display_names: Mapping[str, str],
    max_payload_bytes: int,
) -> tuple[list[dict], list[FileToFetch]]:
    """
    Drop from the oldest end until the thread fits one payload.

    An attachment goes before the message carrying it, and the oldest message
    is emptied before a newer one is touched: the oldest message's last
    attachment first, then the rest of them backwards, then the message
    itself, then on to the next-oldest. A thread loses its old pictures
    before it loses anything anyone said, and loses the oldest of what was
    said before the newest. A file that a newer message also carries is
    not one of the older message's to give up; it stays with the newer one.

    Taking a message's attachments from the end reads its `files` array as
    the order they were attached in, on the view that what someone attached
    first is what they meant most. Slack does not document that order; a
    message posted with three attachments carried them in the order they
    went up, oldest `created` first (measured 2026-08-26, attached one at a
    time). Several picked at once was not part of that, and where the array
    turns out not to follow attachment order, which of a message's
    attachments goes is arbitrary rather than wrong.

    The last remaining reply is never dropped — it carries the post being
    answered — though its own attachments still are. Its text alone always
    fits: Slack truncates a message at 40,000 characters, which is far short
    of the budget even at six bytes each.

    Args:
        replies (list[dict]): Slack replies in chronological order.
        selections (list[FileToFetch]): The files eligible for download.
        bot_user_id (str | None): The bot's own user ID.
        redact_patterns (list[tuple[str, str]]): (regex, replacement) pairs.
        redaction_enabled (bool): Whether to apply the patterns.
        display_names (Mapping[str, str]): Names by Slack ID.
        max_payload_bytes (int): The ceiling for the whole payload
            (`MAX_PAYLOAD_BYTES`).

    Returns:
        tuple[list[dict], list[FileToFetch]]: The replies that survive, in
            chronological order, and the files still worth downloading.
    """
    sizes = _file_sizes_by_id(replies)
    kept_replies = list(replies)
    kept_files = list(selections)
    text_bytes = [
        reply_payload_bytes(
            reply,
            bot_user_id=bot_user_id,
            redact_patterns=redact_patterns,
            redaction_enabled=redaction_enabled,
            display_names=display_names,
        )
        for reply in replies
    ]
    while True:
        total = sum(text_bytes[len(replies) - len(kept_replies) :]) + _attached_bytes(
            kept_replies, kept_files, sizes
        )
        if total <= max_payload_bytes:
            break
        if _drop_last_file_of(kept_replies[0], kept_replies[1:], kept_files):
            continue
        if len(kept_replies) == 1:
            break
        kept_replies.pop(0)
    return kept_replies, kept_files


def _attached_bytes(
    replies: list[dict], kept_files: list[FileToFetch], sizes: Mapping[str, int]
) -> int:
    """
    Count the files the way `build_reply_messages` attaches them.

    A downloaded file goes into every message that lists it, so a file that
    several replies carry costs the payload once per reply.
    """
    kept_ids = {selection.file_id for selection in kept_files}
    return sum(
        file_payload_bytes(sizes.get(file_id, 0))
        for reply in replies
        for file_id in _file_ids_of(reply)
        if file_id in kept_ids
    )


def _drop_last_file_of(
    reply: dict, newer_replies: list[dict], kept_files: list[FileToFetch]
) -> bool:
    """
    Drop the reply's last still-kept attachment, if it has one of its own.

    A file that a newer reply also carries is left alone: the download feeds
    every message listing it, so dropping it here would take it from the
    newer reply too. It leaves this reply's cost when the reply itself goes.
    """
    newer_ids = {file_id for newer in newer_replies for file_id in _file_ids_of(newer)}
    for file_id in reversed(_file_ids_of(reply)):
        if file_id in newer_ids:
            continue
        matching = [s for s in kept_files if s.file_id == file_id]
        if matching:
            for selection in matching:
                kept_files.remove(selection)
            return True
    return False


def _file_ids_of(reply: dict) -> list[str]:
    files = reply.get("files")
    if not isinstance(files, list):
        return []
    return [
        file["id"]
        for file in files
        if isinstance(file, dict) and isinstance(file.get("id"), str)
    ]


def _file_sizes_by_id(replies: list[dict]) -> dict[str, int]:
    sizes: dict[str, int] = {}
    for reply in replies:
        for file in reply.get("files") or []:
            if not isinstance(file, dict):
                continue
            file_id = file.get("id")
            size = file.get("size")
            if isinstance(file_id, str) and isinstance(size, int):
                sizes[file_id] = size
    return sizes
