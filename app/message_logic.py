"""
This module contains functions to handle message logic.
"""

from collections.abc import Mapping
from dataclasses import dataclass

import cobito
from cobito import CONVERSE_FORMATS, FileToFetch, Masks, Modality, is_bot_reply
from slack_as_markdown import mrkdwn_as_markdown

# The MIME type a content item's data URL declares, where it is not the
# format's own. LiteLLM's Bedrock conversion reads a base64 data URL's format
# from the subtype after `video/`, and knows these five formats only by their
# file extensions, so `video/quicktime` would be refused where `video/mov` is
# sent as a `mov` video.
_DATA_URL_MIME_TYPES: dict[str, str] = {
    "mkv": "video/mkv",
    "mov": "video/mov",
    "flv": "video/flv",
    "wmv": "video/wmv",
    "three_gp": "video/3gp",
}

# The modality names FILE_INPUT_MODALITIES accepts; looking a token up here
# narrows it from str to Modality.
_MODALITY_BY_NAME: dict[str, Modality] = {
    "image": "image",
    "document": "document",
    "video": "video",
}


# What the JSON around one file's content item adds to the request, at most,
# for `cobito.compact_to_payload_budget`. LiteLLM sends
# Bedrock a file as a Converse block rather than the item Collmbo builds, and
# names a document after its content rather than its file name, so the
# largest is an xlsx document block at 110 bytes; an image block is 54. The
# item Collmbo builds is what other providers receive, and runs longer — a
# docx item is 150 bytes before its file name — but their request ceilings
# are not this budget's to keep.
FILE_BLOCK_OVERHEAD_BYTES = 128


@dataclass(frozen=True)
class FileBlock:
    """A downloaded file as a LiteLLM content item, with its modality."""

    modality: Modality
    item: dict


def _filled_in(template: str, bot_user_id: str | None) -> str:
    """Put the bot's user ID in the template; other braces stay as written."""
    try:
        return template.format(bot_user_id=bot_user_id)
    except ValueError, LookupError, AttributeError, TypeError, MemoryError:
        return template.replace("{bot_user_id}", str(bot_user_id))


def build_system_message(
    system_prompt_template: str,
    bot_user_id: str | None,
    prompt_caching_enabled: bool,
    prompt_caching_ttl: str | None = None,
) -> dict:
    """
    Build the system message for the bot.

    Args:
        - system_prompt_template (str): The template for the system prompt.
        - bot_user_id (Optional[str]): The bot's user ID.
        - prompt_caching_enabled (bool): Flag indicating if prompt caching is enabled.
        - prompt_caching_ttl (Optional[str]): TTL for prompt caching (e.g., "5m", "1h").

    Returns:
        - dict: The system message as a dictionary with "role" and "content" keys.
    """
    system_text = _filled_in(system_prompt_template, bot_user_id)
    # The template is written in Slack's mrkdwn, as messages are. Replies are
    # posted as Markdown, so it is read as Markdown: the formatting it asks
    # for is the formatting Slack renders.
    system_text = mrkdwn_as_markdown(system_text)
    content: list[dict[str, str | dict]] = [
        {
            "type": "text",
            "text": system_text,
        }
    ]
    if prompt_caching_enabled:
        cache_control: dict[str, str] = {"type": "ephemeral"}
        if prompt_caching_ttl:
            cache_control["ttl"] = prompt_caching_ttl
        content[0]["cache_control"] = cache_control
    return {
        "role": "system",
        "content": content,
    }


def build_assistant_message(text: str = "") -> dict:
    """
    Build the assistant message for the bot.

    Args:
        - text (str): The text message from the assistant.

    Returns:
        - dict: The assistant message as a dictionary with "role" and "content" keys.
    """
    return {"role": "assistant", "content": text}


def build_user_message(content: list[dict]) -> dict:
    """
    Build the user message.

    Args:
        - content (list[dict]): The content of the user message.

    Returns:
        - dict: The user message as a dictionary with "role" and "content" keys.
    """
    return {"role": "user", "content": content}


def build_tool_message(*, tool_call_id: str, name: str, content: str) -> dict:
    """
    Build the tool message.

    Args:
        - tool_call_id (str): The ID of the tool call.
        - name (str): The name of the tool.
        - content (str): The content of the tool message.

    Returns:
        - dict: The tool message with "tool_call_id", "role", "name", and "content".
    """
    return {
        "tool_call_id": tool_call_id,
        "role": "tool",
        "name": name,
        "content": content,
    }


def build_reply_text(
    reply: dict,
    bot_user_id: str | None,
    *,
    masks: Masks,
    display_names: Mapping[str, str],
) -> str:
    """
    Read a reply in the thread as the text the model receives.

    The reply is read as cobito reads it (`cobito.build_reply_text`), with
    the masks applied to its words and file names before its
    speaker and names are put in, so that they reach everything the model
    reads.

    Args:
        reply (dict): A message from the thread.
        bot_user_id (str | None): The bot's user ID.
        masks (Masks): What is masked, each pattern with what stands in for it.
        display_names (Mapping[str, str]): Names by Slack ID.

    Returns:
        str: The reply's text, behind its sender's name unless the bot sent
            it.
    """
    return cobito.build_reply_text(
        reply,
        bot_user_id=bot_user_id,
        display_names=display_names,
        masks=masks,
    )


def masks_to_apply(patterns: Masks, *, enabled: bool) -> Masks:
    """
    Tell what is masked in what the model reads.

    Args:
        patterns (Masks): The patterns, each with what stands in for what it
            finds.
        enabled (bool): Whether redaction is on.

    Returns:
        Masks: The patterns, or none when redaction is off.
    """
    return patterns if enabled else ()


def build_reply_messages(
    replies: list[dict],
    bot_user_id: str | None,
    *,
    file_blocks_by_id: Mapping[str, FileBlock],
    masks: Masks,
    display_names: Mapping[str, str],
) -> list[dict]:
    """
    Turn the thread's replies into the conversation the model is given.

    The bot's trailing posts (a loading reply among them, or the opening of
    another answer) are dropped: they are nothing to answer, and a
    conversation that ends on an assistant message is refused by models that
    take no assistant prefill, Claude Sonnet 4.6 among them. The bot's own
    replies become assistant messages, and everyone else's become user
    messages carrying the reply's text and the files downloaded for it:
    documents ahead of the text, because Bedrock Converse refuses a cache
    point right after a document and the cache point goes on a message's last
    item, and images and videos behind it. What opens the answer to a request
    from outside Slack is the bot's post but not its words
    (`cobito.is_bot_reply`), so it becomes a user message with no name in
    front, and is skipped when it says nothing, since a blank text item is
    refused.

    Args:
        replies (list[dict]): Slack replies in chronological order.
        bot_user_id (str | None): The bot's user ID.
        file_blocks_by_id (Mapping[str, FileBlock]): Downloaded files by
            Slack file ID.
        masks (Masks): What is masked, each pattern with what stands in for it.
        display_names (Mapping[str, str]): Names by Slack ID.

    Returns:
        list[dict]: The messages, in chronological order.
    """
    end = len(replies)
    if bot_user_id is not None:
        while end and replies[end - 1].get("user") == bot_user_id:
            end -= 1
    messages: list[dict] = []
    for reply in replies[:end]:
        text = build_reply_text(
            reply,
            bot_user_id,
            masks=masks,
            display_names=display_names,
        )
        if is_bot_reply(reply, bot_user_id):
            messages.append(build_assistant_message(text))
            continue
        if not text.strip():
            continue
        documents, media = _file_items_of(reply, file_blocks_by_id)
        messages.append(
            build_user_message([*documents, {"type": "text", "text": text}, *media])
        )
    return messages


def _file_items_of(
    reply: dict, file_blocks_by_id: Mapping[str, FileBlock]
) -> tuple[list[dict], list[dict]]:
    """
    Find the content items downloaded for a reply's files.

    Args:
        reply (dict): A Slack reply.
        file_blocks_by_id (Mapping[str, FileBlock]): Downloaded files by
            Slack file ID.

    Returns:
        tuple[list[dict], list[dict]]: The document items, then the image
            and video items, each in the order the reply lists its files.
    """
    documents: list[dict] = []
    media: list[dict] = []
    files = reply.get("files")
    if not isinstance(files, list):
        return documents, media
    for file in files:
        if not isinstance(file, dict):
            continue
        file_id = file.get("id")
        if not isinstance(file_id, str):
            continue
        block = file_blocks_by_id.get(file_id)
        if block is None:
            continue
        if block.modality == "document":
            documents.append(block.item)
        else:
            media.append(block.item)
    return documents, media


def build_file_block(selection: FileToFetch, data_base64: str) -> FileBlock:
    """
    Shape a downloaded file into the content item its modality calls for.

    An image goes as an `image_url` item; a document or a video as a `file`
    item, which LiteLLM tells apart by the MIME type its data URL declares.

    Args:
        selection (FileToFetch): The file, as selected for download.
        data_base64 (str): The downloaded content, base64-encoded.

    Returns:
        FileBlock: The content item, with the file's modality.
    """
    _, (own_type, *_) = CONVERSE_FORMATS.get(
        selection.format, (None, ("application/octet-stream",))
    )
    mime_type = _DATA_URL_MIME_TYPES.get(selection.format, own_type)
    data_url = f"data:{mime_type};base64,{data_base64}"
    if selection.modality == "image":
        item: dict = {"type": "image_url", "image_url": {"url": data_url}}
    else:
        item = {
            "type": "file",
            "file": {
                "filename": selection.name or "unnamed",
                "file_data": data_url,
            },
        }
    return FileBlock(modality=selection.modality, item=item)


def with_cache_points(
    messages: list[dict],
    *,
    prompt_caching_enabled: bool,
    prompt_caching_ttl: str | None = None,
) -> list[dict]:
    """
    Put cache points on the last two user messages, when there are two.

    Args:
        messages (list[dict]): The messages.
        prompt_caching_enabled (bool): Whether prompt caching is enabled.
        prompt_caching_ttl (str | None): TTL for prompt caching (e.g., "5m", "1h").

    Returns:
        list[dict]: The messages, the last content item of each of the two
            marked; one without such an item is left as it is.
    """
    user_indexes = [i for i, m in enumerate(messages) if m.get("role") == "user"]
    if not (prompt_caching_enabled and len(user_indexes) >= 2):
        return list(messages)
    cache_control: dict[str, str] = {"type": "ephemeral"}
    if prompt_caching_ttl:
        cache_control["ttl"] = prompt_caching_ttl
    marked = list(messages)
    for i in user_indexes[-2:]:
        match messages[i].get("content"):
            case [*others, dict(last)]:
                marked[i] = {
                    **messages[i],
                    "content": [*others, {**last, "cache_control": cache_control}],
                }
    return marked


def build_conversation_messages(
    replies: list[dict],
    *,
    bot_user_id: str | None,
    file_blocks: Mapping[str, FileBlock],
    display_names: Mapping[str, str],
    system_prompt_template: str,
    masks: Masks,
    prompt_caching_enabled: bool,
    prompt_caching_ttl: str | None,
) -> list[dict]:
    """
    Build the messages the model is given for these replies.

    Args:
        replies (list[dict]): The replies to send, in chronological order.
        bot_user_id (str | None): The bot's user ID.
        file_blocks (Mapping[str, FileBlock]): Downloaded files by Slack file ID.
        display_names (Mapping[str, str]): Names by Slack ID.
        system_prompt_template (str): The template for the system prompt.
        masks (Masks): What is masked, each pattern with what stands in for it.
        prompt_caching_enabled (bool): Whether prompt caching is enabled.
        prompt_caching_ttl (str | None): TTL for prompt caching (e.g., "5m", "1h").

    Returns:
        list[dict]: The system message followed by the conversation.
    """
    system_message = build_system_message(
        system_prompt_template=system_prompt_template,
        bot_user_id=bot_user_id,
        prompt_caching_enabled=prompt_caching_enabled,
        prompt_caching_ttl=prompt_caching_ttl,
    )
    reply_messages = build_reply_messages(
        replies,
        bot_user_id,
        file_blocks_by_id=file_blocks,
        masks=masks,
        display_names=display_names,
    )
    return with_cache_points(
        [system_message, *reply_messages],
        prompt_caching_enabled=prompt_caching_enabled,
        prompt_caching_ttl=prompt_caching_ttl,
    )
