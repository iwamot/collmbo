"""
Tests for MCP tools logic module.
"""

import base64
import itertools
import json
import re
from copy import deepcopy

from cobito import FileOutput
from mcp.types import (
    AudioContent,
    BlobResourceContents,
    CallToolResult,
    ContentBlock,
    EmbeddedResource,
    ImageContent,
    InputRequiredResult,
    ResourceLink,
    TextContent,
    TextResourceContents,
    Tool,
)

from app.mcp.tools_logic import (
    OWN_NAME_KEY,
    TEXT_BLOB_MIME_TYPES,
    _blob_text,
    _block_file,
    _block_text,
    _decode,
    _file_name,
    _last_segment,
    _link_text,
    _own_text,
    _rename_for_model,
    _structured_text,
    assign_model_tool_names,
    build_mcp_tool_name,
    parse_mcp_tool_name,
    render_call_result,
    render_tool_result,
    transform_mcp_listing_to_classic_tools,
    transform_mcp_spec_to_classic_tool,
)

SPEC_NAMES = [
    "",
    "tool1",
    "get_weather",
    "get_user_info",
    "tool-with-multiple-hyphens-in-name",
    "_",
    "__",
    "0",
    "0_x",
    "n_0_x",
    "日本",
]
AUTH_TYPES = {"none": "n", "user_federation": "u", "bearer": "b"}
SERVER_INDEXES = [0, 1, 3, 10, 12]


def test_a_name_says_whose_tool_it_is_and_no_two_tools_share_one():
    built: dict[str, tuple[str, str, int]] = {}
    for spec, auth_type, index in itertools.product(
        SPEC_NAMES, AUTH_TYPES, SERVER_INDEXES
    ):
        name = build_mcp_tool_name(spec, auth_type, index)
        assert name.startswith(f"{AUTH_TYPES[auth_type]}_{index}_"), name
        assert name.endswith(spec), name
        assert name not in built, (name, built[name])
        built[name] = (spec, auth_type, index)


# What a name may start with, and what may stand where the index goes: the
# indexes a name is built with, and what int() or str.isdigit() would also
# take.
PREFIXES = ["n", "u", "b", "x", "N", "", "unknown"]
INDEX_TEXTS = [
    "999999999",
    "1000000000",
    "9" * 5000,
    "0",
    "1",
    "3",
    "10",
    "12",
    "01",
    "00",
    "-1",
    "+1",
    " 1",
    "1 ",
    "²",
    "١",
    "1_0",
    "a",
    "invalidindex",
    "",
]
NAMES = [
    "search",
    "x_0_y",
    "n_x_y",
    "tool1",
    "get_weather",
    "invalid",
    "invalid_tool",
    "tool1_n",
    "n_0",
    "",
    *(
        f"{prefix}_{index}_{spec}"
        for prefix, index, spec in itertools.product(PREFIXES, INDEX_TEXTS, SPEC_NAMES)
    ),
]


WRITTEN = {abbreviation: auth_type for auth_type, abbreviation in AUTH_TYPES.items()}


def read_by_hand(name: str) -> tuple[str, str, int] | None:
    """The tool, auth type, and server index a name is written for, if any."""
    match = re.fullmatch(r"([nub])_(0|[1-9][0-9]{0,8})_(.*)", name, re.DOTALL)
    if match is None:
        return None
    return match[3], WRITTEN[match[1]], int(match[2])


def test_a_name_reads_as_what_it_was_written_for_and_any_other_as_nothing():
    for name in NAMES:
        assert parse_mcp_tool_name(name) == (read_by_hand(name) or ("", "", -1)), name


# Names the MCP specification allows (up to 128 letters, digits, `_`, `-`, and
# `.`), and ones it only advises against, by whether every provider takes them
# after a server's marker: OpenAI's function names and Amazon Bedrock's tool
# names are up to 64 letters, digits, `_`, and `-`.
KEPT_NAMES = ["getUser", "DATA_EXPORT_v2", "admin_tools_list", "a-b", "9", "x" * 60]
REFUSED_NAMES = [
    "admin.tools.list",
    "admin.tools_list",
    "admin_tools.list",
    "Admin.tools.list",
    ".",
    "..",
    "x" * 61,
    "x" * 127 + "a",
    "x" * 127 + "b",
    "a." * 64,
    "a b",
    "a/b",
    "日本",
    "日木",
    "²",
    "line\n",
]
EVERY_PROVIDER = re.compile(r"[a-zA-Z0-9_-]{1,64}")


def _built(names: list[str], auth_type: str = "none", index: int = 0) -> list[str]:
    return [build_mcp_tool_name(name, auth_type, index) for name in names]


def test_a_renamed_tool_has_a_name_every_provider_takes_for_each_attempt():
    made = {
        _rename_for_model(name, attempt): (name, attempt)
        for name in _built(REFUSED_NAMES)
        for attempt in range(4)
    }
    assert len(made) == len(REFUSED_NAMES) * 4
    for renamed, (name, attempt) in made.items():
        assert EVERY_PROVIDER.fullmatch(renamed), renamed
        assert _rename_for_model(name, attempt) == renamed
        # It is still the same server's, and reads as the tool it is.
        assert renamed.startswith("n_0_")
    assert _rename_for_model("n_0_admin.tools.list", 0).startswith(
        "n_0_admin_tools_list_"
    )


def test_every_tool_of_a_server_has_its_own_name_that_every_provider_takes():
    names = [*KEPT_NAMES, *REFUSED_NAMES]
    for auth_type, index in itertools.product(AUTH_TYPES, SERVER_INDEXES[:3]):
        built = _built(names, auth_type, index)
        assigned = assign_model_tool_names(built)
        assert set(assigned) == set(built)
        assert len(set(assigned.values())) == len(built)
        for name, given in zip(names, built, strict=True):
            assert EVERY_PROVIDER.fullmatch(assigned[given]), name
            assert (assigned[given] == given) is (name in KEPT_NAMES), name
            # It still says whose tool it is.
            assert parse_mcp_tool_name(assigned[given])[1:] == (auth_type, index)
            # Neither the server's other tools nor their order change it.
            assert assign_model_tool_names([given]) == {given: assigned[given]}
        assert assign_model_tool_names(reversed(built)) == assigned
    assert assign_model_tool_names([]) == {}
    # Half of a surrogate pair, which UTF-8 does not write.
    (renamed,) = assign_model_tool_names(["n_0_\ud800"]).values()
    assert EVERY_PROVIDER.fullmatch(renamed)


def test_a_name_made_for_one_tool_is_not_taken_from_another_that_has_it():
    for name in _built(REFUSED_NAMES):
        first, second = (_rename_for_model(name, attempt) for attempt in range(2))
        for taken in ([first], [first, second]):
            for listed in ([name, *taken], [*taken, name]):
                assigned = assign_model_tool_names(listed)
                assert {assigned[own] for own in taken} == set(taken)
                assert assigned[name] not in taken
                assert EVERY_PROVIDER.fullmatch(assigned[name])


def test_a_listing_is_offered_in_order_and_a_renamed_tool_keeps_its_own_name():
    names = [*KEPT_NAMES, *REFUSED_NAMES]
    for listed, (auth_type, short), index in itertools.product(
        ([], names, names[::-1]), AUTH_TYPES.items(), [0, 12]
    ):
        specs = [
            Tool(name=name, description=f"does {name}", input_schema={})
            for name in listed
        ]
        given = deepcopy(specs)
        tools = transform_mcp_listing_to_classic_tools(
            mcp_specs=specs, auth_type=auth_type, server_index=index
        )
        assert [tool["function"]["description"] for tool in tools] == [
            f"does {name}" for name in listed
        ]
        for tool, name in zip(tools, listed, strict=True):
            offered = tool["function"]["name"]
            assert EVERY_PROVIDER.fullmatch(offered)
            if offered == f"{short}_{index}_{name}":
                assert set(tool) == {"type", "function"}
            else:
                assert tool[OWN_NAME_KEY] == name
        assert specs == given


# What a schema may leave out, with what it is given then.
SCHEMA_TYPE: list[tuple[dict, dict]] = [
    ({}, {"type": "object"}),
    ({"type": "object"}, {"type": "object"}),
]
SCHEMA_PROPERTIES: list[tuple[dict, dict]] = [({}, {"properties": {}})] + [
    ({"properties": properties}, {"properties": properties})
    for properties in (
        {},
        {"param": {"type": "string"}},
        {"param": {"type": "string", "format": "invalid"}},
        {"param": {"type": "string", "format": "date-time"}},
        {"a": {"type": "object", "properties": {"b": {}}}, "type": {}},
    )
]
SCHEMA_REST: list[dict] = [
    {},
    {"required": ["param"], "additionalProperties": False, "$defs": {"日": {}}},
]


def test_a_tool_is_offered_under_its_name_with_its_schema_made_whole():
    for (type_, whole_type), (properties, whole_properties), rest in itertools.product(
        SCHEMA_TYPE, SCHEMA_PROPERTIES, SCHEMA_REST
    ):
        for name, description, offered in itertools.product(
            ["test_tool", "admin.tools.list"],
            [None, "", "Test tool"],
            ["n_0_test_tool", "u_2_renamed"],
        ):
            schema = {**type_, **properties, **rest}
            spec = Tool(name=name, description=description, input_schema=schema)
            given = deepcopy(spec)
            assert transform_mcp_spec_to_classic_tool(mcp_spec=spec, name=offered) == {
                "type": "function",
                "function": {
                    "name": offered,
                    # One without a description still has one for the model.
                    "description": description or f"Tool which performs {name}",
                    "parameters": {**whole_type, **whole_properties, **rest},
                },
            }
            assert spec == given


def _text(text: str) -> TextContent:
    return TextContent(type="text", text=text)


def _blob(
    data: bytes, mime_type: str | None, uri: str = "file:///r"
) -> EmbeddedResource:
    return EmbeddedResource(
        type="resource",
        resource=BlobResourceContents(
            uri=uri,
            mime_type=mime_type,
            blob=base64.b64encode(data).decode(),
        ),
    )


def _png() -> ImageContent:
    return ImageContent(
        type="image", data=base64.b64encode(b"png").decode(), mime_type="image/png"
    )


def _resource(text: str, uri: str = "file:///a") -> EmbeddedResource:
    return EmbeddedResource(
        type="resource", resource=TextResourceContents(uri=uri, text=text)
    )


def test_text_that_utf_8_cannot_hold_still_makes_a_file():
    for text, written in (("a\ud800b", b"a?b"), ("日本", "日本".encode())):
        file = _block_file(_resource(text))
        assert file is not None
        assert file.data == written


# Each block a tool result may carry, with the text it contributes when the
# server's files stay out of the thread and when they go to it, and the file
# it goes as.
BLOCKS: list[tuple[ContentBlock, str, str, FileOutput | None]] = [
    (_text("hello"), "hello", "hello", None),
    (_text(""), "", "", None),
    (_text("a\nb"), "a\nb", "a\nb", None),
    # An image with nothing in it is no file, since Slack refuses empty ones.
    (
        ImageContent(type="image", data="", mime_type="image/png"),
        "[image omitted]",
        "[image omitted]",
        None,
    ),
    (
        _png(),
        "[image omitted]",
        "[image sent to the thread as image.png]",
        FileOutput(name="image.png", data=b"png"),
    ),
    (
        AudioContent(
            type="audio", data=base64.b64encode(b"mp3").decode(), mime_type="audio/mpeg"
        ),
        "[audio omitted]",
        "[audio sent to the thread as audio.mp3]",
        FileOutput(name="audio.mp3", data=b"mp3"),
    ),
    (
        AudioContent(type="audio", data="", mime_type="audio/wav"),
        "[audio omitted]",
        "[audio omitted]",
        None,
    ),
    # A text resource is read as text, and is a file as well.
    (
        _resource("body", "file:///dir/notes.md"),
        "body",
        "body",
        FileOutput(name="notes.md", data=b"body"),
    ),
    (_resource(""), "", "", None),
    # A blob reads as text when its media type is text.
    (
        _blob(b'{"a": 1}', "application/json"),
        '{"a": 1}',
        '{"a": 1}',
        FileOutput(name="r", data=b'{"a": 1}'),
    ),
    (
        _blob(b'{"a": 1}', "application/json", "file:///"),
        '{"a": 1}',
        '{"a": 1}',
        FileOutput(name="resource.json", data=b'{"a": 1}'),
    ),
    (
        _blob("日本".encode(), "text/plain"),
        "日本",
        "日本",
        FileOutput(name="r", data="日本".encode()),
    ),
    (
        _blob(b"<x/>", "image/svg+xml"),
        "<x/>",
        "<x/>",
        FileOutput(name="r", data=b"<x/>"),
    ),
    (
        _blob(b"\xff\xfe", "text/plain"),
        "��",
        "��",
        FileOutput(name="r", data=b"\xff\xfe"),
    ),
    (_blob(b"", "text/plain"), "", "", None),
    (
        _blob(b"%PDF", "application/pdf", "file:///r/report%20v1.pdf"),
        "[resource omitted]",
        "[resource sent to the thread as report v1.pdf]",
        FileOutput(name="report v1.pdf", data=b"%PDF"),
    ),
    (
        _blob(b"x", None, "file:///"),
        "[resource omitted]",
        "[resource sent to the thread as resource]",
        FileOutput(name="resource", data=b"x"),
    ),
    (
        EmbeddedResource(
            type="resource",
            resource=BlobResourceContents(
                uri="file:///r", mime_type="text/plain", blob="not base64!"
            ),
        ),
        "[resource omitted]",
        "[resource omitted]",
        None,
    ),
    # Nor is content outside ASCII, which no base64 is.
    (
        EmbeddedResource(
            type="resource",
            resource=BlobResourceContents(
                uri="file:///r", mime_type="text/plain", blob="日本"
            ),
        ),
        "[resource omitted]",
        "[resource omitted]",
        None,
    ),
    (
        ImageContent(type="image", data="日本", mime_type="image/png"),
        "[image omitted]",
        "[image omitted]",
        None,
    ),
    # Base64 with anything else in it is not read, even where the rest is.
    (
        EmbeddedResource(
            type="resource",
            resource=BlobResourceContents(
                uri="file:///r", mime_type="text/plain", blob="aGk=!"
            ),
        ),
        "[resource omitted]",
        "[resource omitted]",
        None,
    ),
    (
        ResourceLink(type="resource_link", name="doc", uri="https://x"),
        "[resource_link] doc <https://x>",
        "[resource_link] doc <https://x>",
        None,
    ),
]


def test_a_result_renders_as_its_blocks_one_per_line_and_their_files():
    for size in range(4):
        for picked, is_error, upload_files in itertools.product(
            itertools.product(BLOCKS, repeat=size), [False, True], [False, True]
        ):
            result = CallToolResult(
                content=[block for block, *_ in picked], is_error=is_error
            )
            given = result.model_dump()
            body = "\n".join(
                uploaded if upload_files else kept for _, kept, uploaded, _ in picked
            )
            if is_error:
                # The tool message has no error flag, so the text says so.
                body = f"Tool error: {body}" if body else "Tool error"
            # A failed call's files still go to the thread.
            files = [file for *_, file in picked if upload_files and file is not None]
            assert render_tool_result(result, upload_files=upload_files) == (
                body,
                files,
            ), (picked, is_error, upload_files)
            assert result.model_dump() == given


def test_a_call_gives_its_result_rendered_or_the_request_for_input_as_it_is():
    for size, is_error, upload_files in itertools.product(
        range(3), [False, True], [False, True]
    ):
        for picked in itertools.product(BLOCKS, repeat=size):
            result = CallToolResult(
                content=[block for block, *_ in picked], is_error=is_error
            )
            assert render_call_result(
                result, upload_files=upload_files
            ) == render_tool_result(result, upload_files=upload_files)
    # A server may ask with questions, with its state alone, or with both.
    asked = {"q": {"method": "roots/list"}}
    for requests, state, upload_files in itertools.product(
        [None, asked], [None, "", "opaque"], [False, True]
    ):
        if requests is None and state is None:
            continue
        request = InputRequiredResult.model_validate(
            {"inputRequests": requests, "requestState": state}
        )
        given = request.model_dump()
        assert render_call_result(request, upload_files=upload_files) is request
        assert request.model_dump() == given


# Any JSON value may be structured content on protocol 2026-07-28, and an
# object on the ones before.
STRUCTURED = [
    {"city": "奈良", "n": 1.5, "a": [None, True, '"\n']},
    {},
    [],
    [{"a": 1}],
    "日本",
    "",
    0,
    False,
    None,
]
BLANK_TEXTS = [_text(""), _text(" \n"), _resource(""), _blob(b"", "text/plain")]


# The blocks that give the model text to read, and the ones that do not.
TELLING = [block for block, kept, *_ in BLOCKS if kept and not kept.startswith("[")]
SILENT = [block for block, *_ in BLOCKS if block not in TELLING] + BLANK_TEXTS


def test_structured_content_is_told_once_whether_or_not_the_server_repeats_it():
    contents = [
        picked
        for n in range(3)
        for picked in itertools.product([*TELLING, *SILENT], repeat=n)
    ]
    for value, content in itertools.product(STRUCTURED, contents):
        result = CallToolResult(content=list(content), structured_content=value)
        told = _structured_text(result)
        if any(block in TELLING for block in content):
            assert told is None, content
        else:
            assert told is not None, content
            assert json.dumps(json.loads(told)) == json.dumps(value)
        assert _structured_text(CallToolResult(content=list(content))) is None


def test_a_result_with_no_text_ends_with_its_structured_content():
    image, link = _png(), ResourceLink(name="doc", uri="https://x")
    for value, is_error in itertools.product(STRUCTURED, [False, True]):
        written = json.dumps(value, ensure_ascii=False)
        opening = "Tool error: " if is_error else ""
        for content, before in (
            ([], ""),
            (BLANK_TEXTS, ""),
            ([image], "[image omitted]\n"),
            ([link, *BLANK_TEXTS], "[resource_link] doc <https://x>\n"),
        ):
            result = CallToolResult(
                content=[*content], structured_content=value, is_error=is_error
            )
            given = result.model_dump()
            assert render_tool_result(result, upload_files=False) == (
                f"{opening}{before}{written}",
                [],
            )
            assert result.model_dump() == given
        # The server repeated it, in its own spelling.
        repeated = json.dumps(value, indent=1)
        result = CallToolResult(
            content=[_text(repeated)], structured_content=value, is_error=is_error
        )
        assert render_tool_result(result, upload_files=True) == (
            f"{opening}{repeated}",
            [],
        )


# --- reading one block --------------------------------------------------------------

CONTENTS = (b"", b"a", b"ab", b"abc", "日本".encode(), b"\xff\xfe", bytes(range(256)))
NOT_BASE64 = ("not base64!", "aGk=!", "aGk", "a", "aGk=\n")


def _blob_resource(blob: str, mime_type: str | None) -> BlobResourceContents:
    return BlobResourceContents(uri="file:///r", mime_type=mime_type, blob=blob)


def test_a_blob_reads_as_text_only_when_its_media_type_is_text():
    texts = (
        *TEXT_BLOB_MIME_TYPES,
        "text/plain",
        "text/csv",
        "image/svg+xml",
        "a/b+json",
    )
    binaries = (None, "", "image/png", "application/pdf", "context/plain", "json")
    for content in CONTENTS:
        blob = base64.b64encode(content).decode()
        for mime_type in texts:
            text = _blob_text(_blob_resource(blob, mime_type))
            assert text is not None
            # What is no UTF-8 is marked, and everything else comes through.
            assert "�" in text or text.encode() == content
        for mime_type in binaries:
            assert _blob_text(_blob_resource(blob, mime_type)) is None
    for blob, mime_type in itertools.product(NOT_BASE64, texts):
        assert _blob_text(_blob_resource(blob, mime_type)) is None


def test_content_decodes_to_the_bytes_it_was_unless_there_are_none():
    for content in CONTENTS:
        assert _decode(base64.b64encode(content).decode()) == (content or None)
    for data in NOT_BASE64:
        assert _decode(data) is None


def test_a_file_is_named_by_its_uri_or_else_by_its_kind():
    names = {
        "a.txt": "a.txt",
        "report%20v1.pdf": "report v1.pdf",
        "%E6%97%A5.md": "日.md",
        "noext": "noext",
    }
    folders = ("file:///", "file:///dir/", "https://host/a/b/")
    for (written, name), folder, mime_type, after in itertools.product(
        names.items(), folders, (None, "image/png"), ("", "?v=1", "#top")
    ):
        assert _file_name(f"{folder}{written}{after}", mime_type, "resource") == name
    extensions = {"image/png": ".png", "audio/mpeg": ".mp3", "x/unknown": "", None: ""}
    for (mime_type, extension), uri, fallback in itertools.product(
        extensions.items(), (None, *folders, "https://host"), ("image", "resource")
    ):
        assert _file_name(uri, mime_type, fallback) == f"{fallback}{extension}"


def test_the_last_segment_is_what_follows_the_last_slash_of_the_path():
    for before, name, after in itertools.product(
        ("https://a.example/", "file:///x/y/", ""),
        ("a.png", "", "日本"),
        ("", "?q=/z", "#/z"),
    ):
        assert _last_segment(f"{before}{name}{after}") == name
    for uri in ("https://[", "https://[x]/a.png", "https://a.example"):
        assert _last_segment(uri) == ""


def test_a_block_holds_the_text_it_carries_and_no_note():
    for block, kept, *_ in BLOCKS:
        noted = kept.startswith("[")
        assert _own_text(block) == (None if noted else kept)


def test_a_link_says_its_name_its_uri_and_its_description():
    for name, title, description, uri in itertools.product(
        ["main.rs", "日本"],
        [None, "", "The entry point"],
        [None, "", "Primary application entry point"],
        ["file:///project/src/main.rs", "https://x/a?b=1#(c)", "urn:x:y"],
    ):
        link = ResourceLink(name=name, title=title, description=description, uri=uri)
        said = _link_text(link)
        # The title is the one to display, where there is one.
        assert (title or name) in said
        assert f"<{uri}>" in said
        assert said.endswith(f": {description}" if description else f"<{uri}>")


def test_a_block_is_the_file_it_carries_if_any():
    for block, _, _, file in BLOCKS:
        given = block.model_dump()
        assert _block_file(block) == file
        assert block.model_dump() == given
    # A text is a file of the same bytes as the blob that holds it.
    for text in ("a", "日本", "a\nb"):
        blob = base64.b64encode(text.encode()).decode()
        as_blob = EmbeddedResource(
            type="resource", resource=_blob_resource(blob, "text/plain")
        )
        assert _block_file(_resource(text, "file:///r")) == _block_file(as_blob)


def test_a_block_says_its_text_or_that_it_was_there():
    sent = FileOutput(name="報告.pdf", data=b"x")
    for block, kept, uploaded, file in BLOCKS:
        assert _block_text(block, None) == kept
        assert _block_text(block, file) == uploaded
        # A text says itself wherever the file went, and a note says where.
        said = _block_text(block, sent)
        if kept == f"[{block.type} omitted]":
            assert said == f"[{block.type} sent to the thread as 報告.pdf]"
        else:
            assert said == kept
