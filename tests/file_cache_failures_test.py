"""What opening the bucket for a reply's files gives when no client can be made.

A client that cannot be made (the profile named is not there, say) fails
whoever opens the cache, and is made again for the next one.
"""

from __future__ import annotations

from collections.abc import Iterator

import boto3
import pytest
from botocore.exceptions import NoRegionError, ProfileNotFound
from cobito import S3FileCache
from footfault import Failure, Patch, Result, check, run

from app import file_cache_service
from tests.reply_failures_test import BUCKET, TEAM, FakeS3

CLIENT_FAILURES = [
    Failure(ProfileNotFound(profile="desk")),
    Failure(NoRegionError()),
]


@pytest.fixture(autouse=True)
def no_client_yet(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(file_cache_service, "FILE_BUCKET", BUCKET)
    monkeypatch.setattr(boto3, "client", lambda _: FakeS3())
    yield
    file_cache_service._client.cache_clear()


def test_a_client_that_cannot_be_made_is_made_again_for_the_next():
    runs = run(
        file_cache_service._client,
        patches=[Patch(boto3.client, failures=CLIENT_FAILURES)],
        reset=[file_cache_service._client.cache_clear],
    )
    # One client is enough for every reply.
    assert next(runs).return_value is file_cache_service._client()

    def the_failure_comes_out_and_is_not_kept(result: Result):
        assert result.raised is result.failures()[0].effect
        assert isinstance(file_cache_service._client(), FakeS3)

    check(runs, the_failure_comes_out_and_is_not_kept)


def test_the_cache_is_opened_or_opening_it_fails():
    runs = run(
        file_cache_service.open_file_cache,
        args=[TEAM],
        patches=[Patch(boto3.client, failures=CLIENT_FAILURES)],
        reset=[file_cache_service._client.cache_clear],
    )
    assert isinstance(next(runs).return_value, S3FileCache)

    def the_failure_comes_out(result: Result):
        assert result.raised is result.failures()[0].effect

    check(runs, the_failure_comes_out)


@pytest.mark.parametrize(("bucket", "team"), [(None, TEAM), (BUCKET, None)])
def test_with_no_bucket_or_no_workspace_there_is_no_cache(
    bucket: str | None, team: str | None, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(file_cache_service, "FILE_BUCKET", bucket)
    assert file_cache_service.open_file_cache(team) is None
