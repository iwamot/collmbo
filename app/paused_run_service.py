"""I/O for keeping a reply that waits for someone's answer.

The reply is kept in the metadata of the message that asks, and in
PAUSED_RUN_BUCKET, through cobito's `S3PausedRuns`, when it does not fit.
"""

from __future__ import annotations

import logging
from functools import cache
from typing import cast

import boto3
from cobito import METADATA_MAX_BYTES, S3PausedRuns, metadata_bytes

from app.elicitation_logic import paused_metadata
from app.env import PAUSED_RUN_BUCKET

logger = logging.getLogger(__name__)


@cache
def _paused_runs() -> S3PausedRuns:
    return S3PausedRuns(boto3.client("s3"), bucket=str(PAUSED_RUN_BUCKET))


async def keep_paused_run(run: dict) -> dict | None:
    """
    Keep a paused reply, in the metadata or the bucket.

    Args:
        run (dict): The paused reply, as JSON.

    Returns:
        dict | None: The metadata for the asking message, or None when the
            reply does not fit and there is no bucket to keep it in.
    """
    metadata = paused_metadata({"run": run})
    if metadata_bytes(metadata) <= METADATA_MAX_BYTES:
        return metadata
    if PAUSED_RUN_BUCKET is None:
        logger.warning(
            "A paused reply does not fit the message's metadata, and "
            "PAUSED_RUN_BUCKET is not set, so nobody is asked"
        )
        return None
    key = await _paused_runs().store(run)
    return paused_metadata({"run_key": key})


async def load_paused_run(payload: dict) -> dict:
    """
    Read back a paused reply.

    Args:
        payload (dict): What the asking message's metadata keeps.

    Returns:
        dict: The paused reply.
    """
    if "run" in payload:
        return payload["run"]
    return cast("dict", await _paused_runs().load(payload["run_key"]))
