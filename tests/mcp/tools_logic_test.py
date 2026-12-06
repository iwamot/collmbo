"""
Tests for MCP tools logic module.
"""

import base64
import itertools

import pytest
from cobito import FileOutput
from mcp.types import (
    AudioContent,
    BlobResourceContents,
    CallToolResult,
    EmbeddedResource,
    ImageContent,
    ResourceLink,
    TextContent,
    TextResourceContents,
    Tool,
)

from app.mcp.oauth_tools_logic import parse_mcp_tool_name
from app.mcp.tools_logic import (
    build_mcp_tool_name,
    render_tool_result,
    transform_mcp_spec_to_classic_tool,
)
from app.tools_logic import is_mcp_tool_name, tool_display_name

SPEC_NAMES = [
    "",
    "tool1",
    "get_weather",
    "get_user_info",
    "my-complex-tool",
    "tool-with-multiple-hyphens-in-name",
    "_",
    "__",
    "0",
    "0_x",
    "n_0_x",
    "日本",
    "search",
    "search_documentation",
    "a_b",
    "a_b_c",
]
AUTH_TYPES = ["none", "user_federation", "bearer"]
SERVER_INDEXES = [0, 1, 3, 10, 12]
# What a name may start with, and what may stand where the index goes: the
# indexes the builder writes, and what int() or str.isdigit() would also take.
PREFIXES = ["n", "u", "b", "x", "N", "", "unknown"]
INDEX_TEXTS = [
    "0",
    "1",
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
PLAIN_NAMES = [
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
]
SENTINEL = ("", "", -1)


def _built(name: str) -> tuple[str, str, int] | None:
    """What the builder would have to be given to make the name, if anything."""
    for auth_type in AUTH_TYPES:
        for index in range(1000):
            prefix = build_mcp_tool_name("", auth_type, index)
            if name.startswith(prefix):
                return name[len(prefix) :], auth_type, index
    return None


def test_a_built_name_reads_back_as_what_built_it():
    for spec, auth_type, index in itertools.product(
        SPEC_NAMES, AUTH_TYPES, SERVER_INDEXES
    ):
        name = build_mcp_tool_name(spec, auth_type, index)
        assert parse_mcp_tool_name(name) == (spec, auth_type, index), name
        assert is_mcp_tool_name(name), name
        assert tool_display_name(name) == spec, name


def test_only_a_name_the_builder_makes_reads_as_an_mcp_tool():
    names = PLAIN_NAMES + [
        f"{prefix}_{index}_{spec}"
        for prefix, index, spec in itertools.product(PREFIXES, INDEX_TEXTS, SPEC_NAMES)
    ]
    for name in names:
        built = _built(name)
        assert parse_mcp_tool_name(name) == (built or SENTINEL), name
        assert is_mcp_tool_name(name) is (built is not None), name
        assert tool_display_name(name) == (name if built is None else built[0]), name


@pytest.mark.parametrize(
    "mcp_spec, auth_type, server_index, expected",
    [
        (
            Tool(
                name="test_tool",
                description="Test tool",
                input_schema={
                    "type": "object",
                    "properties": {"param": {"type": "string"}},
                },
            ),
            "none",
            0,
            {
                "type": "function",
                "function": {
                    "name": "n_0_test_tool",
                    "description": "Test tool",
                    "parameters": {
                        "type": "object",
                        "properties": {"param": {"type": "string"}},
                    },
                },
            },
        ),
        (
            Tool(
                name="test_tool",
                description="Test tool",
                input_schema={
                    "type": "object",
                    "properties": {"param": {"type": "string", "format": "invalid"}},
                },
            ),
            "none",
            0,
            {
                "type": "function",
                "function": {
                    "name": "n_0_test_tool",
                    "description": "Test tool",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "param": {"type": "string", "format": "invalid"}
                        },
                    },
                },
            },
        ),
        (
            Tool(
                name="test_tool",
                description="Test tool",
                input_schema={
                    "type": "object",
                    "properties": {"param": {"type": "string", "format": "date-time"}},
                },
            ),
            "none",
            0,
            {
                "type": "function",
                "function": {
                    "name": "n_0_test_tool",
                    "description": "Test tool",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "param": {"type": "string", "format": "date-time"}
                        },
                    },
                },
            },
        ),
        (
            Tool(
                name="test_tool",
                description="Test tool without type",
                input_schema={"properties": {"param": {"type": "string"}}},
            ),
            "none",
            0,
            {
                "type": "function",
                "function": {
                    "name": "n_0_test_tool",
                    "description": "Test tool without type",
                    "parameters": {
                        "type": "object",
                        "properties": {"param": {"type": "string"}},
                    },
                },
            },
        ),
        (
            Tool(
                name="test_tool",
                description="Test tool without properties",
                input_schema={"type": "object"},
            ),
            "none",
            0,
            {
                "type": "function",
                "function": {
                    "name": "n_0_test_tool",
                    "description": "Test tool without properties",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        ),
        (
            Tool(name="bare_tool", input_schema={"type": "object"}),
            "bearer",
            2,
            {
                "type": "function",
                "function": {
                    "name": "b_2_bare_tool",
                    "description": "Tool which performs bare_tool",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        ),
    ],
)
def test_transform_mcp_spec_to_classic_tool(
    mcp_spec, auth_type, server_index, expected
):
    result = transform_mcp_spec_to_classic_tool(
        mcp_spec=mcp_spec,
        auth_type=auth_type,
        server_index=server_index,
    )

    assert result == expected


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


@pytest.mark.parametrize(
    "result, expected",
    [
        (CallToolResult(content=[_text("hello")]), "hello"),
        (CallToolResult(content=[_text("one"), _text("two")]), "one\ntwo"),
        (CallToolResult(content=[]), ""),
        (
            CallToolResult(
                content=[
                    ImageContent(type="image", data="", mime_type="image/png"),
                    _text("caption"),
                ]
            ),
            "[image omitted]\ncaption",
        ),
        (CallToolResult(content=[_text("boom")], is_error=True), "Tool error: boom"),
        (CallToolResult(content=[], is_error=True), "Tool error"),
        # Resources read as text where they are text, and are noted otherwise.
        (
            CallToolResult(
                content=[
                    EmbeddedResource(
                        type="resource",
                        resource=TextResourceContents(uri="file:///a", text="body"),
                    )
                ]
            ),
            "body",
        ),
        (CallToolResult(content=[_blob(b'{"a": 1}', "application/json")]), '{"a": 1}'),
        (CallToolResult(content=[_blob("日本".encode(), "text/plain")]), "日本"),
        (CallToolResult(content=[_blob(b"<x/>", "image/svg+xml")]), "<x/>"),
        (CallToolResult(content=[_blob(b"\xff\xfe", "text/plain")]), "\ufffd\ufffd"),
        (
            CallToolResult(content=[_blob(b"%PDF", "application/pdf")]),
            "[resource omitted]",
        ),
        (CallToolResult(content=[_blob(b"x", None)]), "[resource omitted]"),
        (
            CallToolResult(
                content=[
                    EmbeddedResource(
                        type="resource",
                        resource=BlobResourceContents(
                            uri="file:///r", mime_type="text/plain", blob="not base64!"
                        ),
                    )
                ]
            ),
            "[resource omitted]",
        ),
        (
            CallToolResult(
                content=[
                    AudioContent(type="audio", data="", mime_type="audio/wav"),
                    ResourceLink(type="resource_link", name="doc", uri="https://x"),
                ],
                is_error=True,
            ),
            "Tool error: [audio omitted]\n[resource_link omitted]",
        ),
    ],
)
def test_render_tool_result(result, expected):
    assert render_tool_result(result, upload_files=False) == (expected, [])


def _png() -> ImageContent:
    return ImageContent(
        type="image", data=base64.b64encode(b"png").decode(), mime_type="image/png"
    )


@pytest.mark.parametrize(
    "result, expected_text, expected_files",
    [
        (CallToolResult(content=[_text("hello")]), "hello", []),
        (
            CallToolResult(content=[_png(), _text("caption")]),
            "[image sent to the thread as image.png]\ncaption",
            [FileOutput(name="image.png", data=b"png")],
        ),
        (
            CallToolResult(
                content=[
                    AudioContent(
                        type="audio",
                        data=base64.b64encode(b"mp3").decode(),
                        mime_type="audio/mpeg",
                    )
                ]
            ),
            "[audio sent to the thread as audio.mp3]",
            [FileOutput(name="audio.mp3", data=b"mp3")],
        ),
        # An image with nothing in it is no file, since Slack refuses empty ones.
        (
            CallToolResult(
                content=[ImageContent(type="image", data="", mime_type="image/png")]
            ),
            "[image omitted]",
            [],
        ),
        # A text resource is still read as text, and is a file as well.
        (
            CallToolResult(
                content=[
                    EmbeddedResource(
                        type="resource",
                        resource=TextResourceContents(
                            uri="file:///dir/notes.md", text="body"
                        ),
                    )
                ]
            ),
            "body",
            [FileOutput(name="notes.md", data=b"body")],
        ),
        (
            CallToolResult(
                content=[
                    EmbeddedResource(
                        type="resource",
                        resource=TextResourceContents(uri="file:///a", text=""),
                    )
                ]
            ),
            "",
            [],
        ),
        (
            CallToolResult(
                content=[_blob(b"%PDF", "application/pdf", "file:///r/report%20v1.pdf")]
            ),
            "[resource sent to the thread as report v1.pdf]",
            [FileOutput(name="report v1.pdf", data=b"%PDF")],
        ),
        # A URI that names no file gets a name from the media type.
        (
            CallToolResult(
                content=[_blob(b'{"a": 1}', "application/json", "file:///")]
            ),
            '{"a": 1}',
            [FileOutput(name="resource.json", data=b'{"a": 1}')],
        ),
        (
            CallToolResult(content=[_blob(b"x", None, "file:///")]),
            "[resource sent to the thread as resource]",
            [FileOutput(name="resource", data=b"x")],
        ),
        (
            CallToolResult(
                content=[
                    EmbeddedResource(
                        type="resource",
                        resource=BlobResourceContents(
                            uri="file:///r", mime_type="text/plain", blob="not base64!"
                        ),
                    )
                ]
            ),
            "[resource omitted]",
            [],
        ),
        (
            CallToolResult(
                content=[
                    ResourceLink(type="resource_link", name="doc", uri="https://x")
                ]
            ),
            "[resource_link omitted]",
            [],
        ),
        # A failed call's files still go to the thread.
        (
            CallToolResult(content=[_png()], is_error=True),
            "Tool error: [image sent to the thread as image.png]",
            [FileOutput(name="image.png", data=b"png")],
        ),
    ],
)
def test_render_tool_result_with_files_for_the_thread(
    result, expected_text, expected_files
):
    assert render_tool_result(result, upload_files=True) == (
        expected_text,
        expected_files,
    )
