"""What starting and stopping Collmbo leaves when one call fails.

Slack, its socket and the queue are fakes. Each run fails one of the calls,
in every way it can fail, and once more each call that failure brought about.

Starting to read the queue gives the reading or fails, and then nothing is
read. A start that cannot tell whose the token is, or cannot connect, raises,
so that the container is started again, and waits for no signal. Once Collmbo
was asked to stop, it ends without raising whatever fails: nobody is waited
for to sign in, and a half-streamed reply is closed, unless Slack refused to.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from dataclasses import replace

import aiohttp
import boto3
import pytest
from botocore.exceptions import NoCredentialsError
from cobito import SHUTDOWN_TEXT, RotatingChatStream
from footfault import Failure, Patch, Result, check, run
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_sdk.web.async_client import AsyncWebClient
from slack_sdk.web.async_slack_response import AsyncSlackResponse

import main
from app.mcp import agentcore_service, config_service, shared_tools_service
from app.mcp.config_logic import normalize_mcp_config
from tests.reply_failures_test import (
    ANY_SLACK_CALL,
    BOT,
    BOT_AUTH,
    CHANNEL,
    PERSON,
    POST,
    TEAM,
    FakeSlack,
    response,
)

QUEUE_URL = "https://sqs.us-east-1.amazonaws.com/123456789012/requests.fifo"
HALF = "It is half"
IDENTITY = response({"ok": True, "team_id": TEAM, "user_id": BOT})
SOCKET_FAILURES = [
    Failure(aiohttp.ClientConnectionError("connection reset")),
    Failure(TimeoutError()),
]


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Collmbo's settings, with no servers and no queue."""
    monkeypatch.setenv("SLACK_BOT_TOKEN", BOT_AUTH)
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-test")
    monkeypatch.setattr(main, "ENV", replace(main.ENV, sqs_queue_url=None))
    monkeypatch.setattr(config_service, "mcp_config", normalize_mcp_config(None))
    monkeypatch.setattr(shared_tools_service, "_loaded", {})
    monkeypatch.setattr(agentcore_service, "active_sign_ins", {})
    loggers = [logging.getLogger(name) for name in ("app", "cobito", "main")]
    levels = [logger.level for logger in loggers]
    yield
    for logger, level in zip(loggers, levels, strict=True):
        logger.setLevel(level)


async def nothing(*_: object) -> None:
    pass


async def auth_test(_: AsyncWebClient) -> AsyncSlackResponse:
    return IDENTITY


@pytest.mark.usefixtures("configured")
def test_a_failed_start_raises_and_a_stop_ends_what_is_in_flight():
    slack = FakeSlack()
    sign_ins: list[agentcore_service.SignIn] = []

    async def work_then_stop() -> None:
        """What is in flight when the signal comes."""
        streamer = RotatingChatStream(
            slack,
            channel=CHANNEL,
            thread_ts=POST,
            recipient_team_id=TEAM,
            recipient_user_id=PERSON,
            buffer_size=1,
        )
        await streamer.append(markdown_text=HALF)
        for person in ("U1", "U2"):
            sign_ins.append(agentcore_service.start_sign_in(person, "mail"))

    connect = AsyncSocketModeHandler.connect_async
    runs = run(
        main.main,
        patches=[
            Patch(AsyncWebClient.auth_test, fake=auth_test, failures=ANY_SLACK_CALL),
            Patch(connect, fake=nothing, failures=SOCKET_FAILURES),
            Patch(main.wait_for_shutdown_signal, fake=work_then_stop),
            Patch(
                AsyncSocketModeHandler.close_async,
                fake=nothing,
                failures=SOCKET_FAILURES,
            ),
            Patch(slack.chat_stopStream, failures=ANY_SLACK_CALL),
        ],
        reset=[
            slack,
            sign_ins.clear,
            agentcore_service.active_sign_ins.clear,
        ],
    )

    def started(result: Result) -> bool:
        starting = (AsyncWebClient.auth_test, connect)
        return not any(result.failed_calls(to=call) for call in starting)

    def a_failed_start_raises_and_waits_for_no_signal(result: Result):
        if not started(result):
            assert result.raised is result.failures()[0].effect
            assert not result.calls(to=main.wait_for_shutdown_signal)

    def nothing_connects_without_knowing_whose_token_it_is(result: Result):
        if result.failed_calls(to=AsyncWebClient.auth_test):
            assert not result.calls(to=connect)

    def a_stop_raises_nothing(result: Result):
        if started(result):
            assert result.raised is None

    def a_stop_ends_every_waiting_for_a_person(result: Result):
        if started(result):
            assert [sign_in.cancelled for sign_in in sign_ins] == [True, True]
            assert agentcore_service.active_sign_ins == {}

    def a_stop_closes_the_reply_with_a_note_unless_slack_refused(result: Result):
        if started(result) and not result.failed_calls(to=slack.chat_stopStream):
            assert not slack.open
            assert slack.text() == f"{HALF}\n\n{SHUTDOWN_TEXT}"

    happy = next(runs)
    a_stop_raises_nothing(happy)
    a_stop_ends_every_waiting_for_a_person(happy)
    a_stop_closes_the_reply_with_a_note_unless_slack_refused(happy)
    check(
        runs,
        a_failed_start_raises_and_waits_for_no_signal,
        nothing_connects_without_knowing_whose_token_it_is,
        a_stop_raises_nothing,
        a_stop_ends_every_waiting_for_a_person,
        a_stop_closes_the_reply_with_a_note_unless_slack_refused,
    )


def test_the_queue_is_read_or_starting_to_fails_and_nothing_is():
    class Queue:
        """A queue nothing arrives on."""

        def receive_message(self, **_: str | int) -> dict:
            return {}

    slack = FakeSlack()
    queue = Queue()
    runs = run(
        main.start_polling,
        args=[slack, BOT_AUTH, IDENTITY, QUEUE_URL],
        patches=[
            Patch(
                boto3.client,
                fake=lambda *_, **__: queue,
                failures=[Failure(NoCredentialsError)],
            ),
            Patch(main.poll_queue, fake=nothing),
        ],
    )
    happy = next(runs)
    assert isinstance(happy.return_value, asyncio.Task)
    [reading] = happy.calls(to=main.poll_queue)
    assert reading.args[:3] == (queue, QUEUE_URL, slack)

    def a_start_that_fails_raises_and_leaves_nothing_reading(result: Result):
        assert result.raised is not None
        assert not result.calls(to=main.poll_queue)

    check(runs, a_start_that_fails_raises_and_leaves_nothing_reading)


def test_without_a_queue_nothing_is_read():
    slack = FakeSlack()
    assert asyncio.run(main.start_polling(slack, BOT_AUTH, IDENTITY, None)) is None


def test_an_event_is_acknowledged_or_the_failure_comes_out():
    class Bolt:
        async def ack(self) -> None:
            pass

    bolt = Bolt()
    runs = run(
        main.just_ack,
        args=lambda: [bolt.ack],
        patches=[Patch(bolt.ack, failures=SOCKET_FAILURES)],
    )
    assert len(next(runs).calls()) == 1

    def the_failure_comes_out(result: Result):
        assert result.raised is result.failures()[0].effect

    check(runs, the_failure_comes_out)
