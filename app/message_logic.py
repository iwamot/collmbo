"""
This module contains functions to handle message logic.
"""

import base64
import re

from slack_as_markdown import message_as_markdown, mrkdwn_as_markdown


def is_reply_from_bot(reply: dict, bot_user_id: str | None) -> bool:
    """
    Check if a reply was posted by this bot.

    Replies with the `bot_message` subtype (incoming webhooks, classic bots) carry no `user` key,
    only `username` and `bot_id`, so the key is read with `.get()`.

    Args:
        - reply (dict): The Slack reply.
        - bot_user_id (Optional[str]): The bot's user ID.

    Returns:
        - bool: True if the reply is from this bot, False otherwise.
    """
    return reply.get("user") == bot_user_id


def is_last_marker_reply(
    *,
    reply: dict,
    bot_user_id: str | None,
    marker_text: str,
) -> bool:
    """
    Check if the reply is the last marker reply.

    Args:
        - reply (dict): The reply dictionary.
        - bot_user_id (Optional[str]): The bot's user ID.
        - marker_text (str): The marker text to check.

    Returns:
        - bool: True if the reply is the last marker reply, False otherwise.
    """
    return reply.get("user") == bot_user_id and marker_text in reply.get("text", "")


def filter_replies_after_last_marker(
    *,
    replies: list[dict],
    bot_user_id: str | None,
    marker_text: str,
) -> list[dict]:
    """
    Filter replies to only include those after the last marker reply.

    Args:
        - replies (list[dict]): The list of replies.
        - bot_user_id (Optional[str]): The bot's user ID.
        - marker_text (str): The marker text to check.

    Returns:
        - list[dict]: The filtered list of replies.
    """
    for i, reply in enumerate(reversed(replies)):
        if is_last_marker_reply(
            reply=reply,
            bot_user_id=bot_user_id,
            marker_text=marker_text,
        ):
            new_start = len(replies) - i
            return replies[new_start:]
    return replies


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
    system_text = system_prompt_template.format(bot_user_id=bot_user_id)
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


def build_image_url_item(mime_type: str, image_bytes: bytes) -> dict:
    """
    Build an image URL item for the bot.

    Args:
        - mime_type (str): The MIME type of the image.
        - image_bytes (bytes): The image data in bytes.

    Returns:
        - dict: The image URL content as a dictionary with "type" and "image_url".
    """
    encoded_image = base64.b64encode(image_bytes).decode("utf-8")
    return {
        "type": "image_url",
        "image_url": {"url": f"data:{mime_type};base64,{encoded_image}"},
    }


def build_pdf_file_item(filename: str | None, pdf_bytes: bytes) -> dict:
    """
    Build a PDF file item for the bot.

    Args:
        - filename (Optional[str]): The name of the PDF file.
        - pdf_bytes (bytes): The PDF data in bytes.

    Returns:
        - dict: The PDF file content as a dictionary with "type" and "file".
    """
    encoded_pdf = base64.b64encode(pdf_bytes).decode("utf-8")
    return {
        "type": "file",
        "file": {
            "filename": filename or "unnamed.pdf",
            "file_data": f"data:application/pdf;base64,{encoded_pdf}",
        },
    }


def remove_bot_mention(text: str, bot_user_id: str | None) -> str:
    """
    Remove the bot mention from the text.

    Args:
        - text (str): The input text containing the bot mention.
        - bot_user_id (Optional[str]): The bot's user ID.

    Returns:
        - str: The text with the bot mention removed.
    """
    return re.sub(rf"<@{bot_user_id}>\s*", "", text) if bot_user_id else text


def maybe_redact_string(
    *,
    input_string: str,
    patterns: list[tuple[str, str]],
    redaction_enabled: bool,
) -> str:
    """
    Optionally redact sensitive information from a string (inspired by @quangnhut123)

    Args:
        - input_string (str): The string to potentially redact
        - patterns (list[tuple]): A list of (regex pattern, replacement string)
        - redaction_enabled (bool): Whether redaction should be applied

    Returns:
        - str: The redacted string (or original if disabled)
    """
    if not redaction_enabled:
        return input_string
    output_string = input_string
    for pattern, replacement in patterns:
        output_string = re.sub(pattern, replacement, output_string)
    return output_string


def build_reply_from_post(payload: dict, user_id: str) -> dict:
    """
    Take a post that mentioned the bot outside a thread as a reply to read.

    The blocks and attachments travel with the text: they hold what the post
    shows, a forwarded message included, where the text is only Slack's
    summary of it.

    Args:
        payload (dict): The event payload of the post.
        user_id (str): The ID of the user who made the post.

    Returns:
        dict: The post in the shape of a reply from the thread.
    """
    return {
        "text": payload["text"],
        "blocks": payload.get("blocks"),
        "attachments": payload.get("attachments"),
        "user": user_id,
        "bot_id": payload.get("bot_id"),
        "files": payload.get("files"),
    }


def build_reply_text(
    reply: dict,
    bot_user_id: str | None,
    *,
    redact_patterns: list[tuple[str, str]],
    redaction_enabled: bool,
) -> str:
    """
    Read a reply in the thread as the text the model receives.

    The reply is read as the Markdown it shows, blocks and attachments
    included, before the bot's own mention is removed and the redaction
    patterns are applied, so that both reach everything the model reads.

    Args:
        reply (dict): A message from the thread.
        bot_user_id (str | None): The bot's user ID.
        redact_patterns (list[tuple[str, str]]): (regex, replacement) pairs.
        redaction_enabled (bool): Whether to apply the patterns.

    Returns:
        str: The reply's text behind its sender's mention.
    """
    text = remove_bot_mention(message_as_markdown(reply), bot_user_id)
    text = maybe_redact_string(
        input_string=text,
        patterns=redact_patterns,
        redaction_enabled=redaction_enabled,
    )
    return build_slack_user_prefixed_text(reply, text)


def build_slack_user_prefixed_text(reply: dict, text: str) -> str:
    """
    Build a Slack user-prefixed text message.

    Args:
        reply (dict): The reply dictionary containing user information.
        text (str): The text message to be prefixed.

    Returns:
        str: The formatted text message with user mention.
    """
    user_identifier = reply.get("user", reply.get("username"))
    return f"<@{user_identifier}>: {text}"


def maybe_set_cache_points(
    messages: list[dict],
    prompt_caching_enabled: bool,
    prompt_caching_ttl: str | None = None,
) -> None:
    """
    Set cache points in user messages if certain conditions are met.

    Args:
        messages (list[dict]): The list of messages.
        prompt_caching_enabled (bool): Flag indicating if prompt caching is enabled.
        prompt_caching_ttl (Optional[str]): TTL for prompt caching (e.g., "5m", "1h").

    Returns:
        None
    """
    user_messages = [m for m in messages if m.get("role") == "user"]
    if not (prompt_caching_enabled and len(user_messages) >= 2):
        return
    cache_control: dict[str, str] = {"type": "ephemeral"}
    if prompt_caching_ttl:
        cache_control["ttl"] = prompt_caching_ttl
    for message in user_messages[-2:]:
        message["content"][-1]["cache_control"] = cache_control
