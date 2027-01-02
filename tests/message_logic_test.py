import json
import re

import pytest
from cobito import FileToFetch, Masks, Modality, reply_payload_bytes
from litellm.litellm_core_utils.prompt_templates.factory import BedrockImageProcessor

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

BOT = "UBOT0"
NAMES = {"U0AAA": "iwamot", "U0BBB": "secret"}
IMAGE = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
DOCUMENT = {"type": "file", "file": {"filename": "a.pdf"}}
VIDEO = {"type": "file", "file": {"filename": "a.mp4"}}
FILES = {
    "F_IMG": FileBlock(modality="image", item=IMAGE),
    "F_DOC": FileBlock(modality="document", item=DOCUMENT),
    "F_VID": FileBlock(modality="video", item=VIDEO),
}
CACHED = {"cache_control": {"type": "ephemeral"}}
CACHED_5M = {"cache_control": {"type": "ephemeral", "ttl": "5m"}}


def _said(text: str) -> dict:
    return {"type": "text", "text": text}


def _user(*content: dict) -> dict:
    return {"role": "user", "content": list(content)}


# --- the messages -------------------------------------------------------------


@pytest.mark.parametrize(
    ("template", "bot_user_id", "expected"),
    [
        ("I am {bot_user_id}.", "U1", "I am U1."),
        ("I am {bot_user_id}.", None, "I am None."),
        ("Be brief.", "U1", "Be brief."),
        # Doubled, a brace stands for one.
        ("{{x}} {bot_user_id}", "U1", "{x} U1"),
        # Braces that name nothing else stay as written.
        ('{bot_user_id} {"a": 1}', "U1", 'U1 {"a": 1}'),
        ("{bot_user_id} {", "U1", "U1 {"),
        ("{bot_user_id} }", "U1", "U1 }"),
        ("{bot_user_id} {}", "U1", "U1 {}"),
        ("{bot_user_id} {0}", "U1", "U1 {0}"),
        ("{bot_user_id} {x}", "U1", "U1 {x}"),
        ("{bot_user_id} {bot_user_id.x}", "U1", "U1 {bot_user_id.x}"),
        ("{bot_user_id} {bot_user_id!z}", "U1", "U1 {bot_user_id!z}"),
        ("{bot_user_id} {x}", None, "None {x}"),
        ("{bot_user_id} {bot_user_id[a]}", "U1", "U1 {bot_user_id[a]}"),
        ("{bot_user_id} {bot_user_id:>5}", None, "None {bot_user_id:>5}"),
        # A width that no memory holds.
        (
            "{bot_user_id} {bot_user_id:>1000000000000000}",
            "U1",
            "U1 {bot_user_id:>1000000000000000}",
        ),
    ],
)
def test_filled_in(template: str, bot_user_id: str | None, expected: str):
    assert _filled_in(template, bot_user_id) == expected


def _system(**item: object) -> dict:
    return {"role": "system", "content": [{"type": "text", **item}]}


@pytest.mark.parametrize(
    ("template", "bot_user_id", "enabled", "ttl", "expected"),
    [
        # Slack's mrkdwn is read as Markdown.
        ("*Hello* 日本", "U1", False, None, _system(text="**Hello** 日本")),
        ("_Welcome_", "U1", False, None, _system(text="*Welcome*")),
        ("~bye~", "U1", False, None, _system(text="~~bye~~")),
        (
            "You are <@{bot_user_id}>.",
            "U1",
            False,
            None,
            _system(text="You are <@U1>."),
        ),
        ("You are {bot_user_id}.", None, False, None, _system(text="You are None.")),
        # The cache point, when it is asked for.
        ("Hi", "U1", False, "1h", _system(text="Hi")),
        ("Hi", "U1", True, None, _system(text="Hi", **CACHED)),
        ("Hi", "U1", True, "", _system(text="Hi", **CACHED)),
        ("Hi", "U1", True, "5m", _system(text="Hi", **CACHED_5M)),
    ],
)
def test_build_system_message(
    template: str,
    bot_user_id: str | None,
    enabled: bool,
    ttl: str | None,
    expected: dict,
):
    assert build_system_message(template, bot_user_id, enabled, ttl) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", {"role": "assistant", "content": ""}),
        ("日本\n", {"role": "assistant", "content": "日本\n"}),
        ('{"a": 1}', {"role": "assistant", "content": '{"a": 1}'}),
    ],
)
def test_build_assistant_message(text: str, expected: dict):
    assert build_assistant_message(text) == expected


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ([], {"role": "user", "content": []}),
        (
            [DOCUMENT, _said("日本"), IMAGE],
            {"role": "user", "content": [DOCUMENT, _said("日本"), IMAGE]},
        ),
    ],
)
def test_build_user_message(content: list[dict], expected: dict):
    assert build_user_message(content) == expected


@pytest.mark.parametrize(
    ("tool_call_id", "name", "content", "expected"),
    [
        (
            "t1",
            "n_0_a",
            "sunny",
            {"tool_call_id": "t1", "role": "tool", "name": "n_0_a", "content": "sunny"},
        ),
        (
            "",
            "日本",
            "",
            {"tool_call_id": "", "role": "tool", "name": "日本", "content": ""},
        ),
    ],
)
def test_build_tool_message(tool_call_id: str, name: str, content: str, expected: dict):
    message = build_tool_message(tool_call_id=tool_call_id, name=name, content=content)

    assert message == expected


# --- what a reply says --------------------------------------------------------


def _section(*elements: dict) -> dict:
    return {"type": "rich_text_section", "elements": list(elements)}


def _blocks(*elements: dict) -> list[dict]:
    return [{"type": "rich_text", "elements": list(elements)}]


EMAIL_MASK = (re.compile(r"\b[\w.]+@[\w.]+\b"), "[EMAIL]")
SECRET_MASK = (re.compile("secret"), "[S]")


@pytest.mark.parametrize(
    ("reply", "masks", "expected"),
    [
        ({"user": "U123", "text": "plan"}, (), "@U123: plan"),
        ({"user": "U0AAA", "text": "plan"}, (), "@iwamot: plan"),
        # The bot's own words, and nobody's.
        ({"user": BOT, "text": "plan"}, (), "plan"),
        ({"text": "plan"}, (), "plan"),
        ({"user": "U123", "text": "*plan*"}, (), "@U123: **plan**"),
        # Whoever is mentioned is read by name.
        ({"user": "U123", "text": "<@U0AAA> list"}, (), "@U123: @iwamot list"),
        ({"user": "U123", "text": "<@U123> list"}, (), "@U123: @U123 list"),
        ({"user": "U123", "text": f"<@{BOT}> list"}, (), "@U123: @UBOT0 list"),
        (
            {
                "user": "U123",
                "text": "<@U0AAA> list",
                "blocks": _blocks(
                    _section({"type": "user", "user_id": "U0AAA"}, _said(" list"))
                ),
            },
            (),
            "@U123: @iwamot list",
        ),
        # Slack's text leaves out what only the blocks hold in full.
        (
            {"user": "U123", "text": "...", "blocks": _blocks(_section(_said("plan")))},
            (),
            "@U123: plan",
        ),
        (
            {
                "user": "U123",
                "text": "Plan ...",
                "blocks": _blocks(
                    _section(_said("see the plan\n")),
                    {
                        "type": "rich_text_header",
                        "level": 2,
                        "elements": [_said("Plan")],
                    },
                    {
                        "type": "rich_text_list",
                        "style": "bullet",
                        "indent": 0,
                        "elements": [
                            _section(
                                _said("mail "),
                                {**_said("a@example.com"), "style": {"bold": True}},
                            )
                        ],
                    },
                ),
            },
            [EMAIL_MASK],
            "@U123: see the plan\n## Plan\n- mail **[EMAIL]**",
        ),
        # A forwarded message is an attachment that holds the original's blocks.
        (
            {
                "user": "U123",
                "text": "list the headings",
                "blocks": _blocks(_section(_said("list the headings"))),
                "attachments": [
                    {
                        "is_share": True,
                        "is_msg_unfurl": True,
                        "text": "secret plan",
                        "blocks": _blocks(
                            {
                                "type": "rich_text_header",
                                "level": 2,
                                "elements": [_said("secret plan")],
                            }
                        ),
                        "from_url": "https://example.slack.com/archives/C1/p1",
                    }
                ],
            },
            [SECRET_MASK],
            (
                "@U123: list the headings\n\n## [S] plan\n\n"
                "https://example.slack.com/archives/C1/p1"
            ),
        ),
        # A file's name is masked too.
        (
            {"user": "U123", "text": "", "files": [{"name": "to a@example.com"}]},
            [EMAIL_MASK],
            "@U123: [file: to [EMAIL]]",
        ),
        # Names are not masked, even one that a pattern would find.
        (
            {"user": "U0BBB", "text": "日本 secret a@example.com"},
            [EMAIL_MASK, SECRET_MASK],
            "@secret: 日本 [S] [EMAIL]",
        ),
        (
            {"user": "U123", "text": "testXexample.com"},
            [EMAIL_MASK],
            "@U123: testXexample.com",
        ),
        # The patterns are applied in order, each to what the one before left.
        (
            {"user": BOT, "text": "one two"},
            [(re.compile("one"), "two"), (re.compile("two"), "3")],
            "3 3",
        ),
        (
            {"user": BOT, "text": "one two"},
            [(re.compile("two"), "3"), (re.compile("one"), "two")],
            "two 3",
        ),
    ],
)
def test_build_reply_text(reply: dict, masks: Masks, expected: str):
    text = build_reply_text(reply, BOT, masks=masks, display_names=NAMES)

    assert text == expected


@pytest.mark.parametrize(
    ("patterns", "enabled", "expected"),
    [
        ([EMAIL_MASK, SECRET_MASK], True, [EMAIL_MASK, SECRET_MASK]),
        ([EMAIL_MASK, SECRET_MASK], False, ()),
    ],
)
def test_masks_to_apply(patterns: Masks, enabled: bool, expected: Masks):
    assert masks_to_apply(patterns, enabled=enabled) == expected


# --- the conversation ---------------------------------------------------------


def _opening(text: str) -> dict:
    return {
        "user": BOT,
        "text": text,
        "metadata": {"event_type": "cobito_opening", "event_payload": {}},
    }


ASK = {"user": "U0AAA", "text": "ask"}
ASKED = _user(_said("@iwamot: ask"))
ANSWER = {"user": BOT, "text": "answer"}
ANSWERED = {"role": "assistant", "content": "answer"}


@pytest.mark.parametrize(
    ("replies", "bot_user_id", "expected"),
    [
        ([], BOT, []),
        ([ASK], BOT, [ASKED]),
        ([ASK, ANSWER, ASK], BOT, [ASKED, ANSWERED, ASKED]),
        # What the bot posted last is nothing to answer.
        ([ASK, ANSWER], BOT, [ASKED]),
        ([ASK, ANSWER, ANSWER], BOT, [ASKED]),
        ([ANSWER], BOT, []),
        ([ASK, _opening("**Open issues**")], BOT, [ASKED]),
        # What opens the answer to a request from outside Slack is the bot's
        # post but not its words.
        (
            [_opening("**Open issues**"), ASK],
            BOT,
            [_user(_said("**Open issues**")), ASKED],
        ),
        ([_opening(" "), ASK], BOT, [ASKED]),
        # The request itself has no user.
        (
            [ANSWER, {"text": "Summarize."}],
            BOT,
            [ANSWERED, _user(_said("Summarize."))],
        ),
        # Documents go ahead of the text, images and videos behind it.
        (
            [
                {
                    "user": "U0AAA",
                    "text": "see",
                    "files": [{"id": "F_IMG"}, {"id": "F_DOC"}, {"id": "F_VID"}],
                }
            ],
            BOT,
            [_user(DOCUMENT, _said("@iwamot: see"), IMAGE, VIDEO)],
        ),
        # Without a bot ID nothing is taken for the bot's.
        (
            [ASK, ANSWER],
            None,
            [ASKED, _user(_said("@UBOT0: answer"))],
        ),
        (
            [ASK, {"text": "Summarize."}],
            None,
            [ASKED, _user(_said("Summarize."))],
        ),
    ],
)
def test_build_reply_messages(
    replies: list[dict], bot_user_id: str | None, expected: list[dict]
):
    messages = build_reply_messages(
        replies, bot_user_id, file_blocks_by_id=FILES, masks=(), display_names=NAMES
    )

    assert messages == expected


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ({"files": []}, ([], [])),
        (
            {"files": [{"id": "F_VID"}, {"id": "F_DOC"}, {"id": "F_IMG"}]},
            ([DOCUMENT], [VIDEO, IMAGE]),
        ),
        ({"files": [{"id": "F_IMG"}, {"id": "F_VID"}]}, ([], [IMAGE, VIDEO])),
        ({"files": [{"id": "F_DOC"}, {"id": "F_DOC"}]}, ([DOCUMENT, DOCUMENT], [])),
        # A file that was not downloaded, and what is no file.
        (
            {
                "files": [
                    {"id": "F_UNKNOWN"},
                    {"id": 1},
                    {},
                    "F_IMG",
                    None,
                    {"id": "F_IMG"},
                ]
            },
            ([], [IMAGE]),
        ),
        ({"files": None}, ([], [])),
        ({"files": "F_IMG"}, ([], [])),
        ({"files": {"id": "F_IMG"}}, ([], [])),
        ({"text": "hi"}, ([], [])),
    ],
)
def test_file_items_of(reply: dict, expected: tuple[list[dict], list[dict]]):
    assert _file_items_of(reply, FILES) == expected


SYSTEM = {"role": "system", "content": [_said("Be brief.")]}


@pytest.mark.parametrize(
    ("messages", "enabled", "ttl", "expected"),
    [
        # The last two of three user messages are marked.
        (
            [SYSTEM, ASKED, ANSWERED, ASKED, ASKED],
            True,
            None,
            [
                SYSTEM,
                ASKED,
                ANSWERED,
                _user({**_said("@iwamot: ask"), **CACHED}),
                _user({**_said("@iwamot: ask"), **CACHED}),
            ],
        ),
        # The mark goes on a message's last item.
        (
            [_user(DOCUMENT, _said("see"), IMAGE), ANSWERED, _user(_said("a"), VIDEO)],
            True,
            "5m",
            [
                _user(DOCUMENT, _said("see"), {**IMAGE, **CACHED_5M}),
                ANSWERED,
                _user(_said("a"), {**VIDEO, **CACHED_5M}),
            ],
        ),
        # One user message is not enough.
        ([SYSTEM, ASKED, ANSWERED], True, "5m", [SYSTEM, ASKED, ANSWERED]),
        ([], True, None, []),
        ([ASKED, ANSWERED, ASKED], False, "5m", [ASKED, ANSWERED, ASKED]),
        # A message with no item to mark stays as it is.
        ([_user(), _user(IMAGE)], True, None, [_user(), _user({**IMAGE, **CACHED})]),
        (
            [{"role": "user", "content": "hi"}, {"role": "user"}],
            True,
            None,
            [{"role": "user", "content": "hi"}, {"role": "user"}],
        ),
        (
            [_user(IMAGE), {"role": "user", "content": ["hi"]}],
            True,
            None,
            [_user({**IMAGE, **CACHED}), {"role": "user", "content": ["hi"]}],
        ),
    ],
)
def test_with_cache_points(
    messages: list[dict], enabled: bool, ttl: str | None, expected: list[dict]
):
    marked = with_cache_points(
        messages, prompt_caching_enabled=enabled, prompt_caching_ttl=ttl
    )

    assert marked == expected


CODE = {"user": "U0AAA", "text": "my code is 42"}


@pytest.mark.parametrize(
    ("replies", "masks", "enabled", "ttl", "expected"),
    [
        (
            [],
            (),
            False,
            None,
            [{"role": "system", "content": [_said("You are <@UBOT0>.")]}],
        ),
        (
            [CODE, ANSWER],
            [(re.compile("42"), "[CODE]")],
            False,
            "5m",
            [
                {"role": "system", "content": [_said("You are <@UBOT0>.")]},
                _user(_said("@iwamot: my code is [CODE]")),
            ],
        ),
        (
            [CODE],
            (),
            True,
            None,
            [
                {
                    "role": "system",
                    "content": [{**_said("You are <@UBOT0>."), **CACHED}],
                },
                _user(_said("@iwamot: my code is 42")),
            ],
        ),
        (
            [CODE, ANSWER, {**ASK, "files": [{"id": "F_IMG"}]}],
            (),
            True,
            "5m",
            [
                {
                    "role": "system",
                    "content": [{**_said("You are <@UBOT0>."), **CACHED_5M}],
                },
                _user({**_said("@iwamot: my code is 42"), **CACHED_5M}),
                ANSWERED,
                _user(_said("@iwamot: ask"), {**IMAGE, **CACHED_5M}),
            ],
        ),
    ],
)
def test_build_conversation_messages(
    replies: list[dict],
    masks: Masks,
    enabled: bool,
    ttl: str | None,
    expected: list[dict],
):
    messages = build_conversation_messages(
        replies,
        bot_user_id=BOT,
        file_blocks=FILES,
        display_names=NAMES,
        system_prompt_template="You are <@{bot_user_id}>.",
        masks=masks,
        prompt_caching_enabled=enabled,
        prompt_caching_ttl=ttl,
    )

    assert messages == expected


O_MASKS = [(re.compile("o"), "[O]")]
LONG_NAMES = {"U0AAAAAAAAA": "iwamot", "U0AAA": "山田"}
LISTED = _blocks(_section(_said("Here they are:")))
TABLE = {
    "type": "table",
    "rows": [_blocks(_section(_said("fruit"))), _blocks(_section(_said("apple")))],
}


# Cobito cuts a thread to the payload's limit by its estimate of each reply. An
# estimate may add a fixed allowance, with room for the separator before the
# next message, but must not drift with what the reply says: it is 7 bytes for
# a person's reply. The bot's last reply is dropped, so another comes after each.
@pytest.mark.parametrize(
    ("replies", "size", "estimate"),
    [
        ([{"user": "U0AAA", "text": ""}, ASK], 74, 81),
        ([{"user": "U0AAA", "text": "hello"}, ASK], 81, 88),
        ([{"user": "U0AAA", "text": "*bold*"}, ASK], 84, 91),
        # In JSON each of these takes more than one byte.
        ([{"user": "U0AAA", "text": "ああああ"}, ASK], 98, 105),
        ([{"user": "U0AAA", "text": '"\\\n\t\x01'}, ASK], 88, 95),
        # A name is not as long as the ID it stands for.
        ([{"user": "U0AAAAAAAAA", "text": "hi <@U0AAAAAAAAA> 😀"}, ASK], 91, 98),
        ([{"user": "U0AAA", "text": None}, ASK], 74, 81),
        ([{"user": "U0AAA", "text": "Here they are:", "blocks": LISTED}, ASK], 88, 95),
        # Slack's text leaves the table out.
        (
            [
                {"user": "U0AAA", "text": "Here they are:", "blocks": [*LISTED, TABLE]},
                ASK,
            ],
            121,
            128,
        ),
        (
            [
                {
                    "user": "U0AAA",
                    "text": "look",
                    "files": [{"id": "F1", "name": "a.png"}],
                },
                ASK,
            ],
            99,
            106,
        ),
        (
            [
                {
                    "user": "U0AAA",
                    "text": "",
                    "files": [{"id": "F1", "title": "表", "name": "t.csv"}],
                },
                ASK,
            ],
            96,
            103,
        ),
        # The bot's own words, with an allowance of 30 bytes.
        ([{"user": BOT, "text": ""}, ASK], 36, 66),
        ([{"user": BOT, "text": "*bold* ああ"}, ASK], 59, 89),
        ([{"user": BOT, "text": "hi <@U0AAAAAAAAA> 😀"}, ASK], 59, 89),
        (
            [{"user": BOT, "text": "Here they are:", "blocks": [*LISTED, TABLE]}, ASK],
            83,
            113,
        ),
        (
            [
                {
                    "user": BOT,
                    "text": "",
                    "files": [{"id": "F1", "title": "表", "name": "t.csv"}],
                },
                ASK,
            ],
            58,
            88,
        ),
    ],
)
def test_a_reply_costs_what_cobito_estimates(
    replies: list[dict], size: int, estimate: int
):
    message = build_reply_messages(
        replies,
        BOT,
        file_blocks_by_id=FILES,
        masks=O_MASKS,
        display_names=LONG_NAMES,
    )[0]
    estimated = reply_payload_bytes(
        replies[0], bot_user_id=BOT, display_names=LONG_NAMES, masks=O_MASKS
    )

    assert len(json.dumps(message)) == size
    assert estimated == estimate


# --- the files ----------------------------------------------------------------


def _file(modality: Modality, format_: str, name: str | None = "a") -> FileToFetch:
    return FileToFetch(
        file_id="F1",
        url="https://files.slack.com/F1",
        modality=modality,
        format=format_,
        name=name,
        editable=False,
    )


@pytest.mark.parametrize(
    ("selection", "data_base64", "expected"),
    [
        (
            _file("image", "png"),
            "AAAA",
            FileBlock(
                "image",
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,AAAA"},
                },
            ),
        ),
        (
            _file("document", "pdf", "spec.pdf"),
            "AAAA",
            FileBlock(
                "document",
                {
                    "type": "file",
                    "file": {
                        "filename": "spec.pdf",
                        "file_data": "data:application/pdf;base64,AAAA",
                    },
                },
            ),
        ),
        (
            _file("video", "mp4", None),
            "",
            FileBlock(
                "video",
                {
                    "type": "file",
                    "file": {
                        "filename": "unnamed",
                        "file_data": "data:video/mp4;base64,",
                    },
                },
            ),
        ),
        (
            _file("document", "txt", ""),
            "AAAA",
            FileBlock(
                "document",
                {
                    "type": "file",
                    "file": {
                        "filename": "unnamed",
                        "file_data": "data:text/plain;base64,AAAA",
                    },
                },
            ),
        ),
        # A format nobody knows is sent as plain bytes.
        (
            _file("image", "xyz"),
            "AAAA",
            FileBlock(
                "image",
                {
                    "type": "image_url",
                    "image_url": {"url": "data:application/octet-stream;base64,AAAA"},
                },
            ),
        ),
        (
            _file("document", "xyz", "a.xyz"),
            "AAAA",
            FileBlock(
                "document",
                {
                    "type": "file",
                    "file": {
                        "filename": "a.xyz",
                        "file_data": "data:application/octet-stream;base64,AAAA",
                    },
                },
            ),
        ),
    ],
)
def test_build_file_block(
    selection: FileToFetch, data_base64: str, expected: FileBlock
):
    assert build_file_block(selection, data_base64) == expected


# What the JSON of a file for Bedrock may take, its four bytes of content and the
# separator before the next item included.
MOST_SENT = FILE_BLOCK_OVERHEAD_BYTES + len("AAAA") - len(", ")


# LiteLLM makes a file for Bedrock out of the data URL, by its media type.
@pytest.mark.parametrize(
    ("selection", "data_url", "bedrock_format"),
    [
        (_file("document", "pdf"), "data:application/pdf;base64,AAAA", "pdf"),
        (_file("document", "csv"), "data:text/csv;base64,AAAA", "csv"),
        (_file("document", "doc"), "data:application/msword;base64,AAAA", "doc"),
        (
            _file("document", "docx"),
            "data:application/vnd.openxmlformats-officedocument.wordprocessingml.document;base64,AAAA",
            "docx",
        ),
        (_file("document", "xls"), "data:application/vnd.ms-excel;base64,AAAA", "xls"),
        (
            _file("document", "xlsx"),
            "data:application/vnd.openxmlformats-officedocument.spreadsheetml.sheet;base64,AAAA",
            "xlsx",
        ),
        (_file("document", "html"), "data:text/html;base64,AAAA", "html"),
        (_file("document", "txt"), "data:text/plain;base64,AAAA", "txt"),
        (_file("document", "md"), "data:text/markdown;base64,AAAA", "md"),
        (_file("video", "mp4"), "data:video/mp4;base64,AAAA", "mp4"),
        (_file("video", "webm"), "data:video/webm;base64,AAAA", "webm"),
        (_file("video", "mpeg"), "data:video/mpeg;base64,AAAA", "mpeg"),
        # It shares its media type with mpeg.
        (_file("video", "mpg"), "data:video/mpeg;base64,AAAA", "mpeg"),
        # The formats LiteLLM knows only by their file extensions.
        (_file("video", "mkv"), "data:video/mkv;base64,AAAA", "mkv"),
        (_file("video", "mov"), "data:video/mov;base64,AAAA", "mov"),
        (_file("video", "flv"), "data:video/flv;base64,AAAA", "flv"),
        (_file("video", "wmv"), "data:video/wmv;base64,AAAA", "wmv"),
        (_file("video", "three_gp"), "data:video/3gp;base64,AAAA", "three_gp"),
    ],
)
def test_build_file_block_as_bedrock_is_sent_it(
    selection: FileToFetch, data_url: str, bedrock_format: str
):
    block = build_file_block(selection, "AAAA")
    sent: dict = dict(BedrockImageProcessor.process_image_sync(data_url))

    assert block.item["file"]["file_data"] == data_url
    assert sent[selection.modality]["format"] == bedrock_format
    assert len(json.dumps(sent)) <= MOST_SENT


@pytest.mark.parametrize(
    ("selection", "data_url", "bedrock_format"),
    [
        (_file("image", "png"), "data:image/png;base64,AAAA", "png"),
        (_file("image", "jpeg"), "data:image/jpeg;base64,AAAA", "jpeg"),
        (_file("image", "gif"), "data:image/gif;base64,AAAA", "gif"),
        (_file("image", "webp"), "data:image/webp;base64,AAAA", "webp"),
    ],
)
def test_build_file_block_as_bedrock_is_sent_an_image(
    selection: FileToFetch, data_url: str, bedrock_format: str
):
    block = build_file_block(selection, "AAAA")
    sent: dict = dict(BedrockImageProcessor.process_image_sync(data_url))

    assert block.item["image_url"]["url"] == data_url
    assert sent["image"]["format"] == bedrock_format
    assert len(json.dumps(sent)) <= MOST_SENT
