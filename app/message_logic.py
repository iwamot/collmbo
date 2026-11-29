"""
This module contains functions to handle message logic.
"""

import re
from collections.abc import Mapping

from slack_as_markdown import message_as_markdown, mrkdwn_as_markdown

from app.litellm_logic import ToolUse
from app.slack_file_logic import FileBlock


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


# A mention as Slack writes it, of a person or an app.
_MENTION = re.compile(r"<@([UW][A-Z0-9]{2,})>")


def build_reply_text(
    reply: dict,
    bot_user_id: str | None,
    *,
    redact_patterns: list[tuple[str, str]],
    redaction_enabled: bool,
    display_names: Mapping[str, str],
) -> str:
    """
    Read a reply in the thread as the text the model receives.

    The reply is read as the Markdown it shows, blocks and attachments
    included, before the bot's own mention is removed and the redaction
    patterns are applied, so that both reach everything the model reads.
    Everyone in it is then named rather than mentioned (see `_named`).

    Args:
        reply (dict): A message from the thread.
        bot_user_id (str | None): The bot's user ID.
        redact_patterns (list[tuple[str, str]]): (regex, replacement) pairs.
        redaction_enabled (bool): Whether to apply the patterns.
        display_names (Mapping[str, str]): Names by Slack ID.

    Returns:
        str: The reply's text, behind its sender's name unless the bot sent
            it.
    """
    return _named(
        _said(
            reply,
            bot_user_id,
            redact_patterns=redact_patterns,
            redaction_enabled=redaction_enabled,
        ),
        display_names,
    )


def _said(
    reply: dict,
    bot_user_id: str | None,
    *,
    redact_patterns: list[tuple[str, str]],
    redaction_enabled: bool,
) -> str:
    """
    Say what a reply contributes, with its mentions still in Slack's form.

    What `build_reply_text` reads before it names anyone, and what
    `collect_user_ids` reads to know who there is to name. The bot's own
    replies carry no speaker: they become the assistant's turns, and a
    speaker there is something the model would copy into its next reply.
    Everyone else's replies name the files they show, which the bot's own
    never carry.

    Args:
        reply (dict): A message from the thread.
        bot_user_id (str | None): The bot's user ID.
        redact_patterns (list[tuple[str, str]]): (regex, replacement) pairs.
        redaction_enabled (bool): Whether to apply the patterns.

    Returns:
        str: The reply's words, behind its speaker's mention unless the bot
            sent it.
    """
    from_bot = is_reply_from_bot(reply, bot_user_id)
    shown = message_as_markdown(reply)
    if not from_bot:
        shown = _with_file_names(reply, shown)
    text = remove_bot_mention(shown, bot_user_id)
    text = maybe_redact_string(
        input_string=text,
        patterns=redact_patterns,
        redaction_enabled=redaction_enabled,
    )
    if from_bot:
        return text
    return build_slack_user_prefixed_text(reply, text)


def _with_file_names(reply: dict, spoken: str) -> str:
    """
    Name the files a reply shows, under what it said.

    A thread shows a file by name whether or not its bytes are anywhere
    the model can read them, so the name travels either way: an image a
    person sent reaches the model as the picture and nothing else, and a
    file nobody downloaded — one an app uploaded, one of a kind Collmbo does
    not take, one too large for the payload — would otherwise not reach it
    at all.

    Args:
        reply (dict): A Slack reply.
        spoken (str): What the reply says.

    Returns:
        str: The reply's words and the files it shows.
    """
    shown = "\n".join(_file_lines(reply))
    return "\n\n".join(part for part in (spoken, shown) if part)


def _file_lines(reply: dict) -> list[str]:
    """
    Name the files a reply shows, in the order it shows them.

    A file is shown under its title, which is its file name unless someone
    gave it one of its own; where the two differ, the thread shows the
    title and the name is what the file downloads as, so both travel.

    Args:
        reply (dict): A Slack reply.

    Returns:
        list[str]: One line per file; a file Slack names in neither field
            is left out.
    """
    files = reply.get("files")
    if not isinstance(files, list):
        return []
    lines = []
    for file in files:
        if not isinstance(file, dict):
            continue
        name = file.get("name")
        title = file.get("title")
        name = name if isinstance(name, str) and name else ""
        title = title if isinstance(title, str) and title else ""
        if title and name and title != name:
            lines.append(f"[file: {title} ({name})]")
        elif title or name:
            lines.append(f"[file: {title or name}]")
    return lines


def build_reply_messages(
    replies: list[dict],
    bot_user_id: str | None,
    *,
    file_blocks_by_id: Mapping[str, FileBlock],
    redact_patterns: list[tuple[str, str]],
    redaction_enabled: bool,
    display_names: Mapping[str, str],
) -> list[dict]:
    """
    Turn the thread's replies into the conversation the model is given.

    The bot's replies at either end are dropped: trailing ones (a loading
    reply among them) answer nothing yet, and leading ones, which a cut can
    leave at the start, would open the conversation on an assistant message,
    which some models (Nova) refuse. The bot's
    own replies become assistant messages, and everyone else's become user
    messages carrying the reply's text and the files downloaded for it:
    documents ahead of the text, because Bedrock Converse refuses a cache
    point right after a document and the cache point goes on a message's
    last item, and images and videos behind it.

    Args:
        replies (list[dict]): Slack replies in chronological order.
        bot_user_id (str | None): The bot's user ID.
        file_blocks_by_id (Mapping[str, FileBlock]): Downloaded files by
            Slack file ID.
        redact_patterns (list[tuple[str, str]]): (regex, replacement) pairs.
        redaction_enabled (bool): Whether to apply the patterns.
        display_names (Mapping[str, str]): Names by Slack ID.

    Returns:
        list[dict]: The messages, in chronological order.
    """
    start, end = 0, len(replies)
    while end and is_reply_from_bot(replies[end - 1], bot_user_id):
        end -= 1
    while start < end and is_reply_from_bot(replies[start], bot_user_id):
        start += 1
    messages: list[dict] = []
    for reply in replies[start:end]:
        text = build_reply_text(
            reply,
            bot_user_id,
            redact_patterns=redact_patterns,
            redaction_enabled=redaction_enabled,
            display_names=display_names,
        )
        if is_reply_from_bot(reply, bot_user_id):
            messages.append(build_assistant_message(text))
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


def collect_user_ids(replies: list[dict], bot_user_id: str | None) -> set[str]:
    """
    Find the people and apps a thread mentions.

    Args:
        replies (list[dict]): Slack replies in chronological order.
        bot_user_id (str | None): The bot's user ID.

    Returns:
        set[str]: The Slack IDs mentioned anywhere in them — every reply's
            sender among them, since a reply is prefixed with its own.
    """
    found: set[str] = set()
    for reply in replies:
        said = _said(reply, bot_user_id, redact_patterns=[], redaction_enabled=False)
        found.update(_MENTION.findall(said))
    return found


def _named(said: str, display_names: Mapping[str, str]) -> str:
    """
    Say who a reply names, in words rather than in Slack's mentions.

    A Slack ID means nothing to a model, and a thread shows nobody by one:
    it shows the names, and so should the conversation the model is given.
    An ID that resolves to no name is still written as a name — the ID
    itself — because of the second thing this does.

    It takes the mention syntax off: `<@U0123>` copied out of the history
    into a reply posts as a real mention and notifies somebody, where
    `@iwamot` is only ever text.

    Args:
        said (str): What a reply says.
        display_names (Mapping[str, str]): Names by Slack ID.

    Returns:
        str: The same, everyone in it named.
    """
    return _MENTION.sub(lambda match: f"@{display_names.get(match[1], match[1])}", said)


def pick_display_name(user: object) -> str | None:
    """
    Pick a human-readable name from a users.info user object.

    Args:
        user (object): The `user` value of a users.info response.

    Returns:
        str | None: The profile display name, falling back to the profile
            real name, then the top-level real name and username; None when
            nothing usable is present.
    """
    if not isinstance(user, dict):
        return None
    profile = user.get("profile")
    if isinstance(profile, dict):
        for key in ("display_name", "real_name"):
            name = profile.get(key)
            if isinstance(name, str) and name:
                return name
    for key in ("real_name", "name"):
        name = user.get(key)
        if isinstance(name, str) and name:
            return name
    return None


# What Slack calls a person or an app. Anything else standing where one
# does is a name already — an incoming webhook posts under one.
_SLACK_ID = re.compile(r"[UW][A-Z0-9]{2,}")


def build_slack_user_prefixed_text(reply: dict, text: str) -> str:
    """
    Build a Slack user-prefixed text message.

    Args:
        reply (dict): The reply dictionary containing user information.
        text (str): The text message to be prefixed.

    Returns:
        str: The text behind whoever sent it — an ID as the mention that
            `_named` goes on to name, and anything else as the name it
            already is.
    """
    speaker = reply.get("user", reply.get("username"))
    if isinstance(speaker, str) and _SLACK_ID.fullmatch(speaker):
        return f"<@{speaker}>: {text}"
    return f"@{speaker}: {text}"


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


# task_update chunks cap title/details at 256 characters.
TASK_CHUNK_TITLE_MAX_LENGTH = 256

# The heading over the tool calls. Left unset, Slack writes its own, in a
# language that follows neither the asking user's locale nor the
# workspace's.
PLAN_TITLE = "Tool calls"


def build_tool_use_task_chunk(
    *, tool_use_id: str | None, tool_name: str | None, status: str
) -> dict:
    """
    Build a task_update chunk showing a tool invocation in the reply timeline.

    Args:
        tool_use_id (str | None): The event's toolUseId, used as the task ID
            so a later status change updates the same task.
        tool_name (str | None): The tool name, if the event carried one.
        status (str): The task status (in_progress / complete / error).

    Returns:
        dict: A chat.appendStream / chat.stopStream `chunks` entry.
    """
    title = f"Using {tool_name}" if tool_name else "Using a tool"
    return {
        "type": "task_update",
        "id": tool_use_id or "tool",
        "title": title[:TASK_CHUNK_TITLE_MAX_LENGTH],
        "status": status,
    }


def tool_chunks(
    *,
    completed: ToolUse | None = None,
    started: ToolUse | None = None,
    error: bool = False,
) -> list[dict]:
    """
    Build the chunks for a change in which tool is running.

    Any change carries the plan's title with it, so a message a rollover
    opens mid-reply gets the title on its first task too.

    Args:
        completed (ToolUse | None): The tool that just finished, if one did.
        started (ToolUse | None): The tool that just started, if one did.
        error (bool): Whether the completed tool failed.

    Returns:
        list[dict]: The chunks, empty when nothing changed: the plan's
            title, then at most one to close the completed tool's task and
            one to open the next.
    """
    chunks: list[dict] = []
    if completed is not None:
        chunks.append(
            build_tool_use_task_chunk(
                tool_use_id=completed.tool_use_id,
                tool_name=completed.name,
                status="error" if error else "complete",
            )
        )
    if started is not None:
        chunks.append(
            build_tool_use_task_chunk(
                tool_use_id=started.tool_use_id,
                tool_name=started.name,
                status="in_progress",
            )
        )
    if not chunks:
        return []
    return [{"type": "plan_update", "title": PLAN_TITLE}, *chunks]
