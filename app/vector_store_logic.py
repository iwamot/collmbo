"""
This module contains logical functions for vector store retrieval.
"""

from litellm.types.vector_stores import VectorStoreSearchResponse

VECTOR_STORE_TOOL_NAME = "collmbo_search_knowledge_base"
NO_RESULTS_MESSAGE = "No relevant information was found in the knowledge base."
# Given when no store could be searched, so that the model does not take a
# failed search for one that found nothing.
SEARCH_FAILED_MESSAGE = (
    "The knowledge base could not be searched, so whether it holds relevant "
    "information is unknown."
)


def parse_vector_store_ids(raw: str | None) -> list[str]:
    """
    Parse a comma-separated list of vector store IDs.

    Args:
        raw (str | None): The raw comma-separated value, if there is one.

    Returns:
        list[str]: The parsed IDs with surrounding whitespace stripped and empties dropped.
    """
    if raw is None:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def build_vector_store_tool(description: str) -> dict:
    """
    Build the function tool definition the model calls to search the knowledge base.

    Args:
        description (str): The tool description shown to the model. It guides when the
            model searches, so it can be tailored to the contents of the knowledge base.

    Returns:
        dict: The tool definition in OpenAI function-calling format.
    """
    return {
        "type": "function",
        "function": {
            "name": VECTOR_STORE_TOOL_NAME,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "What to look up, as a short question or phrase.",
                    },
                },
                "required": ["query"],
            },
        },
    }


def choose_vector_store_tools(
    vector_store_ids: str | None, provider: str | None, description: str
) -> tuple[list[dict], list[str]]:
    """
    Choose the knowledge base search tools the settings ask for.

    Args:
        vector_store_ids (str | None): The comma-separated vector store IDs.
        provider (str | None): The provider that holds the stores.
        description (str): The tool description shown to the model.

    Returns:
        tuple[list[dict], list[str]]: A single-element list with the tool, or an
            empty one, and why configured stores cannot be searched.
    """
    if not parse_vector_store_ids(vector_store_ids):
        return [], []
    if not provider:
        return [], [
            (
                "VECTOR_STORE_IDS is set but VECTOR_STORE_PROVIDER is not; "
                "the knowledge base search tool is disabled."
            )
        ]
    return [build_vector_store_tool(description)], []


def build_tool_result_content(
    searches: list[VectorStoreSearchResponse | None],
) -> str:
    """
    Combine vector store search responses into the content of a tool message.

    Args:
        searches (list[VectorStoreSearchResponse | None]): What each store
            gave; None for one that could not be searched, which the others
            answer without.

    Returns:
        str: The concatenated result texts; when there are none, a message
            saying the search failed if no store could be searched, or that
            nothing was found otherwise.
    """
    search_responses = [search for search in searches if search is not None]
    if searches and not search_responses:
        return SEARCH_FAILED_MESSAGE
    texts: list[str] = []
    for search_response in search_responses:
        data = search_response.get("data")
        if not data:
            continue
        for result in data:
            result_content = result.get("content")
            if not result_content:
                continue
            for content_item in result_content:
                text = content_item.get("text")
                if text:
                    texts.append(text)

    if not texts:
        return NO_RESULTS_MESSAGE
    return "\n\n".join(texts)
