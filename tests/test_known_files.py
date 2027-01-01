"""Tests for recognising files that were moved or renamed (scan/known_files.py).

Above all, for not mixing them up: FAT, ext4 and ZFS give the inode number of a deleted file to a new
one. The Mac's own disks (APFS) never do that, so it is simulated here.
"""

import os
import shutil
from pathlib import Path

import pytest

from hashtrail.analysis.coverage import check_coverage
from hashtrail.catalog.roots import require_root, set_root_schedule
from hashtrail.scan.results import MassRemovalRefused

from helpers import (
    FIXED_MTIME,
    catalog_state,
    copy_folder,
    disk_state,
    give_own_times,
    let_days_pass,
    scan_tree,
    set_mtime,
    sha256,
    simulate_inodes,
    write_files,
)

# Uncompressed photos of a burst: all of the same size, and taken in the same second.
BURST = {f"DSC_{number}.NEF": f"raw photo {number}" for number in range(1, 6)}


@pytest.fixture
def given_numbers(monkeypatch) -> dict[int, int]:
    """{real inode: the number that the disk is said to have given to the file}. The others keep theirs."""
    numbers: dict[int, int] = {}
    simulate_inodes(monkeypatch, lambda inode: numbers.get(inode, inode))
    return numbers


def inode(path: Path) -> int:
    return path.stat().st_ino


# --- a number was given to another file --------------------------------------------------------


@pytest.mark.parametrize("new_place", ["burst", "burst (restored)"])
def test_files_that_were_restored_from_a_backup_are_not_mixed_up(db, tmp_path, given_numbers, new_place):
    nas = tmp_path / "nas"
    write_files(nas, {f"burst/{name}": photo for name, photo in BURST.items()})
    write_files(nas, {f"{number}.txt": f"text {number}" for number in range(20)})
    copy_folder(nas / "burst", tmp_path / "backup")
    scan_tree(db, nas)

    numbers = [inode(nas / "burst" / name) for name in BURST]
    shutil.rmtree(nas / "burst")
    copy_folder(tmp_path / "backup", nas / new_place)
    for name, number in zip(BURST, reversed(numbers)):  # the same numbers again, but in another order
        given_numbers[inode(nas / new_place / name)] = number
    scan_tree(db, nas)
    assert catalog_state(db, "test") == disk_state(nas)


def test_file_with_the_number_of_a_deleted_one_is_not_taken_for_it(db, tmp_path, given_numbers):
    """On second thought, another photo of the burst was better. The first one is still on a USB disk."""
    nas, best = tmp_path / "nas", tmp_path / "nas/best"
    write_files(best, {"DSC_1.NEF": BURST["DSC_1.NEF"]})
    write_files(tmp_path / "usb", {"DSC_1.NEF": BURST["DSC_1.NEF"]})
    scan_tree(db, nas)
    scan_tree(db, tmp_path / "usb", "usb")

    number = inode(best / "DSC_1.NEF")
    (best / "DSC_1.NEF").unlink()
    write_files(best, {"DSC_2.NEF": BURST["DSC_2.NEF"]})
    given_numbers[inode(best / "DSC_2.NEF")] = number
    scan_tree(db, nas)
    assert catalog_state(db, "test") == disk_state(nas)
    assert not check_coverage(db, require_root(db, "test"), "best").is_covered  # it's the only one


@pytest.mark.parametrize("verify", [False, True])
def test_copies_that_a_program_rewrote_are_not_mixed_up(db, tmp_path, given_numbers, verify):
    """It keeps size and time (like exiftool -P), and the second copy gets the number that the first one had."""
    folder = tmp_path / "photos"
    write_files(folder, {"a.jpg": "photo", "backup/a.jpg": "photo"} | {f"{number}.txt": f"text {number}" for number in range(9)})
    give_own_times(folder)
    shutil.copystat(folder / "a.jpg", folder / "backup/a.jpg")
    scan_tree(db, folder)

    number = inode(folder / "a.jpg")
    for photo in ("a.jpg", "backup/a.jpg"):
        (folder / "new file").write_text("PHOTO" if photo == "a.jpg" else "Photo")
        shutil.copystat(folder / photo, folder / "new file")
        (folder / "new file").rename(folder / photo)
    given_numbers[inode(folder / "backup/a.jpg")] = number
    (folder / "backup/a.jpg").rename(folder / "backup/b.jpg")
    result = scan_tree(db, folder, verify=verify)
    assert catalog_state(db, "test") == disk_state(folder)
    assert [change.path for change in result.silent_changes] == (["a.jpg"] if verify else [])


@pytest.mark.parametrize("verify", [False, True])
def test_copy_of_a_rewritten_file_is_not_taken_for_the_former_file(db, tmp_path, given_numbers, verify):
    """A program rewrites a file and keeps size and time. A copy of it gets the number that is free now."""
    folder = tmp_path / "photos"
    write_files(folder, {"a.jpg": "photo"} | {f"{number}.txt": f"text {number}" for number in range(9)})
    give_own_times(folder)
    scan_tree(db, folder)

    number = inode(folder / "a.jpg")
    (folder / "new.jpg").write_text("PHOTO")
    shutil.copystat(folder / "a.jpg", folder / "new.jpg")
    (folder / "a.jpg").unlink()
    shutil.copy2(folder / "new.jpg", folder / "copy.jpg")
    given_numbers[inode(folder / "copy.jpg")] = number
    result = scan_tree(db, folder, verify=verify)
    assert catalog_state(db, "test") == disk_state(folder)
    assert result.silent_changes == ()


def test_time_that_many_files_have_is_no_evidence(db, tmp_path, given_numbers):
    """Some programs give all files that they unpack the same time, and a new version often has the same size."""
    folder = tmp_path / "node_modules"
    write_files(folder, {f"package{number}/package.json": f"package {number}" * number for number in range(1, 12)})
    write_files(folder, {"left-pad/package.json": '{"version": "1.2.3"}'})
    scan_tree(db, folder)

    number = inode(folder / "left-pad/package.json")
    shutil.rmtree(folder / "left-pad")
    write_files(folder, {"right-pad/package.json": '{"version": "1.2.4"}'})
    given_numbers[inode(folder / "right-pad/package.json")] = number
    scan_tree(db, folder)
    assert catalog_state(db, "test") == disk_state(folder)


@pytest.mark.parametrize(("count", "is_automatic"), [(5, True), (300, False)])
def test_other_disk_is_noticed_although_its_files_have_the_same_numbers(db, tmp_path, monkeypatch, count, is_automatic):
    """Both are called "NO NAME", and the files on both have the same size and time. That doesn't mean that they were only renamed."""
    numbers: dict[int, int] = {}
    simulate_inodes(monkeypatch, lambda inode: numbers.setdefault(inode, len(numbers) + 1))  # each disk begins with 1
    stick = tmp_path / "NO NAME"
    write_files(stick, {f"old {number:03}.txt": f"old {number:03}" for number in range(count)})
    scan_tree(db, stick, "stick")
    before = catalog_state(db, "stick")
    set_root_schedule(db, require_root(db, "stick"), "day")
    let_days_pass(db, 1)
    shutil.rmtree(stick)
    numbers.clear()
    write_files(stick, {f"new {number:03}.txt": f"new {number:03}" for number in range(count)})
    with pytest.raises(MassRemovalRefused, match=f"{count} of {count} files are missing"):
        scan_tree(db, stick, "stick", is_automatic=is_automatic)
    assert catalog_state(db, "stick") == before


# --- moved and renamed files -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("second_of", "new_place"),
    [
        (lambda number: number, "photos/Norway {}.jpg"),
        (lambda number: number if number > 120 else number // 4, "photos/Norway {}.jpg"),
        (lambda number: 0, "Norway/{}.jpg"),
    ],
    ids=["new names", "new names, and some were taken in the same second", "new folder for files of the same time"],
)
def test_renaming_many_files_is_no_reason_to_worry(db, tmp_path, second_of, new_place):
    """Also if they have to be read, because number, size and time don't say for sure which file is which."""
    data = tmp_path / "data"
    write_files(data, {f"photos/{number}.jpg": f"photo {number:03}" for number in range(300)})
    for number in range(300):
        set_mtime(data / f"photos/{number}.jpg", FIXED_MTIME + second_of(number))
    scan_tree(db, data)
    (data / "Norway").mkdir()
    for number in range(300):
        (data / f"photos/{number}.jpg").rename(data / new_place.format(number))
    scan_tree(db, data)
    assert catalog_state(db, "test") == disk_state(data)


def test_files_with_exact_times_are_recognised_under_any_name(db, tmp_path):
    write_files(tmp_path / "tree", {"a.txt": "a", "b.txt": "b", "old/c.txt": "c"})
    give_own_times(tmp_path / "tree")
    scan_tree(db, tmp_path / "tree")
    (tmp_path / "tree/a.txt").rename(tmp_path / "tree/renamed.txt")
    (tmp_path / "tree/old").rename(tmp_path / "tree/new")
    stats = scan_tree(db, tmp_path / "tree").stats
    assert (stats.moved, stats.files_hashed, stats.hashes_reused) == (2, 0, 2)
    assert catalog_state(db, "test") == disk_state(tmp_path / "tree")


def test_files_with_rounded_times_are_recognised_by_their_name(db, tmp_path):
    """Photos have the time of the camera, in seconds. Often they have companions, taken in the same second."""
    folder = tmp_path / "photos"
    for number in range(30):
        write_files(folder / "2019", {f"IMG_{number}.HEIC": f"photo {number}", f"IMG_{number}.MOV": f"video no. {number}"})
        for suffix in ("HEIC", "MOV"):
            set_mtime(folder / f"2019/IMG_{number}.{suffix}", FIXED_MTIME + number)
    scan_tree(db, folder)

    (folder / "2019").rename(folder / "2019 Italy")
    stats = scan_tree(db, folder).stats
    assert (stats.moved, stats.files_hashed) == (60, 0)
    (folder / "2019 Italy/IMG_7.HEIC").rename(folder / "best.HEIC")  # a new name: it is read, to be sure
    stats = scan_tree(db, folder).stats
    assert (stats.moved, stats.files_hashed) == (1, 1)
    assert catalog_state(db, "test") == disk_state(folder)


def test_file_that_is_still_there_makes_its_other_names_certain(db, tmp_path):
    """Backups like rsnapshot's: every day gets a folder of its own, with hard links to the files of the day before."""
    backups = tmp_path / "backups"
    write_files(backups / "monday", BURST)
    scan_tree(db, backups)
    (backups / "tuesday").mkdir()
    for name in BURST:
        os.link(backups / "monday" / name, backups / "tuesday" / name)
    stats = scan_tree(db, backups).stats
    assert (stats.added, stats.unchanged, stats.files_hashed, stats.hashes_reused) == (5, 5, 0, 5)
    assert catalog_state(db, "test") == disk_state(backups)

    # Without Monday's files, it isn't certain anymore.
    (backups / "tuesday").rename(backups / "archive")
    shutil.rmtree(backups / "monday")
    stats = scan_tree(db, backups).stats
    assert (stats.added, stats.files_hashed) == (5, 5)
    assert catalog_state(db, "test") == disk_state(backups)


def test_verify_finds_damage_in_moved_files(db, tmp_path):
    folder = tmp_path / "tree"
    write_files(folder, {"old/a.txt": "alpha", "old/b.txt": "bravo", "c.txt": "charlie"})
    give_own_times(folder)
    scan_tree(db, folder)
    (folder / "old").rename(folder / "new")
    details = (folder / "new/a.txt").stat()
    (folder / "new/a.txt").write_text("ALPHA")
    os.utime(folder / "new/a.txt", ns=(details.st_atime_ns, details.st_mtime_ns))

    result = scan_tree(db, folder, verify=True)
    [change] = result.silent_changes
    assert (change.path, change.old_sha256, change.new_sha256) == ("new/a.txt", sha256("alpha"), sha256("ALPHA"))
    assert (result.stats.added, result.stats.moved, result.stats.files_hashed) == (2, 1, 3)
    assert catalog_state(db, "test") == disk_state(folder)
