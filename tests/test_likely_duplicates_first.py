"""Tests of the order in which a scan reads files: those that may be duplicates come first."""

import random
from pathlib import Path

import pytest

from hashtrail.analysis.duplicates import find_duplicates
from hashtrail.scan.hashing import read_and_hash
from hashtrail.scan.progress import ScanProgress
from hashtrail.scan.results import ScanCancelled

from helpers import catalog_state, disk_state, scan_tree, write_files


@pytest.fixture
def files_read(monkeypatch) -> list[str]:
    """The names of the files, in the order in which they are read (one after the other: jobs=1)."""
    names: list[str] = []
    monkeypatch.setattr("hashtrail.scan.hashing.read_and_hash", lambda path, count: names.append(path.name) or read_and_hash(path, count))
    return names


def test_files_with_a_common_size_come_first(db, tmp_path, files_read):
    write_files(tmp_path / "nas", {"a": "x", "b": "22", "c": "333", "d/e": "xx", "d/f": "55555", "d/g": "333"})
    scan_tree(db, tmp_path / "nas", "nas", jobs=1)
    assert files_read == ["b", "c", "e", "g", "a", "f"]  # else, folder by folder
    files_read.clear()
    write_files(tmp_path / "usb", {"1": "4444", "2": "y", "3": "666666", "empty": ""})  # one has the size of a file on the other disk
    scan_tree(db, tmp_path / "usb", "usb", jobs=1)
    assert files_read == ["2", "1", "3", "empty"] or files_read == ["2", "empty", "1", "3"]


def test_order_does_not_matter_if_all_are_of_one_kind(db, tmp_path, files_read):
    steps = []
    write_files(tmp_path / "nas", {"a": "1", "b": "22", "c": "333"})
    scan_tree(db, tmp_path / "nas", "nas", jobs=1, on_progress=lambda progress: steps.append(progress.are_duplicates_read))
    assert files_read == ["a", "b", "c"] and set(steps) <= {None}
    files_read.clear()
    scan_tree(db, tmp_path / "nas", "nas", jobs=1, verify=True)
    assert files_read == ["a", "b", "c"]


def test_all_duplicates_are_known_before_the_others_are_read(db, tmp_path):
    write_files(tmp_path / "nas", {"1": "same", "2": "same", "3": "a long one", "4": "another long one"})
    known = []

    def note(progress: ScanProgress) -> None:
        if progress.are_duplicates_read and not known:
            known.append((progress.files_read, [len(group.locations) for group in find_duplicates(db)], progress.step))
            raise ScanCancelled("Enough.")

    with pytest.raises(ScanCancelled):
        scan_tree(db, tmp_path / "nas", "nas", on_progress=note)
    assert known == [(2, [2], "Reading the rest, files of a size that no other file has")]
    result = scan_tree(db, tmp_path / "nas", "nas")  # it goes on from there
    assert (result.stats.added, result.stats.files_hashed, result.stats.unchanged) == (2, 2, 2)


@pytest.mark.parametrize("seed", range(20))
def test_result_is_the_same_in_any_order(db, tmp_path, seed):
    """Also if the scan is stopped in between, with files that were moved, and with hard links."""
    rng = random.Random(seed)
    folder: Path = tmp_path / "data"
    for step in range(4):
        write_files(folder, {f"{rng.choice(['', 'x/', 'y/'])}{rng.randrange(25)}": "z" * rng.randrange(12) for _ in range(12)})
        files = sorted(path for path in folder.rglob("*") if path.is_file())
        moved = rng.choice(files)
        moved.rename(folder / f"moved {step}")
        if rng.random() < 0.5:
            (folder / f"link {step}").hardlink_to(rng.choice([path for path in files if path != moved]))
        left = iter(range(rng.choice([3, 12, 10_000])))
        try:
            scan_tree(db, folder, "data", allow_mass_removal=True, should_stop=lambda: next(left, None) is None)
        except ScanCancelled:
            pass
    scan_tree(db, folder, "data", allow_mass_removal=True)
    assert catalog_state(db, "data") == disk_state(folder)
