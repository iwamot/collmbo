"""
The knowledge base search over the vector stores.

The model decides when to search via a function tool. On a tool call, Collmbo runs the
search through ``litellm.vector_stores.asearch()`` and returns the results as the tool
output, so no separate LiteLLM proxy is required.
"""

import logging
import os
from functools import cache

import litellm
import litellm.vector_stores
from litellm.types.vector_stores import VectorStoreSearchResponse

from app.env import (
    VECTOR_STORE_IDS,
    VECTOR_STORE_PROVIDER,
    VECTOR_STORE_TOOL_DESCRIPTION,
)
from app.vector_store_logic import (
    build_tool_result_content,
    choose_vector_store_tools,
    parse_vector_store_ids,
)

logger = logging.getLogger(__name__)


@cache
def load_vector_store_tools() -> list[dict]:
    """
    Get the knowledge base search tool, once for the whole process.

    Returns:
        list[dict]: A single-element list with the tool, or an empty list when
            it is not configured. What is missing is logged.
    """
    tools, problems = choose_vector_store_tools(
        VECTOR_STORE_IDS, VECTOR_STORE_PROVIDER, VECTOR_STORE_TOOL_DESCRIPTION
    )
    for problem in problems:
        logger.warning(problem)
    return tools


async def search_store(
    vector_store_id: str, query: str
) -> VectorStoreSearchResponse | None:
    """
    Search a vector store.

    Args:
        vector_store_id (str): The store.
        query (str): What to search for.

    Returns:
        VectorStoreSearchResponse | None: The results; None when the search
            failed.
    """
    try:
        return await litellm.vector_stores.asearch(
            vector_store_id=vector_store_id,
            query=query,
            custom_llm_provider=VECTOR_STORE_PROVIDER,
            aws_region_name=os.environ.get("AWS_REGION_NAME"),
        )
    except Exception:
        logger.warning(
            "Vector store search failed for %s; skipping.",
            vector_store_id,
            exc_info=True,
        )
        return None


async def run_vector_store_search(query: str) -> str:
    """
    Search the configured vector stores and return the results as tool content.

    A store whose search fails is logged and skipped, so the others still
    answer; when none can be searched, the model is told the search failed.

    Args:
        query (str): The search query provided by the model.

    Returns:
        str: The combined search results as the content of a tool message.
    """
    return build_tool_result_content(
        [
            await search_store(vector_store_id, query)
            for vector_store_id in parse_vector_store_ids(VECTOR_STORE_IDS or "")
        ]
    )
