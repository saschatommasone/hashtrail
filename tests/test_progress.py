"""Tests for what the progress bars show."""

from hashtrail.scan.progress import BYTES_PER_FILE_OPENED, ScanProgress


def test_looking_at_folders_compares_with_the_last_scan():
    assert ScanProgress(files_seen=10).fraction is None  # a first scan: nobody knows how many there are
    progress = ScanProgress(files_seen=250, files_expected=1000)
    assert progress.fraction == 0.25
    assert (progress.step, progress.details) == ("Looking for changes", "250 files seen")
    assert ScanProgress(files_seen=1200, files_expected=1000).fraction == 1.0  # there are new files


def test_reading_shows_speed_and_time_left():
    progress = ScanProgress(
        is_reading=True, files_to_read=2, bytes_to_read=4_000_000_000, bytes_read=1_000_000_000, seconds_reading=10
    )
    assert round(progress.fraction, 2) == 0.25
    assert progress.details == "1.0 GB of 4.0 GB, 100.0 MB/s, about 30 seconds left"


def test_no_estimate_in_the_first_moments():
    progress = ScanProgress(is_reading=True, files_to_read=2, bytes_to_read=1000, bytes_read=500, seconds_reading=0.5)
    assert progress.seconds_left is None
    assert progress.details == "500 B of 1.0 KB"


def test_many_small_files_count_too():
    # All bytes are read already, but one of the two files is still to come (it is empty).
    progress = ScanProgress(is_reading=True, files_to_read=2, files_read=1, seconds_reading=3)
    assert progress.fraction == 0.5
    assert round(progress.seconds_left) == 3
    assert BYTES_PER_FILE_OPENED > 0
    assert ScanProgress(is_reading=True).fraction == 1.0  # nothing to read at all
