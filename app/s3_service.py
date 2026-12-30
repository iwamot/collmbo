"""
What is kept in S3.
"""

from contextlib import AbstractAsyncContextManager, nullcontext
from functools import cache

import boto3
from cobito import S3Client, S3FileCache, s3_file_cache

from app.env import FILE_BUCKET
from app.s3_logic import file_cache_place


@cache
def get_s3_client() -> S3Client:
    """Get the S3 client, one for the whole process."""
    return boto3.client("s3")


def open_file_cache(
    team_id: str | None,
) -> AbstractAsyncContextManager[S3FileCache | None]:
    """
    Use FILE_BUCKET for a reply's files, when it is set.

    Args:
        team_id (str | None): The workspace, which every key starts with;
            without one, files are downloaded each time.

    Returns:
        AbstractAsyncContextManager[S3FileCache | None]: Gives the cache, or
            None to download each time.
    """
    place = file_cache_place(FILE_BUCKET, team_id)
    if place is None:
        return nullcontext()
    return s3_file_cache(get_s3_client(), bucket=place.bucket, team_id=place.team_id)
