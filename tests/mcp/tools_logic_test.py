"""
Tests for MCP tools logic module.
"""

import re

import pytest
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

# --- the name the model calls a tool by ---------------------------------------


@pytest.mark.parametrize(
    ("spec_name", "auth_type", "server_index", "expected"),
    [
        ("get_weather", "none", 0, "n_0_get_weather"),
        ("get_weather", "user_federation", 0, "u_0_get_weather"),
        ("get_weather", "bearer", 0, "b_0_get_weather"),
        ("get_weather", "none", 12, "n_12_get_weather"),
        ("tool-with-hyphens", "bearer", 3, "b_3_tool-with-hyphens"),
        ("日本", "none", 1, "n_1_日本"),
        ("", "none", 0, "n_0_"),
        ("_", "none", 0, "n_0__"),
        # One that looks like a name with an index of its own.
        ("0_x", "none", 1, "n_1_0_x"),
        ("n_0_x", "user_federation", 10, "u_10_n_0_x"),
    ],
)
def test_build_mcp_tool_name(
    spec_name: str, auth_type: str, server_index: int, expected: str
):
    assert build_mcp_tool_name(spec_name, auth_type, server_index) == expected


NOT_BUILT = ("", "", -1)


@pytest.mark.parametrize(
    ("tool_name", "expected"),
    [
        ("n_0_get_weather", ("get_weather", "none", 0)),
        ("u_1_get_weather", ("get_weather", "user_federation", 1)),
        ("b_12_tool-with-hyphens", ("tool-with-hyphens", "bearer", 12)),
        ("n_3_日本", ("日本", "none", 3)),
        ("n_0_", ("", "none", 0)),
        ("n_0__", ("_", "none", 0)),
        ("n_1_0_x", ("0_x", "none", 1)),
        ("u_10_n_0_x", ("n_0_x", "user_federation", 10)),
        ("n_999999999_x", ("x", "none", 999_999_999)),
        ("n_1000000000_x", NOT_BUILT),
        ("n_" + "9" * 5000 + "_x", NOT_BUILT),
        # An index written otherwise, which int() or isdigit() would take.
        ("n_01_x", NOT_BUILT),
        ("n_00_x", NOT_BUILT),
        ("n_-1_x", NOT_BUILT),
        ("n_+1_x", NOT_BUILT),
        ("n_ 1_x", NOT_BUILT),
        ("n_1 _x", NOT_BUILT),
        ("n_²_x", NOT_BUILT),
        ("n_١_x", NOT_BUILT),
        ("n_a_x", NOT_BUILT),
        ("n__x", NOT_BUILT),
        # The first underscore ends the index.
        ("n_1_0_", ("0_", "none", 1)),
        # A kind of server that is not known.
        ("x_0_y", NOT_BUILT),
        ("N_0_x", NOT_BUILT),
        ("_0_x", NOT_BUILT),
        ("none_0_x", NOT_BUILT),
        # Too few parts.
        ("n_0", NOT_BUILT),
        ("tool1_n", NOT_BUILT),
        ("search", NOT_BUILT),
        ("", NOT_BUILT),
    ],
)
def test_parse_mcp_tool_name(tool_name: str, expected: tuple[str, str, int]):
    assert parse_mcp_tool_name(tool_name) == expected


# The names every provider takes: OpenAI's function names and Amazon Bedrock's
# tool names are up to 64 letters, digits, `_`, and `-`. The MCP specification
# allows up to 128 of them, and dots.
EVERY_PROVIDER = re.compile(r"[a-zA-Z0-9_-]{1,64}")


@pytest.mark.parametrize(
    ("name", "attempt", "expected"),
    [
        # The digits are the start of the SHA-256 of the name, which tells
        # apart names that are otherwise written alike.
        ("n_0_admin.tools.list", 0, "n_0_admin_tools_list_95fae610"),
        ("n_0_admin.tools_list", 0, "n_0_admin_tools_list_34cab2f8"),
        ("n_0_admin_tools.list", 0, "n_0_admin_tools_list_0f0bd027"),
        ("n_0_Admin.tools.list", 0, "n_0_Admin_tools_list_8d3de7b8"),
        # And of the attempt, from the second.
        ("n_0_admin.tools.list", 1, "n_0_admin_tools_list_75ea931f"),
        ("n_0_admin.tools.list", 2, "n_0_admin_tools_list_6274ada5"),
        ("n_0_.", 0, "n_0___498cc6c4"),
        ("n_0_..", 0, "n_0____9b9fc595"),
        ("n_0_a b", 0, "n_0_a_b_8465ff0b"),
        ("n_0_a/b", 0, "n_0_a_b_41e148d5"),
        ("n_0_日本", 0, "n_0____90a7c618"),
        ("n_0_日木", 0, "n_0____e32d4207"),
        ("n_0_²", 0, "n_0___f135b96d"),
        ("n_0_line\n", 0, "n_0_line__df34d0b7"),
        # Half of a surrogate pair, which UTF-8 does not write.
        ("n_0_\ud800", 0, "n_0___b06e3e73"),
        # A long one is cut.
        ("n_0_" + "x" * 61, 0, "n_0_" + "x" * 51 + "_c49899c5"),
        ("n_0_" + "x" * 127 + "a", 0, "n_0_" + "x" * 51 + "_7d88c44c"),
        ("n_0_" + "x" * 127 + "b", 0, "n_0_" + "x" * 51 + "_a71deda3"),
        ("n_0_" + "a." * 64, 0, "n_0_" + "a_" * 25 + "a_5b74e0cc"),
    ],
)
def test_rename_for_model(name: str, attempt: int, expected: str):
    renamed = _rename_for_model(name, attempt)

    assert renamed == expected
    assert EVERY_PROVIDER.fullmatch(renamed)


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        # A name every provider takes is kept.
        (
            ["n_0_getUser", "u_1_DATA_EXPORT_v2", "b_12_a-b", "n_0_9"],
            {
                "n_0_getUser": "n_0_getUser",
                "u_1_DATA_EXPORT_v2": "u_1_DATA_EXPORT_v2",
                "b_12_a-b": "b_12_a-b",
                "n_0_9": "n_0_9",
            },
        ),
        (
            ["n_0_" + "x" * 60, "n_0_" + "x" * 61],
            {
                "n_0_" + "x" * 60: "n_0_" + "x" * 60,
                "n_0_" + "x" * 61: "n_0_" + "x" * 51 + "_c49899c5",
            },
        ),
        # Names written alike once renamed stay apart, whatever their order.
        (
            ["n_0_admin.tools.list", "n_0_admin_tools_list", "n_0_admin.tools_list"],
            {
                "n_0_admin.tools.list": "n_0_admin_tools_list_95fae610",
                "n_0_admin_tools_list": "n_0_admin_tools_list",
                "n_0_admin.tools_list": "n_0_admin_tools_list_34cab2f8",
            },
        ),
        (
            ["n_0_admin.tools_list", "n_0_admin_tools_list", "n_0_admin.tools.list"],
            {
                "n_0_admin.tools.list": "n_0_admin_tools_list_95fae610",
                "n_0_admin_tools_list": "n_0_admin_tools_list",
                "n_0_admin.tools_list": "n_0_admin_tools_list_34cab2f8",
            },
        ),
        # A tool that has the name made for another keeps it.
        (
            ["n_0_admin.tools.list", "n_0_admin_tools_list_95fae610"],
            {
                "n_0_admin.tools.list": "n_0_admin_tools_list_75ea931f",
                "n_0_admin_tools_list_95fae610": "n_0_admin_tools_list_95fae610",
            },
        ),
        (
            [
                "n_0_admin_tools_list_75ea931f",
                "n_0_admin_tools_list_95fae610",
                "n_0_admin.tools.list",
            ],
            {
                "n_0_admin.tools.list": "n_0_admin_tools_list_6274ada5",
                "n_0_admin_tools_list_95fae610": "n_0_admin_tools_list_95fae610",
                "n_0_admin_tools_list_75ea931f": "n_0_admin_tools_list_75ea931f",
            },
        ),
        ([], {}),
    ],
)
def test_assign_model_tool_names(names: list[str], expected: dict[str, str]):
    assert assign_model_tool_names(names) == expected


# --- a tool as the model is given it ------------------------------------------


@pytest.mark.parametrize(
    ("mcp_spec", "name", "expected"),
    [
        (
            Tool(
                name="search",
                description="Find it",
                input_schema={
                    "type": "object",
                    "properties": {
                        "at": {"type": "string", "format": "date-time"},
                        # A format JSON Schema does not know.
                        "q": {"type": "string", "format": "invalid"},
                        # A property may have any name.
                        "type": {"type": "object", "properties": {"b": {}}},
                    },
                    "required": ["q"],
                    "additionalProperties": False,
                    "$defs": {"日": {}},
                },
            ),
            "n_0_search",
            {
                "type": "function",
                "function": {
                    "name": "n_0_search",
                    "description": "Find it",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "at": {"type": "string", "format": "date-time"},
                            "q": {"type": "string", "format": "invalid"},
                            "type": {"type": "object", "properties": {"b": {}}},
                        },
                        "required": ["q"],
                        "additionalProperties": False,
                        "$defs": {"日": {}},
                    },
                },
            },
        ),
        # What the schema leaves out is filled in, and so is a description,
        # which names the tool as its server does.
        (
            Tool(name="admin.tools.list", input_schema={}),
            "u_2_renamed",
            {
                "type": "function",
                "function": {
                    "name": "u_2_renamed",
                    "description": "Tool which performs admin.tools.list",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        ),
        (
            Tool(name="run", description="", input_schema={"type": "object"}),
            "n_0_run",
            {
                "type": "function",
                "function": {
                    "name": "n_0_run",
                    "description": "Tool which performs run",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        ),
        (
            Tool(name="run", input_schema={"properties": {"a": {}}, "required": ["a"]}),
            "n_0_run",
            {
                "type": "function",
                "function": {
                    "name": "n_0_run",
                    "description": "Tool which performs run",
                    "parameters": {
                        "type": "object",
                        "properties": {"a": {}},
                        "required": ["a"],
                    },
                },
            },
        ),
    ],
)
def test_transform_mcp_spec_to_classic_tool(mcp_spec: Tool, name: str, expected: dict):
    assert transform_mcp_spec_to_classic_tool(mcp_spec=mcp_spec, name=name) == expected


def _classic(name: str, description: str) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": {}},
        },
    }


SEARCH = Tool(name="search", description="Find", input_schema={})
DOTTED = Tool(name="a.b", description="Go", input_schema={})


@pytest.mark.parametrize(
    ("mcp_specs", "auth_type", "server_index", "expected"),
    [
        # In the server's order. A renamed tool keeps its own name beside it.
        (
            [SEARCH, DOTTED],
            "none",
            0,
            [
                _classic("n_0_search", "Find"),
                {**_classic("n_0_a_b_70192279", "Go"), "mcp_name": "a.b"},
            ],
        ),
        (
            [DOTTED, SEARCH],
            "user_federation",
            12,
            [
                {**_classic("u_12_a_b_fde3bcad", "Go"), "mcp_name": "a.b"},
                _classic("u_12_search", "Find"),
            ],
        ),
        ([SEARCH], "bearer", 1, [_classic("b_1_search", "Find")]),
        ([], "none", 0, []),
    ],
)
def test_transform_mcp_listing_to_classic_tools(
    mcp_specs: list[Tool], auth_type: str, server_index: int, expected: list[dict]
):
    tools = transform_mcp_listing_to_classic_tools(
        mcp_specs=mcp_specs, auth_type=auth_type, server_index=server_index
    )

    assert tools == expected


# --- one block of a result ----------------------------------------------------


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ("YQ==", b"a"),
        ("YWI=", b"ab"),
        ("YWJj", b"abc"),
        ("5pel5pys", "日本".encode()),
        ("//4=", b"\xff\xfe"),
        # Slack refuses an empty file.
        ("", None),
        # No base64, though the rest of it may be.
        ("not base64!", None),
        ("aGk=!", None),
        ("aGk=\n", None),
        ("aGk", None),
        ("a", None),
        ("日本", None),
    ],
)
def test_decode(data: str, expected: bytes | None):
    assert _decode(data) == expected


def _contents(blob: str, mime_type: str | None) -> BlobResourceContents:
    return BlobResourceContents(uri="file:///r", mime_type=mime_type, blob=blob)


@pytest.mark.parametrize(
    ("resource", "expected"),
    [
        (_contents("aGk=", "text/plain"), "hi"),
        (_contents("aGk=", "text/csv"), "hi"),
        (_contents("aGk=", "application/json"), "hi"),
        (_contents("aGk=", "application/xml"), "hi"),
        (_contents("aGk=", "application/javascript"), "hi"),
        (_contents("aGk=", "application/yaml"), "hi"),
        (_contents("aGk=", "application/x-yaml"), "hi"),
        (_contents("aGk=", "image/svg+xml"), "hi"),
        (_contents("aGk=", "a/b+json"), "hi"),
        (_contents("5pel5pys", "text/plain"), "日本"),
        (_contents("", "text/plain"), ""),
        # What is no UTF-8 is marked.
        (_contents("Yf/+", "text/plain"), "a��"),
        (_contents("aGk=", None), None),
        (_contents("aGk=", ""), None),
        (_contents("aGk=", "image/png"), None),
        (_contents("aGk=", "application/pdf"), None),
        (_contents("aGk=", "context/plain"), None),
        (_contents("aGk=", "json"), None),
        # No base64.
        (_contents("not base64!", "text/plain"), None),
        (_contents("aGk=!", "text/plain"), None),
        (_contents("aGk=\n", "application/json"), None),
        (_contents("aGk", "text/plain"), None),
        (_contents("日本", "text/plain"), None),
    ],
)
def test_blob_text(resource: BlobResourceContents, expected: str | None):
    assert _blob_text(resource) == expected


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("https://a.example/a.png", "a.png"),
        ("file:///x/y/日本", "日本"),
        ("file:///x/report%20v1.pdf", "report v1.pdf"),
        ("a.png", "a.png"),
        # Slashes of the query and the fragment are not the path's.
        ("https://a.example/a.png?q=/z", "a.png"),
        ("https://a.example/a.png#/z", "a.png"),
        ("file:///x/y/", ""),
        ("https://a.example", ""),
        ("", ""),
        # What is no URI.
        ("https://[", ""),
        ("https://[x]/a.png", ""),
    ],
)
def test_last_segment(uri: str, expected: str):
    assert _last_segment(uri) == expected


@pytest.mark.parametrize(
    ("uri", "mime_type", "fallback", "expected"),
    [
        # The URI's name stands, whatever the media type.
        ("file:///dir/a.txt", "image/png", "resource", "a.txt"),
        ("https://host/a/b/%E6%97%A5.md?v=1", None, "resource", "日.md"),
        ("file:///noext", "image/png", "resource", "noext"),
        # One that names none.
        ("file:///dir/", "image/png", "resource", "resource.png"),
        ("https://host", "application/json", "resource", "resource.json"),
        (None, "audio/mpeg", "audio", "audio.mp3"),
        (None, "x/unknown", "image", "image"),
        (None, "", "image", "image"),
        (None, None, "image", "image"),
    ],
)
def test_file_name(
    uri: str | None, mime_type: str | None, fallback: str, expected: str
):
    assert _file_name(uri, mime_type, fallback) == expected


def _link(**said: str) -> ResourceLink:
    return ResourceLink.model_validate({"type": "resource_link", **said})


@pytest.mark.parametrize(
    ("link", "expected"),
    [
        (
            _link(name="main.rs", uri="file:///src/main.rs"),
            "[resource_link] main.rs <file:///src/main.rs>",
        ),
        # The title is the one to display, where there is one.
        (
            _link(
                name="main.rs",
                title="The entry point",
                description="Where it starts",
                uri="https://x/a?b=1#(c)",
            ),
            "[resource_link] The entry point <https://x/a?b=1#(c)>: Where it starts",
        ),
        (
            _link(name="日本", title="", description="", uri="urn:x:y"),
            "[resource_link] 日本 <urn:x:y>",
        ),
    ],
)
def test_link_text(link: ResourceLink, expected: str):
    assert _link_text(link) == expected


def _text(text: str) -> TextContent:
    return TextContent(type="text", text=text)


def _image(data: str) -> ImageContent:
    return ImageContent(type="image", data=data, mime_type="image/png")


def _audio(data: str) -> AudioContent:
    return AudioContent(type="audio", data=data, mime_type="audio/mpeg")


def _resource(text: str, uri: str = "file:///dir/notes.md") -> EmbeddedResource:
    return EmbeddedResource(
        type="resource", resource=TextResourceContents(uri=uri, text=text)
    )


def _blob(blob: str, mime_type: str | None, uri: str = "file:///r") -> EmbeddedResource:
    return EmbeddedResource(
        type="resource",
        resource=BlobResourceContents(uri=uri, mime_type=mime_type, blob=blob),
    )


IMAGE = _image("cG5n")
AUDIO = _audio("bXAz")
NOTES = _resource("body")
JSON = _blob("eyJhIjogMX0=", "application/json")
PDF = _blob("JVBERg==", "application/pdf", "file:///r/report%20v1.pdf")
LINK = ResourceLink(type="resource_link", name="doc", uri="https://x")
IMAGE_FILE = FileOutput(name="image.png", data=b"png")
NOTES_FILE = FileOutput(name="notes.md", data=b"body")
PDF_FILE = FileOutput(name="report v1.pdf", data=b"%PDF")


@pytest.mark.parametrize(
    ("block", "expected"),
    [
        (IMAGE, IMAGE_FILE),
        (AUDIO, FileOutput(name="audio.mp3", data=b"mp3")),
        # A resource is a file whether it is text or not.
        (NOTES, NOTES_FILE),
        (_resource("日本"), FileOutput(name="notes.md", data="日本".encode())),
        (
            _resource("a", "file:///"),
            FileOutput(name="resource", data=b"a"),
        ),
        # Half of a surrogate pair, which UTF-8 cannot hold.
        (_resource("a\ud800b"), FileOutput(name="notes.md", data=b"a?b")),
        (JSON, FileOutput(name="r", data=b'{"a": 1}')),
        (
            _blob("eyJhIjogMX0=", "application/json", "file:///"),
            FileOutput(name="resource.json", data=b'{"a": 1}'),
        ),
        (_blob("//4=", "text/plain"), FileOutput(name="r", data=b"\xff\xfe")),
        (PDF, PDF_FILE),
        (_blob("eA==", None, "file:///"), FileOutput(name="resource", data=b"x")),
        # Slack refuses an empty file.
        (_image(""), None),
        (_audio(""), None),
        (_resource(""), None),
        (_blob("", "text/plain"), None),
        # No base64.
        (_image("日本"), None),
        (_blob("not base64!", "text/plain"), None),
        (_blob("aGk=!", "text/plain"), None),
        # A text and a link carry no file.
        (_text("hello"), None),
        (LINK, None),
    ],
)
def test_block_file(block: ContentBlock, expected: FileOutput | None):
    assert _block_file(block) == expected


@pytest.mark.parametrize(
    ("block", "expected"),
    [
        (_text("a\nb"), "a\nb"),
        (_text(""), ""),
        (NOTES, "body"),
        (_resource(""), ""),
        (JSON, '{"a": 1}'),
        (_blob("", "text/plain"), ""),
        (PDF, None),
        (_blob("aGk=!", "text/plain"), None),
        (IMAGE, None),
        (AUDIO, None),
        (LINK, None),
    ],
)
def test_own_text(block: ContentBlock, expected: str | None):
    assert _own_text(block) == expected


REPORT = FileOutput(name="報告.pdf", data=b"x")


@pytest.mark.parametrize(
    ("block", "file", "expected"),
    [
        # A text says itself wherever the file went, and so does a link.
        (_text("hello"), None, "hello"),
        (_text(""), None, ""),
        (NOTES, None, "body"),
        (NOTES, REPORT, "body"),
        (_resource(""), REPORT, ""),
        (JSON, REPORT, '{"a": 1}'),
        (LINK, None, "[resource_link] doc <https://x>"),
        (LINK, REPORT, "[resource_link] doc <https://x>"),
        # Of any other the model is told that it was there, and where it went.
        (IMAGE, None, "[image omitted]"),
        (IMAGE, REPORT, "[image sent to the thread as 報告.pdf]"),
        (AUDIO, None, "[audio omitted]"),
        (AUDIO, REPORT, "[audio sent to the thread as 報告.pdf]"),
        (PDF, None, "[resource omitted]"),
        (PDF, REPORT, "[resource sent to the thread as 報告.pdf]"),
        (_blob("aGk=!", "text/plain"), None, "[resource omitted]"),
    ],
)
def test_block_text(block: ContentBlock, file: FileOutput | None, expected: str):
    assert _block_text(block, file) == expected


# --- a whole result -----------------------------------------------------------


def _structured(value: object, *content: ContentBlock) -> CallToolResult:
    return CallToolResult(content=[*content], structured_content=value)


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        # Any JSON value may be structured content on protocol 2026-07-28.
        (
            _structured({"city": "奈良", "n": 1.5, "a": [None, True, '"\n']}),
            '{"city": "奈良", "n": 1.5, "a": [null, true, "\\"\\n"]}',
        ),
        (_structured([{"a": 1}]), '[{"a": 1}]'),
        (_structured("日本"), '"日本"'),
        # The ones Python counts as nothing are values too.
        (_structured({}), "{}"),
        (_structured([]), "[]"),
        (_structured(""), '""'),
        (_structured(0), "0"),
        (_structured(False), "false"),
        (_structured(None), "null"),
        # Blocks that hold no text to read do not tell it.
        (_structured(1, IMAGE, LINK, PDF), "1"),
        (_structured(1, _text(""), _text(" \n"), _resource("")), "1"),
        (_structured(1, _blob("", "text/plain")), "1"),
        # What JSON cannot hold, or Python cannot write as it.
        (_structured({"a": {1}}), "[structured content omitted]"),
        (_structured({"a": 10**5000}), "[structured content omitted]"),
        # A result with text has told it already.
        (_structured(1, _text("1")), None),
        (_structured(1, IMAGE, _text("One.")), None),
        (_structured(1, NOTES), None),
        (_structured(1, JSON), None),
        # The server gave none.
        (CallToolResult(content=[]), None),
        (CallToolResult(content=[IMAGE]), None),
    ],
)
def test_structured_text(result: CallToolResult, expected: str | None):
    assert _structured_text(result) == expected


@pytest.mark.parametrize(
    ("result", "upload_files", "expected"),
    [
        # A line for each block, in order, whether or not the files go up.
        (
            CallToolResult(content=[_text("hello"), IMAGE, NOTES, PDF, LINK]),
            False,
            (
                (
                    "hello\n[image omitted]\nbody\n[resource omitted]\n"
                    "[resource_link] doc <https://x>"
                ),
                [],
            ),
        ),
        (
            CallToolResult(content=[_text("hello"), IMAGE, NOTES, PDF, LINK]),
            True,
            (
                (
                    "hello\n[image sent to the thread as image.png]\nbody\n"
                    "[resource sent to the thread as report v1.pdf]\n"
                    "[resource_link] doc <https://x>"
                ),
                [IMAGE_FILE, NOTES_FILE, PDF_FILE],
            ),
        ),
        # A block given twice is there twice.
        (
            CallToolResult(content=[NOTES, NOTES]),
            True,
            ("body\nbody", [NOTES_FILE, NOTES_FILE]),
        ),
        (
            CallToolResult(content=[_text("a"), _text(""), _text("b")]),
            False,
            ("a\n\nb", []),
        ),
        # An image with nothing in it did not go up.
        (CallToolResult(content=[_image("")]), True, ("[image omitted]", [])),
        (CallToolResult(content=[]), True, ("", [])),
        # The tool message has no error flag, so the text says so. The files
        # of a call that failed still go to the thread.
        (
            CallToolResult(content=[_text("no"), IMAGE], is_error=True),
            True,
            (
                "Tool error: no\n[image sent to the thread as image.png]",
                [IMAGE_FILE],
            ),
        ),
        (CallToolResult(content=[], is_error=True), False, ("Tool error", [])),
        (
            CallToolResult(content=[_text("")], is_error=True),
            False,
            ("Tool error", []),
        ),
        # Structured content ends a result that has no text, without the blank
        # lines.
        (_structured({"n": "日"}), False, ('{"n": "日"}', [])),
        (
            _structured({"n": 1}, _text(""), IMAGE, _text(" \n"), LINK),
            False,
            ('[image omitted]\n[resource_link] doc <https://x>\n{"n": 1}', []),
        ),
        (
            _structured({"n": 1}, IMAGE),
            True,
            ('[image sent to the thread as image.png]\n{"n": 1}', [IMAGE_FILE]),
        ),
        # The server repeated it, in its own spelling.
        (_structured({"n": 1}, _text('{\n "n": 1\n}')), True, ('{\n "n": 1\n}', [])),
        (
            CallToolResult(content=[], structured_content=None, is_error=True),
            False,
            ("Tool error: null", []),
        ),
    ],
)
def test_render_tool_result(
    result: CallToolResult, upload_files: bool, expected: tuple[str, list[FileOutput]]
):
    assert render_tool_result(result, upload_files=upload_files) == expected


# A server may ask with questions, with its state alone, or with both.
QUESTIONS = InputRequiredResult.model_validate(
    {"inputRequests": {"q": {"method": "roots/list"}}}
)
STATE = InputRequiredResult(request_state="opaque")
BOTH = InputRequiredResult.model_validate(
    {"inputRequests": {"q": {"method": "roots/list"}}, "requestState": ""}
)


@pytest.mark.parametrize(
    ("result", "upload_files", "expected"),
    [
        (CallToolResult(content=[IMAGE]), False, ("[image omitted]", [])),
        (
            CallToolResult(content=[IMAGE], is_error=True),
            True,
            (
                "Tool error: [image sent to the thread as image.png]",
                [IMAGE_FILE],
            ),
        ),
        # A request for input is given as it is.
        (QUESTIONS, False, QUESTIONS),
        (STATE, True, STATE),
        (BOTH, True, BOTH),
    ],
)
def test_render_call_result(
    result: CallToolResult | InputRequiredResult,
    upload_files: bool,
    expected: tuple[str, list[FileOutput]] | InputRequiredResult,
):
    assert render_call_result(result, upload_files=upload_files) == expected
