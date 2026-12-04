"""I/O for the copies of Slack files kept in FILE_BUCKET.

The cache itself is cobito's `S3FileCache`; this module gives it Collmbo's S3
client and the reply's workspace.
"""

from __future__ import annotations

from functools import cache

import boto3
from cobito import S3FileCache

from app.env import FILE_BUCKET


@cache
def _client():
    return boto3.client("s3")


def open_file_cache(team_id: str | None) -> S3FileCache | None:
    """
    Use FILE_BUCKET for a reply's files, when it is set.

    Args:
        team_id (str | None): The workspace, which every key starts with;
            without one, files are downloaded each time.

    Returns:
        S3FileCache | None: The cache, or None to download each time.
    """
    if FILE_BUCKET is None or team_id is None:
        return None
    return S3FileCache(_client(), bucket=FILE_BUCKET, team_id=team_id)
