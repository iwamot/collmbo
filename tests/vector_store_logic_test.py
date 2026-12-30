from copy import deepcopy
from itertools import product

from app.vector_store_logic import (
    NO_RESULTS_MESSAGE,
    SEARCH_FAILED_MESSAGE,
    VECTOR_STORE_TOOL_NAME,
    build_tool_result_content,
    build_vector_store_tool,
    choose_vector_store_tools,
    parse_vector_store_ids,
)


def test_the_ids_are_what_stands_between_the_commas():
    # What may stand between two commas, with the ID it gives, if any.
    items = [
        ("", None),
        ("  ", None),
        ("kb-1", "kb-1"),
        (" kb-2 ", "kb-2"),
        ("\tk b\n", "k b"),
        ("日本", "日本"),
    ]
    assert parse_vector_store_ids(None) == []
    for size in range(1, 5):
        for picked in product(items, repeat=size):
            raw = ",".join(text for text, _ in picked)
            ids = [id_ for _, id_ in picked if id_ is not None]
            assert parse_vector_store_ids(raw) == ids, raw


def test_the_tool_takes_a_query_and_is_described_as_given():
    for description in ["", "Search the knowledge base.", '日本 "{x}"\n']:
        tool = build_vector_store_tool(description)
        function = tool["function"]
        assert tool["type"] == "function"
        assert function["name"] == VECTOR_STORE_TOOL_NAME
        assert function["description"] == description
        assert function["parameters"]["type"] == "object"
        assert function["parameters"]["required"] == ["query"]
        assert list(function["parameters"]["properties"]) == ["query"]
        assert function["parameters"]["properties"]["query"]["type"] == "string"


def test_the_tool_is_offered_when_a_store_and_its_provider_are_set():
    for ids, provider in product(
        [None, "", " , ", "kb-1", "kb-1, kb-2"], [None, "", "bedrock"]
    ):
        chosen, problems = choose_vector_store_tools(ids, provider, "Search it.")
        if ids not in ("kb-1", "kb-1, kb-2"):
            assert (chosen, problems) == ([], []), (ids, provider)
        elif provider:
            assert chosen == [build_vector_store_tool("Search it.")], (ids, provider)
            assert problems == []
        else:
            # The operator is told which setting is missing.
            assert chosen == []
            [problem] = problems
            assert "VECTOR_STORE_PROVIDER is not" in problem


# What one store may answer, with the texts it holds.
RESPONSES: list = [
    ({}, []),
    ({"data": None}, []),
    ({"data": []}, []),
    ({"data": [{"content": None}]}, []),
    ({"data": [{"content": [{"text": None}]}]}, []),
    ({"data": [{"content": [{}]}]}, []),
    ({"data": [{"content": [{"text": ""}]}]}, []),
    ({"data": [{"content": [{"text": "chunk one"}]}]}, ["chunk one"]),
    ({"data": [{"content": [{"text": "a"}, {"text": "b"}]}]}, ["a", "b"]),
    ({"data": [{"content": None}, {"content": [{"text": "日\n本"}]}]}, ["日\n本"]),
]


def test_a_result_holds_every_text_found_or_says_why_there_is_none():
    # None is a store that could not be searched.
    for size in range(5):
        for picked in product([*RESPONSES, (None, [])], repeat=size):
            searches = [search for search, _ in picked]
            texts = [text for _, found in picked for text in found]
            given = deepcopy(searches)
            content = build_tool_result_content(searches)
            if texts:
                assert content == "\n\n".join(texts), picked
            elif searches and all(search is None for search in searches):
                # No store could be searched, so nothing is known.
                assert content == SEARCH_FAILED_MESSAGE
            else:
                assert content == NO_RESULTS_MESSAGE, picked
            assert searches == given
