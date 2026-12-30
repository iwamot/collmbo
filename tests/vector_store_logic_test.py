import pytest

from app.vector_store_logic import (
    build_tool_result_content,
    build_vector_store_tool,
    choose_vector_store_tools,
    parse_vector_store_ids,
)

NOTHING_FOUND = "No relevant information was found in the knowledge base."
NOT_SEARCHED = (
    "The knowledge base could not be searched, so whether it holds relevant "
    "information is unknown."
)
TOOL = {
    "type": "function",
    "function": {
        "name": "collmbo_search_knowledge_base",
        "description": "Search it.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "What to look up, as a short question or phrase.",
                }
            },
            "required": ["query"],
        },
    },
}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, []),
        ("", []),
        ("  ", []),
        (" , ,", []),
        ("kb-1", ["kb-1"]),
        ("kb-1,kb-2", ["kb-1", "kb-2"]),
        (" kb-2 ,\tk b\n,,日本", ["kb-2", "k b", "日本"]),
        ("kb-1,kb-1", ["kb-1", "kb-1"]),
    ],
)
def test_parse_vector_store_ids(raw: str | None, expected: list[str]):
    assert parse_vector_store_ids(raw) == expected


@pytest.mark.parametrize(("description", "expected"), [("Search it.", TOOL)])
def test_build_vector_store_tool(description: str, expected: dict):
    assert build_vector_store_tool(description) == expected


@pytest.mark.parametrize(
    ("vector_store_ids", "provider", "expected"),
    [
        ("kb-1", "bedrock", ([TOOL], [])),
        ("kb-1, kb-2", "bedrock", ([TOOL], [])),
        (None, "bedrock", ([], [])),
        ("", "bedrock", ([], [])),
        (" , ", "bedrock", ([], [])),
        (None, None, ([], [])),
        # The operator is told which setting is missing.
        (
            "kb-1",
            None,
            (
                [],
                [
                    (
                        "VECTOR_STORE_IDS is set but VECTOR_STORE_PROVIDER is not; "
                        "the knowledge base search tool is disabled."
                    )
                ],
            ),
        ),
        (
            "kb-1",
            "",
            (
                [],
                [
                    (
                        "VECTOR_STORE_IDS is set but VECTOR_STORE_PROVIDER is not; "
                        "the knowledge base search tool is disabled."
                    )
                ],
            ),
        ),
    ],
)
def test_choose_vector_store_tools(
    vector_store_ids: str | None,
    provider: str | None,
    expected: tuple[list[dict], list[str]],
):
    chosen = choose_vector_store_tools(vector_store_ids, provider, "Search it.")

    assert chosen == expected


@pytest.mark.parametrize(
    ("searches", "expected"),
    [
        ([{"data": [{"content": [{"text": "one"}]}]}], "one"),
        ([{"data": [{"content": [{"text": "a"}, {"text": "b"}]}]}], "a\n\nb"),
        (
            [
                {
                    "data": [
                        {"content": [{"text": "a"}]},
                        {"content": [{"text": "日\n本"}]},
                    ]
                }
            ],
            "a\n\n日\n本",
        ),
        (
            [
                {"data": [{"content": [{"text": "first store"}]}]},
                {"data": [{"content": [{"text": "second store"}]}]},
            ],
            "first store\n\nsecond store",
        ),
        # A result without text leaves the others.
        ([{"data": [{"content": None}, {"content": [{"text": "a"}]}]}], "a"),
        ([{"data": [{"content": [{"text": ""}, {}, {"text": "a"}]}]}], "a"),
        # So does a store that could not be searched.
        ([None, {"data": [{"content": [{"text": "a"}]}]}], "a"),
        ([], NOTHING_FOUND),
        ([{}], NOTHING_FOUND),
        ([{"data": None}], NOTHING_FOUND),
        ([{"data": []}], NOTHING_FOUND),
        ([{"data": [{"content": None}]}], NOTHING_FOUND),
        ([{"data": [{"content": [{"text": None}]}]}], NOTHING_FOUND),
        ([{"data": [{"content": [{}]}]}], NOTHING_FOUND),
        ([{"data": [{"content": [{"text": ""}]}]}], NOTHING_FOUND),
        ([{"data": []}, None], NOTHING_FOUND),
        # No store could be searched, so nothing is known.
        ([None], NOT_SEARCHED),
        ([None, None], NOT_SEARCHED),
    ],
)
def test_build_tool_result_content(searches: list, expected: str):
    assert build_tool_result_content(searches) == expected
