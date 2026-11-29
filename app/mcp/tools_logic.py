"""
This module provides logical functions for MCP tools.
"""

import base64
import binascii
from copy import deepcopy

from mcp.types import (
    BlobResourceContents,
    CallToolResult,
    ContentBlock,
    EmbeddedResource,
    TextContent,
    TextResourceContents,
    Tool,
)

MCP_TOOL_NAME_SEPARATOR = "_"

AUTH_TYPE_ABBREVIATIONS = {"none": "n", "user_federation": "u", "bearer": "b"}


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


def transform_mcp_spec_to_classic_tool(
    *,
    mcp_spec: Tool,
    auth_type: str,
    server_index: int,
) -> dict:
    """
    Transform an MCP tool specification to a classic tool format.

    Args:
        mcp_spec (Tool): The MCP tool specification.
        auth_type (str): The authentication type (none, user_federation, bearer).
        server_index (int): The index of the MCP server.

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
            "name": build_mcp_tool_name(mcp_spec.name, auth_type, server_index),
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
    except binascii.Error:
        return None
    return data.decode("utf-8", errors="replace")


def _block_text(block: ContentBlock) -> str:
    """
    Say what one content block of a tool result contributes as text.

    Args:
        block (ContentBlock): The content block.

    Returns:
        str: The block's text, or a note that a block the tool message
            cannot carry was there.
    """
    if isinstance(block, TextContent):
        return block.text
    if isinstance(block, EmbeddedResource):
        resource = block.resource
        if isinstance(resource, TextResourceContents):
            return resource.text
        text = _blob_text(resource)
        if text is not None:
            return text
    return f"[{block.type} omitted]"


def render_tool_result(result: CallToolResult) -> str:
    """
    Render an MCP tool result as the text of a tool message.

    A tool message carries only text, so text blocks (and text resources) are
    kept in order and every other block is replaced by a note that it was
    there, so the model knows it received a result it cannot see rather than
    an empty one. An error result is marked as such, since the tool message has
    no error flag.

    Args:
        result (CallToolResult): The tool result from the MCP server.

    Returns:
        str: The text for the tool message.
    """
    body = "\n".join(_block_text(block) for block in result.content)
    if not result.is_error:
        return body
    return f"Tool error: {body}" if body else "Tool error"
