"""What a conversation is read as when its names or files cannot be read.

The thread has one post with an image. Its names come from Slack and the
image from Slack's file host, or from the bucket that keeps copies; all are
the fakes of `reply_failures_test`. Each run fails one of the calls, at every
position and in every way it can fail.

A conversation is never read without a file it was to have: reading the files
gives all of them or fails. A name that cannot be read is left out, and the
conversation is read all the same.
"""

from __future__ import annotations

import base64

import aiohttp
import pytest
from cobito import DisplayNames, FileToFetch, S3FileCache, _files
from footfault import Patch, Result, check, run

from app import bolt_listeners
from app.bolt_listeners import fetch_file_blocks_for_selections, gather_conversation
from app.message_logic import FileBlock
from tests.reply_failures_test import (
    ANY_SLACK_CALL,
    BOT,
    BOT_AUTH,
    BUCKET,
    DOWNLOAD_LASTING,
    DOWNLOAD_PASSING,
    IMAGE,
    IMAGE_FILE,
    IMAGE_URL,
    PERSON,
    POST,
    S3_FAILURES,
    TEAM,
    FakeS3,
    FakeSlack,
    download,
)

ID = "F0IMAGE01"
SELECTION = FileToFetch(
    file_id=ID,
    url=IMAGE_URL,
    modality="image",
    format="png",
    name="clock.png",
    editable=False,
)
CONTENT = base64.b64encode(IMAGE).decode()


@pytest.fixture(autouse=True)
def at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_files, "retry_delay_seconds", lambda _: 0)
    monkeypatch.setattr(bolt_listeners, "FILE_INPUT_MODALITIES", ("image",))


def file_patches(s3: FakeS3) -> list[Patch]:
    return [
        Patch(
            aiohttp.ClientSession.get,
            fake=download,
            failures=[*DOWNLOAD_PASSING, *DOWNLOAD_LASTING],
        ),
        Patch(s3.get_object, failures=S3_FAILURES),
        Patch(s3.put_object, failures=S3_FAILURES),
    ]


def lasting(result: Result) -> bool:
    return any(failure in DOWNLOAD_LASTING for failure in result.failures())


def fetched(blocks: dict[str, FileBlock]) -> list[tuple[str, bool]]:
    """Which files there are, and whether each has its content."""
    return [(key, CONTENT in str(block.item)) for key, block in blocks.items()]


def test_the_files_are_all_there_or_fetching_them_fails():
    s3 = FakeS3()
    runs = run(
        fetch_file_blocks_for_selections,
        args=lambda: [
            BOT_AUTH,
            [SELECTION],
            S3FileCache(s3, bucket=BUCKET, team_id=TEAM),
        ],
        patches=file_patches(s3),
        reset=[s3],
    )
    whole = [(ID, True)]
    assert fetched(next(runs).return_value) == whole

    def files_that_are_given_are_all_there(result: Result):
        if result.raised is None:
            assert fetched(result.return_value) == whole

    def a_download_that_fails_for_good_fails_it(result: Result):
        if lasting(result):
            assert result.raised is not None

    def only_a_failed_download_fails_it(result: Result):
        if not result.failed_calls(to=aiohttp.ClientSession.get):
            assert result.raised is None

    check(
        runs,
        files_that_are_given_are_all_there,
        a_download_that_fails_for_good_fails_it,
        only_a_failed_download_fails_it,
    )


def test_a_conversation_is_read_with_its_files_and_the_names_that_could_be_read(
    monkeypatch: pytest.MonkeyPatch,
):
    slack = FakeSlack()
    s3 = FakeS3()
    replies = [{"user": PERSON, "ts": POST, "text": "look", "files": [IMAGE_FILE]}]

    def nobody_is_known() -> None:
        monkeypatch.setattr(bolt_listeners, "_names", DisplayNames())

    runs = run(
        gather_conversation,
        kwargs={
            "client": slack,
            "file_cache": S3FileCache(s3, bucket=BUCKET, team_id=TEAM),
            "replies": replies,
            "bot_user_id": BOT,
            "bot_token": BOT_AUTH,
            "bot_scopes": ["files:read"],
        },
        patches=[
            Patch(slack.users_info, failures=ANY_SLACK_CALL),
            *file_patches(s3),
        ],
        reset=[s3, nobody_is_known],
    )

    def read(result: Result) -> tuple[list[dict], list[tuple[str, bool]]]:
        kept, blocks, _ = result.return_value
        return kept, fetched(blocks)

    whole = (replies, [(ID, True)])
    happy = next(runs)
    assert read(happy) == whole
    assert happy.return_value[2] == {PERSON: "alice"}

    def a_conversation_that_is_read_has_its_file(result: Result):
        if result.raised is None:
            assert read(result) == whole

    def it_fails_when_a_download_fails_for_good(result: Result):
        if lasting(result):
            assert result.raised is not None

    def a_name_that_cannot_be_read_is_left_out(result: Result):
        if result.failed_calls(to=slack.users_info) and not result.failed_calls(
            to=aiohttp.ClientSession.get
        ):
            assert result.raised is None
            assert result.return_value[2] == {}

    check(
        runs,
        a_conversation_that_is_read_has_its_file,
        it_fails_when_a_download_fails_for_good,
        a_name_that_cannot_be_read_is_left_out,
    )
