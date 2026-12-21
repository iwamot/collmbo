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


@pytest.mark.parametrize(
    ("stores", "runs_failing"), [(["vs_aaa"], 3), (["vs_aaa", "vs_bbb"], 15)]
)
def test_failed_searches_leave_the_other_stores_texts_or_say_so(
    stores: list[str], runs_failing: int, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(vector_store_service, "VECTOR_STORE_IDS", ",".join(stores))
    monkeypatch.setattr(vector_store_service, "VECTOR_STORE_PROVIDER", PROVIDER)
    boundary = Boundary(
        litellm.vector_stores, "asearch", answer=search, failures=FAILURES
    )

    runs = cases(
        lambda: run_vector_store_search("opening hours"),
        [boundary],
        second_failures="all",
    )
    happy = next(runs)
    assert all(f"what {store} holds" in str(happy.result) for store in stores)

    checked = 0
    for case in runs:
        checked += 1
        failed = [str(call.kwargs["vector_store_id"]) for call in case.failed_calls]
        assert failed, case
        content = str(case.result)
        if set(failed) == set(stores):
            assert content == SEARCH_FAILED_MESSAGE, case
            continue
        for store in stores:
            assert (f"what {store} holds" in content) == (store not in failed), case
    # Each search alone, in each way, and with two stores both in each pair.
    assert checked == runs_failing
