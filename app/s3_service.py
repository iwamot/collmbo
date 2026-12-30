"""
What is kept in S3.
"""

from functools import cache

import boto3
from cobito import S3Client, S3FileCache

from app.env import FILE_BUCKET


@cache
def get_s3_client() -> S3Client:
    """Get the S3 client, one for the whole process."""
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
    return S3FileCache(get_s3_client(), bucket=FILE_BUCKET, team_id=team_id)
