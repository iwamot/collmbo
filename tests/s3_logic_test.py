import pytest

from app.s3_logic import FileCachePlace, file_cache_place


@pytest.mark.parametrize(
    ("bucket", "team_id", "expected"),
    [
        ("b1", "T1", FileCachePlace(bucket="b1", team_id="T1")),
        ("b1", None, None),
        (None, "T1", None),
        (None, None, None),
    ],
)
def test_file_cache_place(
    bucket: str | None, team_id: str | None, expected: FileCachePlace | None
):
    assert file_cache_place(bucket, team_id) == expected
