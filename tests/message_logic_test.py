from copy import deepcopy
from itertools import product

import pytest

from app.env import REDACT_EMAIL_PATTERN, REDACT_PHONE_PATTERN
from app.litellm_logic import ToolUse
from app.message_logic import (
    build_assistant_message,
    build_reply_from_post,
    build_reply_messages,
    build_reply_text,
    build_slack_user_prefixed_text,
    build_system_message,
    build_tool_message,
    build_tool_use_task_chunk,
    build_user_message,
    collect_user_ids,
    filter_replies_after_last_marker,
    is_reply_from_bot,
    maybe_redact_string,
    maybe_set_cache_points,
    pick_display_name,
    remove_bot_mention,
    tool_chunks,
)
from app.slack_file_logic import FileBlock


@pytest.mark.parametrize(
    "reply,bot_user_id,expected",
    [
        ({"user": "U123", "text": "Hello"}, "U123", True),
        ({"user": "U456", "text": "Hello"}, "U123", False),
        # bot_message subtype (incoming webhook / classic bot): no "user" key
        (
            {
                "subtype": "bot_message",
                "username": "Deploy Bot",
                "bot_id": "B123",
                "text": "Hello",
            },
            "U123",
            False,
        ),
    ],
)
def test_is_reply_from_bot(reply, bot_user_id, expected):
    result = is_reply_from_bot(reply, bot_user_id)

    assert result == expected


def test_history_keeps_exactly_the_suffix_after_the_last_bot_marker():
    for marker in ("marker", "RESET [a].* = 日本語"):
        kinds = (
            ({"user": "U456", "text": "hello"}, False),
            ({"user": "U123", "text": "world"}, False),
            ({"user": "U123", "text": f"prefix {marker} suffix"}, True),
            ({"user": "U456", "text": marker}, False),
            ({"user": "U123", "text": ""}, False),
            ({"user": "U123"}, False),
        )
        for size in range(5):
            for selected in product(kinds, repeat=size):
                replies = [
                    deepcopy(reply) | {"ts": str(i)}
                    for i, (reply, _) in enumerate(selected)
                ]
                before = deepcopy(replies)
                cut = max(
                    (i + 1 for i, (_, boundary) in enumerate(selected) if boundary),
                    default=0,
                )
                assert (
                    filter_replies_after_last_marker(
                        replies=replies, bot_user_id="U123", marker_text=marker
                    )
                    == replies[cut:]
                )
                assert replies == before


def test_cache_points_change_only_the_last_blocks_of_the_last_two_user_turns():
    for size in range(6):
        for roles in product(("user", "assistant", "system"), repeat=size):
            users = [i for i, role in enumerate(roles) if role == "user"]
            for enabled, ttl, width in product(
                (False, True), (None, "5m", "1h"), (1, 2)
            ):
                messages: list[dict] = [
                    {
                        "role": role,
                        "content": "hi"
                        if role == "assistant"
                        else [
                            {"type": "text", "text": f"turn {i} block {j} 日本語"}
                            for j in range(width)
                        ],
                    }
                    for i, role in enumerate(roles)
                ]
                expected = deepcopy(messages)
                if enabled and len(users) >= 2:
                    control = {"type": "ephemeral"} | (
                        {} if ttl is None else {"ttl": ttl}
                    )
                    for i in users[-2:]:
                        expected[i]["content"][-1]["cache_control"] = control
                maybe_set_cache_points(messages, enabled, ttl)
                assert messages == expected, (roles, enabled, ttl, width)


@pytest.mark.parametrize(
    "template, bot_user_id, prompt_caching_enabled, prompt_caching_ttl, expected",
    [
        (
            "Hello, {bot_user_id}",
            "U12345",
            False,
            None,
            {"role": "system", "content": [{"type": "text", "text": "Hello, U12345"}]},
        ),
        (
            "*Hello*, {bot_user_id}!",
            "U12345",
            False,
            None,
            {
                "role": "system",
                "content": [{"type": "text", "text": "**Hello**, U12345!"}],
            },
        ),
        (
            "_Welcome_ <@{bot_user_id}> to the channel.",
            "U67890",
            True,
            None,
            {
                "role": "system",
                "content": [
                    {
                        "type": "text",
                        "text": "*Welcome* <@U67890> to the channel.",
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
            },
        ),
        (
            "Your ID is {bot_user_id}",
            None,
            True,
            None,
            {
                "role": "system",
                "content": [
                    {
                        "type": "text",
                        "text": "Your ID is None",
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
            },
        ),
        (
            "~bye~ {bot_user_id}",
            "U00000",
            False,
            None,
            {
                "role": "system",
                "content": [
                    {
                        "type": "text",
                        "text": "~~bye~~ U00000",
                    }
                ],
            },
        ),
        (
            "Hello, {bot_user_id}",
            "U12345",
            True,
            "1h",
            {
                "role": "system",
                "content": [
                    {
                        "type": "text",
                        "text": "Hello, U12345",
                        "cache_control": {"type": "ephemeral", "ttl": "1h"},
                    }
                ],
            },
        ),
    ],
)
def test_build_system_message(
    template,
    bot_user_id,
    prompt_caching_enabled,
    prompt_caching_ttl,
    expected,
):
    result = build_system_message(
        template,
        bot_user_id,
        prompt_caching_enabled,
        prompt_caching_ttl,
    )

    assert result == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Hello!", {"role": "assistant", "content": "Hello!"}),
        ("", {"role": "assistant", "content": ""}),
    ],
)
def test_build_assistant_message(text, expected):
    result = build_assistant_message(text)

    assert result == expected


@pytest.mark.parametrize(
    "content, expected",
    [
        (
            [{"type": "text", "text": "hello"}],
            {"role": "user", "content": [{"type": "text", "text": "hello"}]},
        ),
        ([], {"role": "user", "content": []}),
    ],
)
def test_build_user_message(content, expected):
    result = build_user_message(content)

    assert result == expected


@pytest.mark.parametrize(
    "tool_call_id, name, content, expected",
    [
        (
            "abc123",
            "get_weather",
            "Sunny",
            {
                "tool_call_id": "abc123",
                "role": "tool",
                "name": "get_weather",
                "content": "Sunny",
            },
        ),
        (
            "xyz789",
            "translate",
            "",
            {
                "tool_call_id": "xyz789",
                "role": "tool",
                "name": "translate",
                "content": "",
            },
        ),
    ],
)
def test_build_tool_message(tool_call_id, name, content, expected):
    result = build_tool_message(tool_call_id=tool_call_id, name=name, content=content)

    assert result == expected


@pytest.mark.parametrize(
    "text, bot_user_id, expected",
    [
        ("<@U12345> hello", "U12345", "hello"),
        ("<@U12345>hello", "U12345", "hello"),
        ("<@U12345>    hello", "U12345", "hello"),
        ("hello", "U12345", "hello"),
        ("<@U67890> hello", "U12345", "<@U67890> hello"),
        ("<@None> hello", None, "<@None> hello"),
    ],
)
def test_remove_bot_mention(text, bot_user_id, expected):
    assert remove_bot_mention(text, bot_user_id) == expected


@pytest.mark.parametrize(
    "input_string, patterns, redaction_enabled, expected_output",
    [
        (
            "My email is test@example.com and my phone is 123-456-7890",
            [("test@example\\.com", "[EMAIL]"), ("123-456-7890", "[PHONE]")],
            True,
            "My email is [EMAIL] and my phone is [PHONE]",
        ),
        (
            "No sensitive data here",
            [("test@example\\.com", "[EMAIL]")],
            True,
            "No sensitive data here",
        ),
        (
            "My email is test@example.com and my phone is 123-456-7890",
            [("test@example\\.com", "[EMAIL]"), ("123-456-7890", "[PHONE]")],
            False,
            "My email is test@example.com and my phone is 123-456-7890",
        ),
        (
            "No sensitive data here",
            [("test@example\\.com", "[EMAIL]")],
            False,
            "No sensitive data here",
        ),
    ],
)
def test_maybe_redact_string(
    input_string, patterns, redaction_enabled, expected_output
):
    result = maybe_redact_string(
        input_string=input_string,
        patterns=patterns,
        redaction_enabled=redaction_enabled,
    )

    assert result == expected_output


def redact_with(pattern: str, replacement: str, text: str) -> str:
    return maybe_redact_string(
        input_string=text, patterns=[(pattern, replacement)], redaction_enabled=True
    )


@pytest.mark.parametrize(
    "char, position, domain",
    list(product("aZ9._%+-", ("middle", "end"), ("example.com", "mail.example.co.jp"))),
)
def test_default_email_pattern_replaces_the_whole_address(char, position, domain):
    local = f"first{char}last" if position == "middle" else f"first{char}"
    text = f"write to {local}@{domain} today"
    assert redact_with(REDACT_EMAIL_PATTERN, "[EMAIL]", text) == (
        "write to [EMAIL] today"
    )


def test_default_email_pattern_replaces_both_halves_of_a_mailto_link():
    text = "[taro_yamada@example.com](mailto:taro_yamada@example.com)"
    assert redact_with(REDACT_EMAIL_PATTERN, "[EMAIL]", text) == (
        "[[EMAIL]](mailto:[EMAIL])"
    )


@pytest.mark.parametrize(
    "area, first, second",
    list(product(("555", "(555)"), ("", "-", ".", " "), ("", "-", ".", " "))),
)
def test_default_phone_pattern_replaces_a_standalone_number(area, first, second):
    text = f"call {area}{first}123{second}4567 now"
    assert redact_with(REDACT_PHONE_PATTERN, "[PHONE]", text) == "call [PHONE] now"


@pytest.mark.parametrize(
    "first, second, before, after",
    [
        (first, second, before, after)
        for first, second, before, after in product(
            ("", "-", ".", " "), ("", "-", ".", " "), ("", "1"), ("", "1", "x")
        )
        if before or after
    ],
)
def test_default_phone_pattern_leaves_a_number_inside_a_longer_run(
    first, second, before, after
):
    text = f"id {before}555{first}123{second}4567{after} end"
    assert redact_with(REDACT_PHONE_PATTERN, "[PHONE]", text) == text


def test_default_phone_pattern_leaves_a_slack_permalink():
    text = "https://example.slack.com/archives/C1/p1764392000123456"
    assert redact_with(REDACT_PHONE_PATTERN, "[PHONE]", text) == text


def test_a_post_forwarding_a_message_is_read_with_what_it_forwards():
    # A forwarded message is an attachment holding the original's blocks;
    # the post's text says only what the forwarder wrote.
    payload = {
        "text": "<@UBOT> list the headings",
        "blocks": [
            {
                "type": "rich_text",
                "elements": [
                    {
                        "type": "rich_text_section",
                        "elements": [
                            {"type": "user", "user_id": "UBOT"},
                            {"type": "text", "text": " list the headings"},
                        ],
                    }
                ],
            }
        ],
        "attachments": [
            {
                "is_share": True,
                "is_msg_unfurl": True,
                "text": "Plan",
                "blocks": [
                    {
                        "type": "rich_text",
                        "elements": [
                            {
                                "type": "rich_text_header",
                                "level": 2,
                                "elements": [{"type": "text", "text": "Plan"}],
                            }
                        ],
                    }
                ],
                "from_url": "https://example.slack.com/archives/C1/p1",
            }
        ],
    }
    reply = build_reply_from_post(payload, "U123")

    assert build_reply_text(
        reply,
        "UBOT",
        redact_patterns=[],
        redaction_enabled=False,
        display_names={},
    ) == (
        "@U123: list the headings\n\n## Plan\n\n"
        "https://example.slack.com/archives/C1/p1"
    )


def test_build_reply_text_reads_the_blocks_then_removes_and_redacts():
    # A representative message: the bot's mention, a heading and a list in
    # the blocks, and an address that only the blocks hold in full.
    reply = {
        "user": "U123",
        "text": "<@UBOT> Plan ...",
        "blocks": [
            {
                "type": "rich_text",
                "elements": [
                    {
                        "type": "rich_text_section",
                        "elements": [
                            {"type": "user", "user_id": "UBOT"},
                            {"type": "text", "text": " see the plan\n"},
                        ],
                    },
                    {
                        "type": "rich_text_header",
                        "level": 2,
                        "elements": [{"type": "text", "text": "Plan"}],
                    },
                    {
                        "type": "rich_text_list",
                        "style": "bullet",
                        "indent": 0,
                        "elements": [
                            {
                                "type": "rich_text_section",
                                "elements": [
                                    {"type": "text", "text": "mail "},
                                    {
                                        "type": "text",
                                        "text": "a@example.com",
                                        "style": {"bold": True},
                                    },
                                ],
                            }
                        ],
                    },
                ],
            }
        ],
    }
    patterns = [(r"\b[\w.]+@[\w.]+\b", "[EMAIL]")]

    assert (
        build_reply_text(
            reply,
            "UBOT",
            redact_patterns=patterns,
            redaction_enabled=True,
            display_names={},
        )
        == "@U123: see the plan\n## Plan\n- mail **[EMAIL]**"
    )
    assert (
        build_reply_text(
            reply,
            "UBOT",
            redact_patterns=patterns,
            redaction_enabled=False,
            display_names={},
        )
        == "@U123: see the plan\n## Plan\n- mail **a@example.com**"
    )


@pytest.mark.parametrize(
    "reply, text, expected",
    [
        ({"user": "U0123456"}, "hello", "<@U0123456>: hello"),
        # Whoever is not an ID is a name already: an incoming webhook posts
        # under one, and a message from nobody at all has none.
        ({"username": "some-webhook"}, "hi", "@some-webhook: hi"),
        ({}, "yo", "@None: yo"),
    ],
)
def test_build_slack_user_prefixed_text(reply, text, expected):
    result = build_slack_user_prefixed_text(reply, text)

    assert result == expected


# --- build_tool_use_task_chunk -----------------------------------------------


def test_task_chunk_with_name_and_id():
    result = build_tool_use_task_chunk(
        tool_use_id="tooluse_abc", tool_name="get_weather", status="in_progress"
    )

    assert result == {
        "type": "task_update",
        "id": "tooluse_abc",
        "title": "Using get_weather",
        "status": "in_progress",
    }


def test_task_chunk_without_name_or_id_uses_fallbacks():
    result = build_tool_use_task_chunk(
        tool_use_id=None, tool_name=None, status="complete"
    )

    assert result == {
        "type": "task_update",
        "id": "tool",
        "title": "Using a tool",
        "status": "complete",
    }


def test_task_chunk_title_is_truncated_to_chunk_limit():
    result = build_tool_use_task_chunk(
        tool_use_id="t", tool_name="x" * 300, status="in_progress"
    )

    assert len(result["title"]) == 256


# --- tool_chunks --------------------------------------------------------------


def test_tool_chunks_are_empty_when_nothing_changed():
    assert tool_chunks() == []


def test_tool_chunks_open_a_started_tool():
    assert tool_chunks(started=ToolUse(name="search", tool_use_id="t1")) == [
        {"type": "plan_update", "title": "Tool calls"},
        {
            "type": "task_update",
            "id": "t1",
            "title": "Using search",
            "status": "in_progress",
        },
    ]


def test_tool_chunks_close_the_completed_tool_before_opening_the_next():
    chunks = tool_chunks(
        completed=ToolUse(name="search", tool_use_id="t1"),
        started=ToolUse(name="fetch", tool_use_id="t2"),
    )

    assert chunks[0] == {"type": "plan_update", "title": "Tool calls"}
    assert [(c["id"], c["status"]) for c in chunks[1:]] == [
        ("t1", "complete"),
        ("t2", "in_progress"),
    ]


def test_tool_chunks_mark_a_failed_tool_as_an_error():
    chunks = tool_chunks(completed=ToolUse(name="search", tool_use_id="t1"), error=True)

    assert chunks[0] == {"type": "plan_update", "title": "Tool calls"}
    assert [(c["id"], c["status"]) for c in chunks[1:]] == [("t1", "error")]


# --- naming people ---------------------------------------------------------------


def _reply(user: str, text: str) -> dict:
    return {"user": user, "text": text}


def _text(reply: dict, display_names: dict[str, str]) -> str:
    return build_reply_text(
        reply,
        "UBOT0",
        redact_patterns=[],
        redaction_enabled=False,
        display_names=display_names,
    )


def test_a_person_and_whoever_they_mention_are_named():
    reply = _reply("U0AAA1", "ask <@U0BBB2> and <@W0CCC3> about it")
    names = {"U0AAA1": "iwamot", "U0BBB2": "alice", "W0CCC3": "bob"}

    assert _text(reply, names) == "@iwamot: ask @alice and @bob about it"


def test_an_id_without_a_name_is_written_as_a_name_not_a_mention():
    assert _text(_reply("U0AAA1", "ping <@U0BBB2>"), {}) == "@U0AAA1: ping @U0BBB2"


def test_the_bots_own_reply_carries_no_speaker():
    # The model would copy a speaker on its own turns into its next reply.
    assert _text(_reply("UBOT0", "Here you go, <@U0AAA1>."), {"U0AAA1": "iwamot"}) == (
        "Here you go, @iwamot."
    )


def test_the_bots_mention_is_removed_rather_than_named():
    assert (
        _text(_reply("U0AAA1", "<@UBOT0> hello"), {"UBOT0": "Collmbo"})
        == "@U0AAA1: hello"
    )


def test_text_that_only_looks_like_a_mention_is_left_alone():
    for text in ("<@channel>", "<@u123>", "<@U0AAA1", "@U0AAA1", "<@U1>", "<#C123>"):
        assert _text(_reply("U0FFF9", text), {}) == f"@U0FFF9: {text}", text


def test_the_ids_to_look_up_are_every_speaker_and_mention_but_the_bot():
    replies = [
        _reply("U0AAA1", "<@UBOT0> hi, also <@U0BBB2>"),
        _reply("UBOT0", "hello <@U0DDD3>"),
        {"username": "deploy-webhook", "text": "deployed by <@W0EEE4>"},
    ]

    assert collect_user_ids(replies, "UBOT0") == {
        "U0AAA1",
        "U0BBB2",
        "U0DDD3",
        "W0EEE4",
    }


def test_display_name_prefers_the_profile():
    user = {
        "name": "iwamot",
        "real_name": "Takashi Iwamoto",
        "profile": {"display_name": "iwamot-display", "real_name": "Takashi Iwamoto"},
    }

    assert pick_display_name(user) == "iwamot-display"


def test_display_name_falls_back_through_real_names():
    assert (
        pick_display_name({"profile": {"display_name": "", "real_name": "Takashi"}})
        == "Takashi"
    )
    assert (
        pick_display_name({"real_name": "Takashi", "profile": {"display_name": ""}})
        == "Takashi"
    )
    assert pick_display_name({"name": "iwamot", "profile": "x"}) == "iwamot"


def test_display_name_of_an_unreadable_user_is_none():
    assert pick_display_name("not a dict") is None
    assert pick_display_name({"name": "", "real_name": 42}) is None


# --- naming files ----------------------------------------------------------------


def test_a_file_another_app_uploaded_is_named():
    # Bot attachments are never downloaded, so naming it is all the model
    # can be told about it.
    reply = {
        "user": "U0CI",
        "bot_id": "B_CI",
        "files": [{"id": "F1", "name": "build.log"}],
    }

    assert _text(reply, {}) == "@U0CI: [file: build.log]"


def test_a_file_a_person_attached_is_named_under_what_they_said():
    reply = {"user": "U0AAA", "text": "look", "files": [{"id": "F1", "name": "a.png"}]}

    assert _text(reply, {}) == "@U0AAA: look\n\n[file: a.png]"


def test_a_file_given_a_title_of_its_own_shows_both():
    # The thread shows the title; the name is what it downloads as.
    reply = {
        "user": "U0AAA",
        "text": "look",
        "files": [
            {"id": "F1", "name": "sample.csv", "title": "Weekly report"},
            {"id": "F2", "name": "plain.csv", "title": "plain.csv"},
            {"id": "F3", "title": "Named by nothing else"},
        ],
    }

    assert _text(reply, {}) == (
        "@U0AAA: look\n\n"
        "[file: Weekly report (sample.csv)]\n"
        "[file: plain.csv]\n"
        "[file: Named by nothing else]"
    )


def test_an_attachment_slack_names_in_neither_field_is_left_out():
    reply = {
        "user": "U0AAA",
        "files": [{"id": "F1"}, "not a file", {"id": "F2", "name": "kept.png"}],
    }

    assert _text(reply, {}) == "@U0AAA: [file: kept.png]"


def test_a_reply_whose_files_key_is_not_a_list_is_read_for_its_words_alone():
    reply = {"user": "U0AAA", "text": "said something", "files": "no"}

    assert _text(reply, {}) == "@U0AAA: said something"


def test_a_mention_only_post_with_a_file_still_names_the_file():
    reply = {"user": "U0AAA", "text": "<@UBOT0>", "files": [{"name": "a.png"}]}

    assert _text(reply, {}) == "@U0AAA: [file: a.png]"


def test_the_files_in_a_reply_mention_nobody():
    replies = [
        {"user": "U0AAA", "text": "look", "files": [{"id": "F1", "name": "a.png"}]}
    ]

    assert collect_user_ids(replies, "UBOT0") == {"U0AAA"}


def test_file_names_are_redacted_with_the_rest():
    reply = {"user": "U0AAA", "text": "", "files": [{"name": "to a@example.com"}]}

    assert (
        build_reply_text(
            reply,
            "UBOT0",
            redact_patterns=[(REDACT_EMAIL_PATTERN, "[EMAIL]")],
            redaction_enabled=True,
            display_names={},
        )
        == "@U0AAA: [file: to [EMAIL]]"
    )


# --- the conversation ------------------------------------------------------------


def _messages(
    replies: list[dict], file_blocks_by_id: dict[str, FileBlock] | None = None
) -> list[dict]:
    return build_reply_messages(
        replies,
        "UBOT0",
        file_blocks_by_id=file_blocks_by_id or {},
        redact_patterns=[],
        redaction_enabled=False,
        display_names={"U0AAA": "iwamot"},
    )


_IMAGE = FileBlock(modality="image", item={"type": "image_url", "image_url": {}})
_DOCUMENT = FileBlock(modality="document", item={"type": "file", "file": {}})
_VIDEO = FileBlock(modality="video", item={"type": "file", "file": {"v": 1}})


def test_the_bots_replies_are_the_assistants_and_trailing_ones_are_dropped():
    replies = [
        _reply("U0AAA", "ask"),
        _reply("UBOT0", "answer"),
        _reply("U0AAA", "more"),
        _reply("UBOT0", "loading..."),
    ]
    before = deepcopy(replies)

    assert _messages(replies) == [
        {"role": "user", "content": [{"type": "text", "text": "@iwamot: ask"}]},
        {"role": "assistant", "content": "answer"},
        {"role": "user", "content": [{"type": "text", "text": "@iwamot: more"}]},
    ]
    assert replies == before


def test_the_bots_replies_at_the_start_are_dropped_too():
    # A cut can leave the conversation opening on the bot's reply, and some
    # models refuse a conversation that starts with the assistant.
    replies = [
        _reply("UBOT0", "earlier answer"),
        _reply("UBOT0", "and more"),
        _reply("U0AAA", "next"),
    ]

    assert _messages(replies) == [
        {"role": "user", "content": [{"type": "text", "text": "@iwamot: next"}]},
    ]
    assert _messages([_reply("UBOT0", "only the bot")]) == []


def test_file_blocks_attached_documents_before_text_media_after():
    replies = [
        {
            "user": "U0AAA",
            "text": "see",
            "files": [{"id": "F_IMG"}, {"id": "F_DOC"}, {"id": "F_VID"}],
        }
    ]

    result = _messages(
        replies,
        {"F_IMG": _IMAGE, "F_DOC": _DOCUMENT, "F_VID": _VIDEO},
    )

    assert result == [
        {
            "role": "user",
            "content": [
                _DOCUMENT.item,
                {"type": "text", "text": "@iwamot: see"},
                _IMAGE.item,
                _VIDEO.item,
            ],
        }
    ]


def test_malformed_file_entries_and_files_not_fetched_are_ignored():
    replies = [
        {
            "user": "U0AAA",
            "text": "hi",
            "files": ["not-a-dict", {"id": 123}, {"id": "F_UNKNOWN"}, {"id": "F1"}],
        },
        {"user": "U0AAA", "text": "again", "files": "not a list"},
    ]

    result = _messages(replies, {"F1": _IMAGE})

    assert [message["content"] for message in result] == [
        [{"type": "text", "text": "@iwamot: hi"}, _IMAGE.item],
        [{"type": "text", "text": "@iwamot: again"}],
    ]


def test_a_file_several_replies_carry_goes_into_each_of_them():
    replies = [
        {"user": "U0AAA", "text": "one", "files": [{"id": "F1"}]},
        {"user": "U0AAA", "text": "two", "files": [{"id": "F1"}]},
    ]

    result = _messages(replies, {"F1": _IMAGE})

    assert [message["content"][-1] for message in result] == [_IMAGE.item] * 2
