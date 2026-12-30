import json
import re
from collections.abc import Callable
from copy import deepcopy
from itertools import combinations, permutations, product

import pytest
from cobito import CONVERSE_FORMATS, FileToFetch, Masks, Modality, reply_payload_bytes
from litellm.litellm_core_utils.prompt_templates.factory import (
    BedrockImageProcessor,
)

from app.env_logic import DEFAULT_REDACT_PATTERNS
from app.message_logic import (
    FILE_BLOCK_OVERHEAD_BYTES,
    FileBlock,
    _file_items_of,
    _filled_in,
    build_assistant_message,
    build_conversation_messages,
    build_file_block,
    build_reply_messages,
    build_reply_text,
    build_system_message,
    build_tool_message,
    build_user_message,
    masks_to_apply,
    with_cache_points,
)

# --- the messages ----------------------------------------------------------------


def test_the_system_message_is_the_prompt_as_markdown_with_a_cache_point_if_asked():
    # What a prompt may be written with in Slack's mrkdwn, and as Markdown.
    parts = [
        ("Hello,", "Hello,"),
        ("*Hello*", "**Hello**"),
        ("_Welcome_", "*Welcome*"),
        ("~bye~", "~~bye~~"),
        ("日本", "日本"),
        ("<@{bot_user_id}>", "<@{id}>"),
        ("{bot_user_id}!", "{id}!"),
    ]
    # Whether caching is on and for how long, with the mark it leaves.
    cachings: list[tuple[bool, str | None, dict]] = [
        (False, None, {}),
        (False, "1h", {}),
        (True, None, {"cache_control": {"type": "ephemeral"}}),
        (True, "5m", {"cache_control": {"type": "ephemeral", "ttl": "5m"}}),
        (True, "1h", {"cache_control": {"type": "ephemeral", "ttl": "1h"}}),
    ]
    for picked, bot, (enabled, ttl, mark) in product(
        product(parts, repeat=2), ["U12345", None], cachings
    ):
        template = " ".join(written for written, _ in picked)
        text = " ".join(read for _, read in picked).replace("{id}", str(bot))
        assert build_system_message(template, bot, enabled, ttl) == {
            "role": "system",
            "content": [{"type": "text", "text": text, **mark}],
        }, (template, bot)


TEXTS = ["", "hi", "日本\n", '{"a": 1}']


def test_an_assistant_message_says_the_text():
    for text in TEXTS:
        assert build_assistant_message(text) == {"role": "assistant", "content": text}


def test_a_user_message_holds_the_items_in_order():
    items = [{"type": "text", "text": text} for text in TEXTS]
    for size in range(3):
        for content in product(items, repeat=size):
            given = deepcopy(list(content))
            message = build_user_message(list(content))
            assert message == {"role": "user", "content": given}


def test_a_tool_message_answers_its_call():
    for call, name, text in product(["t1", ""], ["n_0_a", "日本"], TEXTS):
        message = build_tool_message(tool_call_id=call, name=name, content=text)
        assert message == {
            "tool_call_id": call,
            "role": "tool",
            "name": name,
            "content": text,
        }


def test_a_prompt_with_braces_of_its_own_is_kept_as_written():
    for braces, bot in product(
        (
            '{"a": 1}',
            "{",
            "}",
            "{}",
            "{0}",
            "{x}",
            "{bot_user_id.x}",
            "{bot_user_id!z}",
        ),
        ("U12345", None),
    ):
        assert _filled_in(f"{{bot_user_id}} {braces}", bot) == f"{bot} {braces}"
    # Doubled, a brace stands for one.
    assert _filled_in("{{x}} {bot_user_id}", "U1") == "{x} U1"


# --- redaction --------------------------------------------------------------------

EMAIL = "test@example.com"
PHONE = "123-456-7890"
# What is masked, with the pattern that finds it and what it becomes.
MASKED = [
    (EMAIL, (r"test@example\.com", "[EMAIL]")),
    (PHONE, ("123-456-7890", "[PHONE]")),
    # Its replacement is what the next pattern finds.
    ("one", ("one", "two")),
]
WORDS = ["My email is", "日本", "testXexample.com", "", *(word for word, _ in MASKED)]


def _redacted_cases():
    """Every text of up to three words, for every set of the patterns."""
    for size in range(len(MASKED) + 1):
        for chosen in combinations(MASKED, size):
            becomes = {word: replacement for word, (_, replacement) in chosen}
            for words in product(WORDS, repeat=3):
                masked = " ".join(becomes.get(word, word) for word in words)
                yield (
                    [(re.compile(p), mask) for _, (p, mask) in chosen],
                    " ".join(words),
                    masked,
                )


def _read(text: str, masks: Masks) -> str:
    """What the model reads of what the bot said."""
    return build_reply_text(
        {"user": BOT, "text": text}, BOT, masks=masks, display_names={}
    )


def test_each_pattern_masks_what_it_finds_and_nothing_when_redaction_is_off():
    for patterns, text, masked in _redacted_cases():
        given = list(patterns)
        for enabled, read in ((False, text), (True, masked)):
            masks = masks_to_apply(patterns, enabled=enabled)
            assert _read(text, masks) == read.strip(), (patterns, text)
        assert patterns == given
    # The patterns are applied in order, each to what the one before left.
    for order, left in (
        ([("one", "two"), ("two", "3")], "3 3"),
        ([("two", "3"), ("one", "two")], "two 3"),
    ):
        masks = [(re.compile(pattern), mask) for pattern, mask in order]
        assert _read("one two", masks) == left


def _masked_by_default(name: str, text: str) -> str:
    return _read(text, [(re.compile(DEFAULT_REDACT_PATTERNS[name]), "[X]")])


def test_the_default_email_pattern_masks_the_whole_address():
    domains = ["example.com", "mail.example.co.jp"]
    around = ["write to {} today", "{}", "[{0}](mailto:{0})", "日本 <{}>"]
    for char, form, domain, text in product(
        "aZ9._%+-", ["first{}last", "first{}"], domains, around
    ):
        address = f"{form.format(char)}@{domain}"
        assert _masked_by_default("REDACT_EMAIL_PATTERN", text.format(address)) == (
            text.format("[X]")
        ), address


def test_the_default_phone_pattern_masks_a_number_that_stands_alone():
    separators = ["", "-", ".", " "]
    for area, first, second in product(["555", "(555)"], separators, separators):
        number = f"{area}{first}123{second}4567"
        masked = _masked_by_default("REDACT_PHONE_PATTERN", f"call {number} now")
        assert masked == "call [X] now", number
    texts = [
        f"id {before}555{first}123{second}4567{after} end"
        for first, second, before, after in product(
            separators, separators, ["", "1"], ["", "1", "x"]
        )
        if before or after
    ]
    # A Slack permalink holds a longer run of digits.
    texts.append("https://example.slack.com/archives/C1/p1764392000123456")
    for text in texts:
        assert _masked_by_default("REDACT_PHONE_PATTERN", text) == text


# --- what a reply says --------------------------------------------------------------


def _section(*elements: dict) -> dict:
    return {"type": "rich_text_section", "elements": list(elements)}


def _word(text: str, **style: bool) -> dict:
    return {"type": "text", "text": text} | ({"style": style} if style else {})


def _blocks(*elements: dict) -> list[dict]:
    return [{"type": "rich_text", "elements": list(elements)}]


def _heading(text: str) -> dict:
    return {"type": "rich_text_header", "level": 2, "elements": [_word(text)]}


def _bullet(*elements: dict) -> dict:
    return {
        "type": "rich_text_list",
        "style": "bullet",
        "indent": 0,
        "elements": [_section(*elements)],
    }


# Each way a reply may say a word, and what the model reads. Slack's `text`
# leaves out what only the blocks hold in full.
SAYINGS: list[tuple[Callable[[str], dict], Callable[[str], str]]] = [
    (lambda word: {"text": word}, lambda read: read),
    (lambda word: {"text": f"*{word}*"}, lambda read: f"**{read}**"),
    (
        lambda word: {"text": "...", "blocks": _blocks(_section(_word(word)))},
        lambda read: read,
    ),
    (
        lambda word: {
            "text": "Plan ...",
            "blocks": _blocks(
                _section(_word("see the plan\n")),
                _heading("Plan"),
                _bullet(_word("mail "), _word(word, bold=True)),
            ),
        },
        lambda read: f"see the plan\n## Plan\n- mail **{read}**",
    ),
    (
        lambda word: {"text": "", "files": [{"name": f"to {word}"}]},
        lambda read: f"[file: to {read}]",
    ),
    # A forwarded message is an attachment holding the original's blocks; the
    # post's text says only what the forwarder wrote.
    (
        lambda word: {
            "text": "list the headings",
            "blocks": _blocks(_section(_word("list the headings"))),
            "attachments": [
                {
                    "is_share": True,
                    "is_msg_unfurl": True,
                    "text": word,
                    "blocks": _blocks(_heading(word)),
                    "from_url": "https://example.slack.com/archives/C1/p1",
                }
            ],
        },
        lambda read: (
            f"list the headings\n\n## {read}\n\n"
            "https://example.slack.com/archives/C1/p1"
        ),
    ),
]


def test_a_reply_is_read_whole_behind_its_speaker_with_its_words_masked():
    # Names are not masked, even one that a pattern would find.
    names = {"U0AAA": "iwamot", "U0BBB": "secret"}
    speakers = [
        ("U123", "@U123: "),
        ("U0AAA", "@iwamot: "),
        ("U0BBB", "@secret: "),
        ("UBOT", ""),
    ]
    patterns = [
        (re.compile(r"\b[\w.]+@[\w.]+\b"), "[EMAIL]"),
        (re.compile("secret"), "[S]"),
    ]
    words = [
        ("plan", "plan"),
        ("a@example.com", "[EMAIL]"),
        ("日本 secret", "日本 [S]"),
    ]
    for (user, speaker), (say, read), (word, masked), enabled in product(
        speakers, SAYINGS, words, [False, True]
    ):
        reply = {"user": user, **say(word)}
        given = deepcopy(reply)
        text = build_reply_text(
            reply,
            "UBOT",
            masks=masks_to_apply(patterns, enabled=enabled),
            display_names=names,
        )
        assert text == speaker + read(masked if enabled else word), reply
        assert reply == given


def test_a_mention_is_read_as_the_name_of_who_is_mentioned():
    for (mentioned, name), in_blocks in product(
        [("UBOT", "UBOT"), ("U0AAA", "iwamot"), ("U123", "U123")], [False, True]
    ):
        reply: dict = {"user": "U123", "text": f"<@{mentioned}> list"}
        if in_blocks:
            mention = {"type": "user", "user_id": mentioned}
            reply["blocks"] = _blocks(_section(mention, _word(" list")))
        text = build_reply_text(
            reply,
            "UBOT",
            masks=(),
            display_names={"U0AAA": "iwamot"},
        )
        assert text == f"@U123: @{name} list", reply


# --- the conversation ------------------------------------------------------------

BOT = "UBOT0"
IMAGE = FileBlock(modality="image", item={"type": "image_url", "image_url": {}})
DOCUMENT = FileBlock(modality="document", item={"type": "file", "file": {}})
VIDEO = FileBlock(modality="video", item={"type": "file", "file": {"v": 1}})
FILES = {"F_IMG": IMAGE, "F_DOC": DOCUMENT, "F_VID": VIDEO}


def _said(text: str) -> dict:
    return {"type": "text", "text": text}


def _asks(text: str, *files: object) -> dict:
    return {"user": "U0AAA", "text": text, "files": list(files)}


def _opening(text: str) -> dict:
    return {
        "user": BOT,
        "text": text,
        "metadata": {"event_type": "cobito_opening", "event_payload": {}},
    }


def _user(*content: dict) -> list[dict]:
    return [{"role": "user", "content": list(content)}]


# Each kind of reply a thread may hold, with the message it becomes, if any.
REPLIES: list[tuple[dict, list[dict]]] = [
    ({"user": "U0AAA", "text": "ask"}, _user(_said("@iwamot: ask"))),
    (
        {"user": BOT, "text": "answer"},
        [{"role": "assistant", "content": "answer"}],
    ),
    # What opens the answer to a request from outside Slack is the bot's post
    # but not its words.
    (_opening("**Open issues**"), _user(_said("**Open issues**"))),
    (_opening(" "), []),
    # The request itself is there only while it is answered.
    ({"text": "Summarize."}, _user(_said("Summarize."))),
    # Documents go ahead of the text, images and videos behind it.
    (
        _asks("see", {"id": "F_IMG"}, {"id": "F_DOC"}, {"id": "F_VID"}),
        _user(DOCUMENT.item, _said("@iwamot: see"), IMAGE.item, VIDEO.item),
    ),
    (
        _asks("one", {"id": "F_VID"}, {"id": "F_IMG"}),
        _user(_said("@iwamot: one"), VIDEO.item, IMAGE.item),
    ),
    # Entries that name no file, and files that were not fetched.
    (
        _asks("hi", "not-a-dict", {"id": 123}, {"id": "F_UNKNOWN"}, {"id": "F_IMG"}),
        _user(_said("@iwamot: hi"), IMAGE.item),
    ),
    (
        {"user": "U0AAA", "text": "again", "files": "not a list"},
        _user(_said("@iwamot: again")),
    ),
]


def test_a_thread_is_given_in_order_without_what_the_bot_posted_last():
    for size in range(5):
        for picked in product(REPLIES, repeat=size):
            replies = [reply for reply, _ in picked]
            given = deepcopy(replies)
            messages = build_reply_messages(
                replies,
                BOT,
                file_blocks_by_id=FILES,
                masks=(),
                display_names={"U0AAA": "iwamot"},
            )
            kept = list(picked)
            while kept and kept[-1][0].get("user") == BOT:
                kept.pop()
            assert messages == [m for _, becomes in kept for m in becomes], replies
            assert replies == given


def test_without_a_bot_id_nothing_is_taken_for_the_bots():
    # A request from outside Slack has no user, and is not dropped for it.
    replies = [
        ({"user": "U0AAA", "text": "ask"}, "@iwamot: ask"),
        ({"user": BOT, "text": "answer"}, "@UBOT0: answer"),
        ({"text": "Summarize the open issues."}, "Summarize the open issues."),
    ]
    for size in range(4):
        for picked in product(replies, repeat=size):
            assert build_reply_messages(
                [reply for reply, _ in picked],
                None,
                file_blocks_by_id={},
                masks=(),
                display_names={"U0AAA": "iwamot"},
            ) == [m for _, text in picked for m in _user(_said(text))]


# What caching is asked for with, and the mark it leaves.
CACHINGS: list[tuple[bool, str | None, dict]] = [
    (False, "1h", {}),
    (True, None, {"cache_control": {"type": "ephemeral"}}),
    (True, "5m", {"cache_control": {"type": "ephemeral", "ttl": "5m"}}),
]


def test_the_last_two_user_messages_end_on_a_cache_point_when_there_are_two():
    kinds: list[dict] = [
        {"role": "system", "content": [_said("Be brief.")]},
        {"role": "assistant", "content": "answer"},
        {"role": "user", "content": [_said("ask")]},
        {"role": "user", "content": [DOCUMENT.item, _said("see"), IMAGE.item]},
    ]
    for size, (enabled, ttl, mark) in product(range(5), CACHINGS):
        for picked in product(kinds, repeat=size):
            messages = list(picked)
            given = deepcopy(messages)
            marked = with_cache_points(
                messages, prompt_caching_enabled=enabled, prompt_caching_ttl=ttl
            )
            asked = [i for i, m in enumerate(given) if m["role"] == "user"]
            expected = [deepcopy(message) for message in given]
            if len(asked) >= 2:
                for i in asked[-2:]:
                    expected[i]["content"][-1].update(mark)
            assert marked == expected
            # A file's item is used again when the reply is sent again.
            assert messages == given


def test_the_model_is_given_the_prompt_and_then_the_thread_as_the_settings_say():
    replies = [
        {"user": "U0AAA", "text": "my code is 42"},
        {"user": BOT, "text": "noted"},
        _asks("and this?", {"id": "F_IMG"}),
    ]
    for size, redacts, (enabled, ttl, mark) in product(
        range(len(replies) + 1), (False, True), CACHINGS
    ):
        thread = replies[:size]
        given = deepcopy(thread)
        system, *messages = build_conversation_messages(
            thread,
            bot_user_id=BOT,
            file_blocks=FILES,
            display_names={"U0AAA": "iwamot"},
            system_prompt_template="You are <@{bot_user_id}>.",
            masks=[(re.compile("42"), "[CODE]")] if redacts else (),
            prompt_caching_enabled=enabled,
            prompt_caching_ttl=ttl,
        )
        assert system == {
            "role": "system",
            "content": [{**_said(f"You are <@{BOT}>."), **mark}],
        }
        code = "[CODE]" if redacts else "42"
        # Only two user messages are marked, and the last one is a person's.
        end = mark if size == 3 else {}
        expected = [
            *_user({**_said(f"@iwamot: my code is {code}"), **end}),
            {"role": "assistant", "content": "noted"},
            *_user(_said("@iwamot: and this?"), {**IMAGE.item, **end}),
        ]
        # The bot's last reply is nothing to answer.
        assert messages == expected[: {0: 0, 1: 1, 2: 1, 3: 3}[size]]
        assert thread == given


# Replies whose cost differs from a naive reading of their `text`: JSON
# escaping (a Japanese character travels as six bytes, not three), the
# Markdown mrkdwn becomes, a reply read from its blocks (Slack's summary
# leaves a table out of `text`), a non-string `text`, a name standing in for
# a longer ID, a masked word, and the files a reply names.
LISTED = {
    "text": "Here they are:",
    "blocks": _blocks(_section(_word("Here they are:"))),
}
TABLE = {
    "type": "table",
    "rows": [
        [_blocks(_section(_word("fruit")))[0]],
        [_blocks(_section(_word("apple")))[0]],
    ],
}
ESTIMATED: list[dict] = [
    *(
        {"text": text}
        for text in (
            "",
            "aaaa",
            "hello",
            "ああああ",
            "*bold*",
            '"\\\n\t\x01',
            "hi <@U0AAAAAAAAA> 😀",
        )
    ),
    {"text": None},
    LISTED,
    {**LISTED, "blocks": [*LISTED["blocks"], TABLE]},
    {"text": "look", "files": [{"id": "F1", "name": "a.png"}]},
    {"text": "", "files": [{"id": "F1", "title": "表", "name": "t.csv"}]},
]


@pytest.mark.parametrize("names", [{}, {"U0AAAAAAAAA": "iwamot", "U0AAA": "山田"}])
def test_a_reply_adds_to_the_payload_what_cobito_estimates_it_at(names: dict[str, str]):
    # Cobito cuts a thread to the payload's limit by its estimates. An
    # estimate may add a fixed allowance, which must leave room for the
    # separator before the next message, but must not drift with what the
    # reply says.
    masks = [(re.compile("o"), "[O]")]
    allowances: dict[str, set[int]] = {"user": set(), "assistant": set()}
    for user, said in product(("U0AAA", "U0AAAAAAAAA", BOT), ESTIMATED):
        reply = {"user": user, **said}
        # The bot's last reply is dropped, so somebody else's comes after it.
        thread = [
            {"user": "U0AAA", "text": "open"},
            reply,
            {"user": "U0AAA", "text": "close"},
        ]
        message = build_reply_messages(
            thread,
            BOT,
            file_blocks_by_id={},
            masks=masks,
            display_names=names,
        )[1]
        estimate = reply_payload_bytes(
            reply,
            bot_user_id=BOT,
            display_names=names,
            masks=masks,
        )
        # As LiteLLM encodes it.
        allowances[message["role"]].add(estimate - len(json.dumps(message)))
    for role, allowance in allowances.items():
        assert len(allowance) == 1, (role, allowance)
        assert min(allowance) >= len(", ")


# --- the files ----------------------------------------------------------------------

# The formats LiteLLM knows only by their file extensions.
BY_EXTENSION = {
    "mkv": "video/mkv",
    "mov": "video/mov",
    "flv": "video/flv",
    "wmv": "video/wmv",
    "three_gp": "video/3gp",
}


def test_every_format_reaches_bedrock_as_what_it_is_within_the_overhead_allowed():
    for format_, (modality, mime_types) in CONVERSE_FORMATS.items():
        for name, data in product([None, "", "spec.pdf", "日" * 255], ["", "AAAA"]):
            selection = FileToFetch(
                file_id="F1",
                url="https://files.slack.com/F1",
                modality=modality,
                format=format_,
                name=name,
                editable=False,
            )
            block = build_file_block(selection, data_base64=data)
            mime_type = BY_EXTENSION.get(format_, mime_types[0])
            url = f"data:{mime_type};base64,{data}"
            item: dict = (
                {"type": "image_url", "image_url": {"url": url}}
                if modality == "image"
                else {
                    "type": "file",
                    "file": {"filename": name or "unnamed", "file_data": url},
                }
            )
            assert block == FileBlock(modality=modality, item=item), format_

            # What LiteLLM sends Bedrock for it.
            sent: dict = dict(BedrockImageProcessor.process_image_sync(url))
            assert list(sent) == [modality], format_
            # Of formats that share a media type, a file is taken as the first.
            assert CONVERSE_FORMATS[sent[modality]["format"]][1] == mime_types
            assert (
                len(json.dumps(sent)) - len(data) + len(", ")
                <= FILE_BLOCK_OVERHEAD_BYTES
            ), format_


def test_a_format_nobody_knows_is_sent_as_plain_bytes():
    for modality, name in product(("image", "document", "video"), ("png", "a.xyz")):
        selection = FileToFetch(
            file_id="F1",
            url="https://files.slack.com/F1",
            modality=modality,
            format="xyz",
            name=name,
            editable=False,
        )
        block = build_file_block(selection, data_base64="AAAA")
        assert block.modality == modality
        assert "data:application/octet-stream;base64,AAAA" in json.dumps(block.item)


def test_a_replys_files_are_parted_into_documents_and_media_in_order():
    modalities: tuple[Modality, ...] = ("document", "document", "image", "video")
    fetched = {
        f"F{n}": FileBlock(modality=modality, item={"type": "file", "n": n})
        for n, modality in enumerate(modalities)
    }
    given = deepcopy(fetched)
    # A file that was not downloaded, and what is no file.
    others: list[object] = [{"id": "F9"}, {"id": 1}, {}, "F1", None]
    for size in range(len(fetched) + 1):
        for picked in permutations(fetched, size):
            for other in others:
                files = [other, *({"id": each} for each in picked), other]
                documents, media = _file_items_of({"files": files}, fetched)
                assert [item["n"] for item in documents] == [
                    int(each[1:]) for each in picked if each in ("F0", "F1")
                ]
                assert [item["n"] for item in media] == [
                    int(each[1:]) for each in picked if each in ("F2", "F3")
                ]
    for reply in ({}, {"files": None}, {"files": "F1"}, {"files": {"id": "F1"}}):
        assert _file_items_of(reply, fetched) == ([], [])
    assert fetched == given
