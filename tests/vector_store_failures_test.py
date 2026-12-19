"""What a knowledge base search tells the model when a store's search fails.

`run_vector_store_search` searches each configured store through LiteLLM,
here answered by a fake that gives each store a text of its own. Each run
fails exactly one of the searches, in every way it can fail.

The search never fails the tool call. The stores that answer give all
their texts, the one that failed gives none, and when no store could be
searched the model is told so rather than that nothing was found.
"""

from __future__ import annotations

import asyncio

import litellm
import litellm.vector_stores
import pytest
from footfault import Boundary, cases, raises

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
    raises(lambda: litellm.Timeout("timed out", model="", llm_provider=PROVIDER)),
    raises(
        lambda: litellm.RateLimitError("rate limited", llm_provider=PROVIDER, model="")
    ),
    raises(
        lambda: litellm.APIConnectionError("refused", llm_provider=PROVIDER, model="")
    ),
]


@pytest.mark.parametrize("stores", [["vs_aaa"], ["vs_aaa", "vs_bbb"]])
def test_one_failed_search_leaves_the_other_stores_texts_or_says_it_failed(
    stores: list[str], monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(vector_store_service, "VECTOR_STORE_IDS", ",".join(stores))
    monkeypatch.setattr(vector_store_service, "VECTOR_STORE_PROVIDER", PROVIDER)
    boundary = Boundary(
        litellm.vector_stores, "asearch", answer=search, failures=FAILURES
    )

    runs = cases(
        lambda: asyncio.run(run_vector_store_search("opening hours")), [boundary]
    )
    happy = next(runs)
    assert all(f"what {store} holds" in str(happy.result) for store in stores)

    checked = 0
    for case in runs:
        checked += 1
        assert case.failed_call is not None
        failed = case.failed_call.kwargs["vector_store_id"]
        answered = [store for store in stores if store != failed]
        content = str(case.result)
        if not answered:
            assert content == SEARCH_FAILED_MESSAGE, str(case)
        for store in answered:
            assert f"what {store} holds" in content, str(case)
        assert f"what {failed} holds" not in content, str(case)
    assert checked == len(stores) * len(FAILURES)
