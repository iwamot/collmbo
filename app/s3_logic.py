"""
Pure logic for what is kept in S3.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class FileCachePlace:
    """Where the copies of a workspace's files are kept."""

    bucket: str
    team_id: str


def file_cache_place(bucket: str | None, team_id: str | None) -> FileCachePlace | None:
    """
    Say where the copies of a reply's files are kept, if they are.

    Args:
        bucket (str | None): FILE_BUCKET, when it is set.
        team_id (str | None): The workspace, which every key starts with.

    Returns:
        FileCachePlace | None: The place; None when files are to be
            downloaded each time.
    """
    if bucket is None or team_id is None:
        return None
    return FileCachePlace(bucket, team_id)
