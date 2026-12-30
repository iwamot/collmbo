from itertools import product

from app.s3_logic import FileCachePlace, file_cache_place


def test_files_are_kept_only_with_a_bucket_and_a_workspace():
    for bucket, team_id in product([None, "b1", "b2"], [None, "T1", "T2"]):
        place = file_cache_place(bucket, team_id)
        if bucket is None or team_id is None:
            assert place is None
        else:
            assert place == FileCachePlace(bucket=bucket, team_id=team_id)
