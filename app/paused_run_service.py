"""
Where a reply that waits for someone's answer is kept.

It is kept in the metadata of the message that asks, and in PAUSED_RUN_BUCKET
when it does not fit.
"""

import logging

from cobito import S3PausedRuns

from app.elicitation_logic import Paused, PausedCall
from app.env import PAUSED_RUN_BUCKET
from app.paused_run_logic import (
    KeepInBucket,
    PausedRun,
    RunInBucket,
    UnreadableRunError,
    build_question,
    find_run,
    metadata_pointing_to,
    place_to_keep,
    read_run,
)
from app.s3_service import get_s3_client

logger = logging.getLogger(__name__)


async def keep_paused_run(run: dict) -> dict | None:
    """
    Keep a paused reply, in the metadata or the bucket.

    Args:
        run (dict): The paused reply, as JSON.

    Returns:
        dict | None: The metadata for the asking message, or None when the
            reply does not fit and there is no bucket to keep it in.
    """
    place = place_to_keep(run, bucket=PAUSED_RUN_BUCKET)
    if place is None:
        logger.warning(
            "A paused reply does not fit the message's metadata, and "
            "PAUSED_RUN_BUCKET is not set, so nobody is asked"
        )
        return None
    if not isinstance(place, KeepInBucket):
        return place
    key = await S3PausedRuns(get_s3_client(), bucket=place.bucket).store(run)
    return metadata_pointing_to(key)


async def pause_run(call: PausedCall, run: dict) -> Paused | None:
    """
    Keep a reply that stopped for someone's answer, and give what asks for it.

    Args:
        call (PausedCall): The call the reply stopped at.
        run (dict): The paused reply, as JSON.

    Returns:
        Paused | None: The message that asks, or None when the reply could not
            be kept, so that nobody is to be asked.
    """
    metadata = await keep_paused_run(run)
    if metadata is None:
        return None
    return build_question(call, metadata=metadata)


async def load_paused_run(payload: dict) -> PausedRun:
    """
    Read back a paused reply.

    Args:
        payload (dict): What the asking message's metadata keeps.

    Returns:
        PausedRun: The paused reply.

    Raises:
        ValueError: If it cannot be read.
    """
    run = find_run(payload, bucket=PAUSED_RUN_BUCKET)
    if isinstance(run, RunInBucket):
        runs = S3PausedRuns(get_s3_client(), bucket=run.bucket)
        run = read_run(await runs.load(run.key))
    if isinstance(run, UnreadableRunError):
        raise run
    return run
