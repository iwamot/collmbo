"""
This module contains functions to handle message logic.
"""

import base64
import re
import unicodedata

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
    slack_formatting_enabled: bool,
    prompt_caching_enabled: bool,
    prompt_caching_ttl: str | None = None,
) -> dict:
    """
    Build the system message for the bot.

    Args:
        - system_prompt_template (str): The template for the system prompt.
        - bot_user_id (Optional[str]): The bot's user ID.
        - slack_formatting_enabled (bool): Whether replies are converted to
          Slack's mrkdwn, which is what decides how the template is read.
        - prompt_caching_enabled (bool): Flag indicating if prompt caching is enabled.
        - prompt_caching_ttl (Optional[str]): TTL for prompt caching (e.g., "5m", "1h").

    Returns:
        - dict: The system message as a dictionary with "role" and "content" keys.
    """
    system_text = system_prompt_template.format(bot_user_id=bot_user_id)
    # The default template tells the model to write Slack's mrkdwn. Where
    # replies are converted from Markdown to mrkdwn, it is read as Markdown,
    # so the model writes what the conversion expects; where they are posted
    # as written, it is left as mrkdwn, so the model writes what Slack shows.
    if slack_formatting_enabled:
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


def format_assistant_reply_for_slack(content: str) -> str:
    """
    Format the assistant reply for Slack display.

    Args:
        content (str): The input string containing the assistant reply.

    Returns:
        str: The formatted string for Slack display.
    """
    for o, n in [
        # Remove leading newlines
        ("^\n+", ""),
        # Remove prepended Slack user ID
        ("^<@U.*?>\\s?:\\s?", ""),
        # Remove code block tags since Slack doesn't render them in a message
        ("```\\s*[Rr]ust\n", "```\n"),
        ("```\\s*[Rr]uby\n", "```\n"),
        ("```\\s*[Ss]cala\n", "```\n"),
        ("```\\s*[Kk]otlin\n", "```\n"),
        ("```\\s*[Jj]ava\n", "```\n"),
        ("```\\s*[Gg]o\n", "```\n"),
        ("```\\s*[Ss]wift\n", "```\n"),
        ("```\\s*[Oo]bjective[Cc]\n", "```\n"),
        ("```\\s*[Cc]\n", "```\n"),
        ("```\\s*[Cc][+][+]\n", "```\n"),
        ("```\\s*[Cc][Pp][Pp]\n", "```\n"),
        ("```\\s*[Cc]sharp\n", "```\n"),
        ("```\\s*[Mm][Aa][Tt][Ll][Aa][Bb]\n", "```\n"),
        ("```\\s*[Jj][Ss][Oo][Nn]\n", "```\n"),
        ("```\\s*[Ll]a[Tt]e[Xx]\n", "```\n"),
        ("```\\s*[Ll][Uu][Aa]\n", "```\n"),
        ("```\\s*[Cc][Mm][Aa][Kk][Ee]\n", "```\n"),
        ("```\\s*bash\n", "```\n"),
        ("```\\s*zsh\n", "```\n"),
        ("```\\s*sh\n", "```\n"),
        ("```\\s*[Ss][Qq][Ll]\n", "```\n"),
        ("```\\s*[Pp][Hh][Pp]\n", "```\n"),
        ("```\\s*[Pp][Ee][Rr][Ll]\n", "```\n"),
        ("```\\s*[Jj]ava[Ss]cript\n", "```\n"),
        ("```\\s*[Tt]ype[Ss]cript\n", "```\n"),
        ("```\\s*[Pp]ython\n", "```\n"),
    ]:
        content = re.sub(o, n, content)
    return content


def convert_markdown_to_mrkdwn(content: str) -> str:
    """
    Convert Markdown to Slack mrkdwn format.

    See also: https://api.slack.com/reference/surfaces/formatting#basics

    Args:
        content (str): The input string in Markdown format.

    Returns:
        str: The converted string in Slack mrkdwn format.
    """
    # Split the input string into parts based on code blocks and inline code
    parts = re.split(r"(?s)(```.+?```|`[^`\n]+?`)", content)

    # Apply the bold, italic, and strikethrough formatting to text not within code
    result = ""
    for idx, part in enumerate(parts):
        if part.startswith(("```", "`")):
            # Insert ASCII spaces around code spans/blocks when adjacent to
            # East Asian wide/fullwidth characters to improve readability.
            left_space = False
            right_space = False
            if result:
                prev = result[-1]
                if (not prev.isspace()) and unicodedata.east_asian_width(prev) in (
                    "W",
                    "F",
                ):
                    left_space = True
            if idx + 1 < len(parts):
                nxt_part = parts[idx + 1]
                if nxt_part:
                    nxt = nxt_part[0]
                    if (not nxt.isspace()) and unicodedata.east_asian_width(nxt) in (
                        "W",
                        "F",
                    ):
                        right_space = True
            if left_space:
                result += " "
            result += part
            if right_space:
                result += " "
        else:
            for o, n in [
                (
                    r"\*\*\*(?!\s)([^\*\n]+?)(?<!\s)\*\*\*",
                    r"_*\1*_",
                ),  # ***bold italic*** to *_bold italic_*
                (
                    r"(?<![\*_])\*(?!\s)([^\*\n]+?)(?<!\s)\*(?![\*_])",
                    r"_\1_",
                ),  # *italic* to _italic_
                (r"\*\*(?!\s)([^\*\n]+?)(?<!\s)\*\*", r"*\1*"),  # **bold** to *bold*
                (r"__(?!\s)([^_\n]+?)(?<!\s)__", r"*\1*"),  # __bold__ to *bold*
                (r"~~(?!\s)([^~\n]+?)(?<!\s)~~", r"~\1~"),  # ~~strike~~ to ~strike~
            ]:
                part = re.sub(o, n, part)
            # Insert ASCII spaces around Slack formatting when adjacent to
            # East Asian wide/fullwidth characters (e.g., CJK, Hiragana,
            # Katakana, Hangul, Bopomofo, and fullwidth punctuation).
            # This improves mrkdwn rendering when tokens touch wide chars.

            def _is_eaw_wide(ch: str) -> bool:
                # East Asian Width: W (wide) and F (fullwidth)
                return unicodedata.east_asian_width(ch) in ("W", "F")

            def _add_space_around_matches(text: str, pattern: re.Pattern) -> str:
                out = []
                last = 0
                for m in pattern.finditer(text):
                    start, end = m.start(), m.end()
                    out.append(text[last:start])
                    if start > 0:
                        prev = text[start - 1]
                        if not prev.isspace() and _is_eaw_wide(prev):
                            out.append(" ")
                    out.append(m.group(0))
                    if end < len(text):
                        nxt = text[end]
                        if not nxt.isspace() and _is_eaw_wide(nxt):
                            out.append(" ")
                    last = end
                out.append(text[last:])
                return "".join(out)

            patterns = [
                re.compile(r"_\*(?!\s)(.+?)(?<!\s)\*_"),  # *_bold italic_*
                re.compile(r"\*(?!\s)([^\*\n]+?)(?<!\s)\*"),  # *bold*
                re.compile(r"_(?!\s)([^_\n]+?)(?<!\s)_"),  # _italic_
                re.compile(r"~(?!\s)([^~\n]+?)(?<!\s)~"),  # ~strike~
            ]

            for ptn in patterns:
                part = _add_space_around_matches(part, ptn)
            result += part
    return result


# A reply message moves on to a fresh one once its text passes this many
# bytes, well under the length at which Slack rejects chat.update.
SLACK_REPLY_TEXT_MAX_BYTES = 3500


def build_slack_reply_text(content: str, *, formatting_enabled: bool) -> str:
    """
    Build the text that shows the assistant's reply in a Slack message.

    Args:
        content (str): The assistant content streamed into this message.
        formatting_enabled (bool): Whether to convert Markdown to mrkdwn.

    Returns:
        str: The message text, without the loading character.
    """
    text = format_assistant_reply_for_slack(content)
    return convert_markdown_to_mrkdwn(text) if formatting_enabled else text


def exceeds_slack_reply_text_limit(text: str) -> bool:
    """
    Check whether a reply message's text is long enough to move on.

    Args:
        text (str): The message text.

    Returns:
        bool: True if the UTF-8 encoded text is longer than the limit.
    """
    return len(text.encode("utf-8")) > SLACK_REPLY_TEXT_MAX_BYTES
