"""What keeping and reading back a paused reply give when the bucket fails.

A paused reply is kept in the asking message's metadata, or in a bucket when
it does not fit. Each run fails the bucket's one call, in every way it can.
Keeping either gives what the reply is read back by or fails, so that nobody
is asked a question whose answer has nothing to go on with; and reading back
gives the whole reply or fails.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import boto3
import pytest
from cobito import METADATA_MAX_BYTES, S3PausedRuns, metadata_bytes
from footfault import Patch, Result, check, run

from app import paused_run_service
from app.paused_run_service import keep_paused_run, load_paused_run
from tests.reply_failures_test import CLIENT_FAILURES, S3_FAILURES, FakeS3

BUCKET = "paused"
# Too big for the metadata.
LARGE = {"thread_ts": "1.000100", "turn": [{"content": "日本" * 4000}]}


@pytest.fixture
def s3(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeS3]:
    s3 = FakeS3()
    monkeypatch.setattr(paused_run_service, "PAUSED_RUN_BUCKET", BUCKET)
    monkeypatch.setattr(boto3, "client", lambda _: s3)
    paused_run_service._paused_runs.cache_clear()
    yield s3
    paused_run_service._paused_runs.cache_clear()


@pytest.mark.usefixtures("s3")
def test_a_client_that_cannot_be_made_is_made_again_for_the_next():
    runs = run(
        paused_run_service._paused_runs,
        patches=[Patch(boto3.client, failures=CLIENT_FAILURES)],
        reset=[paused_run_service._paused_runs.cache_clear],
    )
    assert next(runs).return_value is paused_run_service._paused_runs()

    def the_failure_comes_out_and_is_not_kept(result: Result):
        assert result.raised is result.failures()[0].effect
        assert isinstance(paused_run_service._paused_runs(), S3PausedRuns)

    check(runs, the_failure_comes_out_and_is_not_kept)


def test_a_large_reply_is_kept_under_the_key_given_or_keeping_it_fails(s3: FakeS3):
    runs = run(
        keep_paused_run,
        args=[LARGE],
        patches=[Patch(s3.put_object, failures=S3_FAILURES)],
        reset=[s3],
    )
    metadata = next(runs).return_value
    assert metadata is not None
    assert metadata_bytes(metadata) <= METADATA_MAX_BYTES
    assert list(s3.objects) == [metadata["event_payload"]["run_key"]]

    def a_failed_keeping_gives_nothing_to_ask_with(result: Result):
        assert result.raised is result.failures()[0].effect

    check(runs, a_failed_keeping_gives_nothing_to_ask_with)


def test_reading_back_gives_the_whole_reply_or_fails(s3: FakeS3):
    key = asyncio.run(S3PausedRuns(s3, bucket=BUCKET).store(LARGE))
    runs = run(
        load_paused_run,
        args=[{"run_key": key}],
        patches=[Patch(s3.get_object, failures=S3_FAILURES)],
    )
    assert next(runs).return_value == LARGE

    def a_failed_reading_gives_no_reply(result: Result):
        assert result.raised is result.failures()[0].effect

    check(runs, a_failed_reading_gives_no_reply)


def test_a_small_reply_is_kept_in_the_metadata_and_a_large_one_needs_a_bucket(
    s3: FakeS3, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(paused_run_service, "PAUSED_RUN_BUCKET", None)
    small = {"thread_ts": "1.000100", "turn": []}
    metadata = asyncio.run(keep_paused_run(small))
    assert metadata is not None
    assert asyncio.run(load_paused_run(metadata["event_payload"])) == small
    assert asyncio.run(keep_paused_run(LARGE)) is None
    assert not s3.objects
