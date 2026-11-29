"""
I/O for downloading Slack files and converting them to content items.

Selection and the retry policy are pure (`slack_file_logic`); this module
performs the authorized downloads with the bot token and base64-encodes the
content for the request.
"""

import asyncio
import base64
import logging

import httpx
from slack_sdk.errors import SlackApiError

from app.slack_file_logic import (
    MAX_DOWNLOAD_ATTEMPTS,
    FileBlock,
    FileToFetch,
    build_file_block,
    expected_content_types,
    is_retryable_status,
    retry_delay_seconds,
)

logger = logging.getLogger(__name__)

PDF_MAGIC_PREFIX = b"%PDF-"

# What one file download is given. `connect` and `read` are the limits that
# judge it: how long the socket may take to open, and how long the transfer
# may go silent. Both bound waiting on a connection that has stopped rather
# than one that is merely slow — how large a file may be is
# `MAX_BYTES_BY_MODALITY`'s to say, and a limit on the download as a whole
# would refuse a video Collmbo accepts on any line too slow to carry it in
# time. `_DOWNLOAD_TOTAL_SECONDS` is the backstop above them, for a transfer
# that trickles without ever falling silent: at 120 seconds the largest file
# accepted, 18,750,000 bytes, still arrives on a line holding 1.25 Mbps.
_DOWNLOAD_TIMEOUT = httpx.Timeout(10, connect=10, read=10)
_DOWNLOAD_TOTAL_SECONDS = 120

# How many of a thread's files are downloaded at once. One at a time, a
# thread full of attachments waits on each in turn; all at once opens as
# many connections to Slack's file host as there are files. The host is not
# a Web API method with a documented rate tier, so the number is Collmbo's
# own: a few in flight bounds the wait by the slowest file rather than the
# sum, without a burst on the host.
MAX_CONCURRENT_DOWNLOADS = 5


class _TransientDownloadError(SlackApiError):
    """A download failure a further attempt could still get past."""


async def fetch_file_blocks(
    selections: list[FileToFetch], *, bot_token: str
) -> dict[str, FileBlock]:
    """
    Download the selected Slack files and build their content items.

    Args:
        selections (list[FileToFetch]): The files to download.
        bot_token (str): The bot token authorizing the downloads.

    Returns:
        dict[str, FileBlock]: Content items keyed by Slack file ID.
    """
    if not selections:
        return {}
    slots = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)
    async with httpx.AsyncClient(
        timeout=_DOWNLOAD_TIMEOUT, follow_redirects=True
    ) as client:

        async def fetch(selection: FileToFetch) -> FileBlock | None:
            async with slots:
                content = await _download_slack_file(
                    client=client,
                    url=selection.url,
                    bot_token=bot_token,
                    expected_content_types=expected_content_types(selection.format),
                )
            if selection.format == "pdf" and not content.startswith(PDF_MAGIC_PREFIX):
                logger.warning(f"Skipped invalid PDF (url: {selection.url})")
                return None
            return build_file_block(
                selection, data_base64=base64.b64encode(content).decode("utf-8")
            )

        try:
            async with asyncio.TaskGroup() as group:
                tasks = [
                    group.create_task(fetch(selection)) for selection in selections
                ]
        except ExceptionGroup as failures:
            # The downloads are independent, so the first failure is the
            # one the turn fails on; the group adds only that the rest were
            # cancelled with it.
            raise failures.exceptions[0] from None
    return {
        selection.file_id: block
        for selection, task in zip(selections, tasks, strict=True)
        if (block := task.result()) is not None
    }


async def _download_slack_file(
    *,
    client: httpx.AsyncClient,
    url: str,
    bot_token: str,
    expected_content_types: list[str],
) -> bytes:
    """
    Download one Slack file, retrying the failures a retry could clear.

    A reachability problem — a dropped connection, a timeout, Slack asking
    to slow down or having a bad moment — costs the whole reply otherwise,
    since one unreadable attachment fails the turn. The last attempt's
    error propagates: the file the model was meant to see is missing either
    way, and failing loudly beats answering about a file it never got.

    Args:
        client (httpx.AsyncClient): The client to download through.
        url (str): The file's private download URL.
        bot_token (str): The bot token authorizing the download.
        expected_content_types (list[str]): The Content-Type values the
            file's format may legitimately arrive as.

    Returns:
        bytes: The file's raw content.

    Raises:
        SlackApiError: If the download fails for good, or keeps failing.
    """

    async def read() -> bytes:
        return await _read_slack_file(
            client=client,
            url=url,
            bot_token=bot_token,
            expected_content_types=expected_content_types,
        )

    for attempt in range(1, MAX_DOWNLOAD_ATTEMPTS):
        try:
            return await read()
        except _TransientDownloadError:
            delay = retry_delay_seconds(attempt)
            logger.warning(
                "Retrying a Slack file download in %ss (attempt %s of %s, url: %s)",
                delay,
                attempt + 1,
                MAX_DOWNLOAD_ATTEMPTS,
                url,
                exc_info=True,
            )
            await asyncio.sleep(delay)
    return await read()


async def _read_slack_file(
    *,
    client: httpx.AsyncClient,
    url: str,
    bot_token: str,
    expected_content_types: list[str],
) -> bytes:
    try:
        async with asyncio.timeout(_DOWNLOAD_TOTAL_SECONDS):
            response = await client.get(
                url, headers={"Authorization": f"Bearer {bot_token}"}
            )
    except (httpx.TransportError, TimeoutError) as error:
        # The connection never carried a response to judge, which is the
        # kind of failure that most often clears on its own.
        message = f"Request to {url} failed: {error}"
        raise _TransientDownloadError(message, None) from error
    if response.status_code != 200:
        message = f"Request to {url} failed with status code {response.status_code}"
        if is_retryable_status(response.status_code):
            raise _TransientDownloadError(message, response)
        raise SlackApiError(message, response)
    content_type = response.headers.get("Content-Type", "")
    if content_type.startswith("text/html"):
        raise SlackApiError(
            f"You don't have the permission to download this file: {url}", response
        )
    # Slack may append parameters (e.g. "; charset=utf-8") to text types.
    mime_type = content_type.split(";")[0].strip()
    if mime_type not in expected_content_types:
        raise SlackApiError(
            f"The responded content-type is not expected: {content_type}", response
        )
    return response.content
