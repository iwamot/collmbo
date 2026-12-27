"""What a knowledge base search tells the model when a store's search fails.

`run_vector_store_search` searches each configured store through LiteLLM,
here answered by a fake that gives each store a text of its own. Each run
fails one or both of the searches, in every way they can fail.

The search never fails the tool call. The stores that answer give all
their texts, those that failed give none, and when no store could be
searched the model is told so rather than that nothing was found.
"""

from __future__ import annotations

import litellm
import litellm.vector_stores
import pytest
from footfault import Failure, Patch, Result, check, run

from app import vector_store_service
from app.vector_store_logic import SEARCH_FAILED_MESSAGE
from app.vector_store_service import run_vector_store_search

PROVIDER = "bedrock"


async def search(*, vector_store_id: str, **_: object) -> dict[str, object]:
    """Answer a search with the store's own text."""
    text = f"what {vector_store_id} holds"
    return {"data": [{"content": [{"type": "text", "text": text}]}]}


# How a search fails: it does not answer in time, it is rate-limited, or the
# store cannot be reached.
FAILURES = [
    Failure(litellm.Timeout("timed out", model="", llm_provider=PROVIDER)),
    Failure(litellm.RateLimitError("rate limited", llm_provider=PROVIDER, model="")),
    Failure(litellm.APIConnectionError("refused", llm_provider=PROVIDER, model="")),
]


@pytest.mark.parametrize(
    ("stores", "runs_failing"), [(["vs_aaa"], 3), (["vs_aaa", "vs_bbb"], 9)]
)
def test_failed_searches_leave_the_other_stores_texts_or_say_so(
    stores: list[str], runs_failing: int, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(vector_store_service, "VECTOR_STORE_IDS", ",".join(stores))
    monkeypatch.setattr(vector_store_service, "VECTOR_STORE_PROVIDER", PROVIDER)
    patch = Patch(litellm.vector_stores.asearch, fake=search, failures=FAILURES)

    runs = run(run_vector_store_search, args=["opening hours"], patches=[patch])
    happy = next(runs)
    assert all(f"what {store} holds" in str(happy.return_value) for store in stores)

    def failed(result: Result[str]) -> set[str]:
        return {str(call.kwargs["vector_store_id"]) for call in result.failed_calls()}

    def a_store_that_answered_gives_its_text(result: Result[str]):
        for store in set(stores) - failed(result):
            assert f"what {store} holds" in str(result.return_value), store

    def a_store_that_failed_gives_no_text(result: Result[str]):
        for store in failed(result):
            assert f"what {store} holds" not in str(result.return_value), store

    def with_no_store_searched_the_model_is_told_the_search_failed(result: Result[str]):
        if failed(result) == set(stores):
            assert str(result.return_value) == SEARCH_FAILED_MESSAGE

    checked = check(
        runs,
        # With one store, no store answers when a search fails.
        *([a_store_that_answered_gives_its_text] if len(stores) > 1 else []),
        a_store_that_failed_gives_no_text,
        with_no_store_searched_the_model_is_told_the_search_failed,
    )
    # Each search alone, in each way, and with two stores both in the same way.
    assert checked == runs_failing
