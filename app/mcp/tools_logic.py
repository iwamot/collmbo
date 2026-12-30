"""
This module provides logical functions for MCP tools.
"""

import base64
import hashlib
import json
import mimetypes
import re
from collections.abc import Iterable, Sequence
from copy import deepcopy
from itertools import count
from urllib.parse import unquote, urlparse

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

MCP_TOOL_NAME_SEPARATOR = "_"

AUTH_TYPE_ABBREVIATIONS = {"none": "n", "user_federation": "u", "bearer": "b"}

# The function names every provider takes. OpenAI and Amazon Bedrock allow 64
# characters and Anthropic 128, all of the same few; MCP allows 128, and dots.
MODEL_TOOL_NAME_MAX = 64
_MODEL_TOOL_NAME = re.compile(rf"[A-Za-z0-9_-]{{1,{MODEL_TOOL_NAME_MAX}}}")
_REFUSED_CHARACTER = re.compile(r"[^A-Za-z0-9_-]")
_DIGEST_LENGTH = 8

# The media types Python itself knows, the same on every machine.
_MIME_TYPES = mimetypes.MimeTypes()

# Where a tool offered under another name than its own, as its server lists
# it, keeps its own. The key is not part of the OpenAI tool format, so it is
# taken off before the tool goes to the model.
OWN_NAME_KEY = "mcp_name"


def build_mcp_tool_name(spec_name: str, auth_type: str, server_index: int) -> str:
    """
    Build a name for an MCP tool based on its specification name, auth type, and server index.

    Args:
        spec_name (str): The name of the tool specification.
        auth_type (str): The authentication type (none, user_federation, bearer).
        server_index (int): The index of the MCP server.

    Returns:
        str: The constructed tool name in the format
        "{auth_abbrev}_{server_index}_{spec_name}".
    """
    auth_abbrev = AUTH_TYPE_ABBREVIATIONS.get(auth_type, auth_type)
    return MCP_TOOL_NAME_SEPARATOR.join([auth_abbrev, str(server_index), spec_name])


def parse_mcp_tool_name(tool_name: str) -> tuple[str, str, int]:
    """
    Parse a classic MCP tool name to extract its components.

    Args:
        tool_name (str): Classic tool name in format
        "{auth_abbrev}_{server_index}_{spec_name}".

    Only a name `build_mcp_tool_name` makes is read: the server index is
    written as it does, in ASCII digits with no sign, padding, or leading
    zero, so no two names read as the same tool.

    Returns:
        tuple[str, str, int]: Original spec name, auth type, and server index.
        Returns ("", "", -1) if tool name format is invalid.
    """
    parts = tool_name.split(MCP_TOOL_NAME_SEPARATOR)
    if len(parts) < 3:
        return "", "", -1
    abbreviation_to_auth_type = {v: k for k, v in AUTH_TYPE_ABBREVIATIONS.items()}
    auth_type = abbreviation_to_auth_type.get(parts[0])
    index = parts[1]
    if auth_type is None or not re.fullmatch(r"0|[1-9][0-9]{0,8}", index):
        return "", "", -1
    # Everything after the server index is the original spec name.
    return MCP_TOOL_NAME_SEPARATOR.join(parts[2:]), auth_type, int(index)


def _rename_for_model(name: str, attempt: int) -> str:
    """
    Make a name every provider takes out of one that some refuse.

    The digest tells apart names that become the same once their refused
    characters are replaced or their ends are cut. It is of the name alone, so
    the tool keeps its new name across restarts, which a paused reply outlives.

    Args:
        name (str): The name some provider refuses.
        attempt (int): How many of the names made of it were taken.

    Returns:
        str: The new name.
    """
    seed = name if attempt == 0 else f"{name} {attempt}"
    digest = hashlib.sha256(seed.encode(errors="surrogatepass")).hexdigest()[
        :_DIGEST_LENGTH
    ]
    kept = _REFUSED_CHARACTER.sub("_", name)[: MODEL_TOOL_NAME_MAX - len(digest) - 1]
    return f"{kept}_{digest}"


def assign_model_tool_names(names: Iterable[str]) -> dict[str, str]:
    """
    Give each of a server's tools a name of its own that every provider takes.

    A name they all take is kept. The order of the names changes nothing.

    Args:
        names (Iterable[str]): The names `build_mcp_tool_name` built for the
            server's tools.

    Returns:
        dict[str, str]: The name for the model by the name given.
    """
    unique = set(names)
    assigned = {name: name for name in unique if _MODEL_TOOL_NAME.fullmatch(name)}
    taken = set(assigned)
    for name in sorted(unique - taken):
        renamed = next(
            candidate
            for attempt in count()
            if (candidate := _rename_for_model(name, attempt)) not in taken
        )
        assigned[name] = renamed
        taken.add(renamed)
    return assigned


def transform_mcp_listing_to_classic_tools(
    *, mcp_specs: Sequence[Tool], auth_type: str, server_index: int
) -> list[dict]:
    """
    Transform the tools an MCP server lists to the classic tool format.

    Args:
        mcp_specs (Sequence[Tool]): The server's whole listing, as a tool's
            name for the model is to be no other's.
        auth_type (str): The authentication type (none, user_federation, bearer).
        server_index (int): The index of the MCP server.

    Returns:
        list[dict]: The transformed tools, in the server's order.
    """
    built = [
        build_mcp_tool_name(spec.name, auth_type, server_index) for spec in mcp_specs
    ]
    assigned = assign_model_tool_names(built)
    tools: list[dict] = []
    for spec, name in zip(mcp_specs, built, strict=True):
        tool = transform_mcp_spec_to_classic_tool(mcp_spec=spec, name=assigned[name])
        if assigned[name] != name:
            tool[OWN_NAME_KEY] = spec.name
        tools.append(tool)
    return tools


def transform_mcp_spec_to_classic_tool(*, mcp_spec: Tool, name: str) -> dict:
    """
    Transform an MCP tool specification to a classic tool format.

    Args:
        mcp_spec (Tool): The MCP tool specification.
        name (str): The name to offer the tool to the model under.

    Returns:
        dict: The transformed tool in classic format.
    """
    parameters = deepcopy(mcp_spec.input_schema)

    # Ensure parameters has required fields for OpenAI API
    if "type" not in parameters:
        parameters["type"] = "object"
    if "properties" not in parameters:
        parameters["properties"] = {}

    return {
        "type": "function",
        "function": {
            "name": name,
            # A tool without a description still needs one for the model.
            "description": mcp_spec.description
            or f"Tool which performs {mcp_spec.name}",
            "parameters": parameters,
        },
    }


# Media types of a resource blob that read as text.
TEXT_BLOB_MIME_TYPES = (
    "application/json",
    "application/xml",
    "application/javascript",
    "application/yaml",
    "application/x-yaml",
)


def _blob_text(resource: BlobResourceContents) -> str | None:
    """
    Read a resource blob as text when its media type says it is text.

    Args:
        resource (BlobResourceContents): The blob resource.

    Returns:
        str | None: The text, or None for a binary or undecodable blob.
    """
    mime = resource.mime_type or ""
    if not (
        mime.startswith("text/")
        or mime in TEXT_BLOB_MIME_TYPES
        or mime.endswith(("+json", "+xml"))
    ):
        return None
    try:
        data = base64.b64decode(resource.blob, validate=True)
    except ValueError:
        return None
    return data.decode("utf-8", errors="replace")


def _decode(data: str) -> bytes | None:
    """
    Decode a tool result's base64 content.

    Args:
        data (str): The base64 content.

    Returns:
        bytes | None: The bytes, or None for content that is not base64 or
            decodes to nothing, which Slack would refuse as a file.
    """
    try:
        decoded = base64.b64decode(data, validate=True)
    except ValueError:
        return None
    return decoded or None


def _last_segment(uri: str) -> str:
    """Read the last segment of a URI's path; empty for what is no URI."""
    try:
        return unquote(urlparse(uri).path.rsplit("/", 1)[-1])
    except ValueError:
        return ""


def _file_name(uri: str | None, mime_type: str | None, fallback: str) -> str:
    """
    Name a file from a tool result for the thread.

    Args:
        uri (str | None): The resource's URI, whose last path segment is the
            name when it has one.
        mime_type (str | None): The media type, for the extension of a name
            made up.
        fallback (str): The name to give a file whose URI names none.

    Returns:
        str: The file's name.
    """
    name = _last_segment(uri or "")
    if name:
        return name
    extension = _MIME_TYPES.guess_extension(mime_type or "") or ""
    return f"{fallback}{extension}"


def _block_file(block: ContentBlock) -> FileOutput | None:
    """
    Read one content block of a tool result as a file for the thread.

    A resource is a file whether it is text or binary; an image or audio is
    one too. Text and a link to a resource carry no file.

    Args:
        block (ContentBlock): The content block.

    Returns:
        FileOutput | None: The file, or None for a block that carries none.
    """
    if isinstance(block, (ImageContent, AudioContent)):
        data = _decode(block.data)
        if data is None:
            return None
        return FileOutput(name=_file_name(None, block.mime_type, block.type), data=data)
    if not isinstance(block, EmbeddedResource):
        return None
    resource = block.resource
    uri = str(resource.uri)
    if isinstance(resource, TextResourceContents):
        if not resource.text:
            return None
        # JSON can hold half of a surrogate pair, which UTF-8 cannot.
        data = resource.text.encode("utf-8", errors="replace")
    else:
        data = _decode(resource.blob)
        if data is None:
            return None
    return FileOutput(name=_file_name(uri, resource.mime_type, "resource"), data=data)


def _own_text(block: ContentBlock) -> str | None:
    """
    Read the text one content block of a tool result holds.

    Args:
        block (ContentBlock): The content block.

    Returns:
        str | None: The text, or None for a block that holds none, such as an
            image or a link to a resource.
    """
    if isinstance(block, TextContent):
        return block.text
    if not isinstance(block, EmbeddedResource):
        return None
    if isinstance(block.resource, TextResourceContents):
        return block.resource.text
    return _blob_text(block.resource)


def _link_text(link: ResourceLink) -> str:
    """
    Say where a link to a resource leads, and to what.

    Args:
        link (ResourceLink): The link.

    Returns:
        str: Its title, or its name without one, its URI, and its description
            if it has one.
    """
    text = f"[{link.type}] {link.title or link.name} <{link.uri}>"
    return f"{text}: {link.description}" if link.description else text


def _block_text(block: ContentBlock, file: FileOutput | None) -> str:
    """
    Say what one content block of a tool result contributes as text.

    Args:
        block (ContentBlock): The content block.
        file (FileOutput | None): The file the block went to the thread as,
            if it did.

    Returns:
        str: The block's text, where a link leads, or a note that a block the
            tool message cannot carry was there, and where it went.
    """
    text = _own_text(block)
    if text is not None:
        return text
    if isinstance(block, ResourceLink):
        return _link_text(block)
    if file is not None:
        return f"[{block.type} sent to the thread as {file.name}]"
    return f"[{block.type} omitted]"


def _structured_text(result: CallToolResult) -> str | None:
    """
    Read a tool result's structured content where nothing else tells it.

    A server should repeat its structured content as text for clients that
    read only that, so a result with text is taken to have told it already.

    Args:
        result (CallToolResult): The tool result from the MCP server.

    Returns:
        str | None: The structured content as JSON, or a note that it was
            there when it cannot be written so; None when the result has none
            or its blocks hold text.
    """
    # The server may give null, which is a value too.
    if "structured_content" not in result.model_fields_set:
        return None
    if any((_own_text(block) or "").strip() for block in result.content):
        return None
    try:
        return json.dumps(result.structured_content, ensure_ascii=False)
    except TypeError, ValueError, RecursionError:
        return "[structured content omitted]"


def render_tool_result(
    result: CallToolResult, *, upload_files: bool
) -> tuple[str, list[FileOutput]]:
    """
    Render an MCP tool result as the text of a tool message, and its files.

    A tool message carries only text, so text blocks (and text resources) are
    kept in order, a link to a resource is told as text, and every other block
    is replaced by a note that it was there, so the model knows it received a
    result it cannot see rather than an empty one. Structured content follows
    as JSON when no block holds text. An error result is marked as such, since
    the tool message has no error flag. For a server whose files go to the
    thread, every image, audio, and resource is also a file for the thread,
    and the note says so.

    Args:
        result (CallToolResult): The tool result from the MCP server.
        upload_files (bool): Whether the server's files go to the thread.

    Returns:
        tuple[str, list[FileOutput]]: The text for the tool message, and the
            files for the thread.
    """
    files = [_block_file(block) if upload_files else None for block in result.content]
    lines = [
        _block_text(block, file)
        for block, file in zip(result.content, files, strict=True)
    ]
    structured = _structured_text(result)
    if structured is not None:
        lines = [*(line for line in lines if line.strip()), structured]
    body = "\n".join(lines)
    kept = [file for file in files if file is not None]
    if not result.is_error:
        return body, kept
    return (f"Tool error: {body}" if body else "Tool error"), kept


def render_call_result(
    result: CallToolResult | InputRequiredResult, *, upload_files: bool
) -> tuple[str, list[FileOutput]] | InputRequiredResult:
    """
    Render what a server gave a call, unless it asks for the user's input.

    Args:
        result (CallToolResult | InputRequiredResult): What the server gave.
        upload_files (bool): Whether the server's files go to the thread.

    Returns:
        tuple[str, list[FileOutput]] | InputRequiredResult: The response for
            the model and the files for the thread, or the server's request
            for the user's input as it is.
    """
    if isinstance(result, InputRequiredResult):
        return result
    return render_tool_result(result, upload_files=upload_files)
