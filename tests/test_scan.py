"""Tests for scanning folders on disk and recording what changed."""

import os
import shutil
import sqlite3
import threading
import unicodedata
from concurrent.futures import Future
from dataclasses import replace
from types import SimpleNamespace

import pytest

from hashtrail.analysis.duplicates import find_duplicates
from hashtrail.catalog.database import open_catalog
from hashtrail.catalog.roots import list_roots, require_root
from hashtrail.catalog.scans import ABORTED, list_scans
from hashtrail.catalog.unreadable import UnreadablePath, hints_for, list_unreadable
from hashtrail.errors import HashtrailError
from hashtrail.remote import helper
from hashtrail.remote.helper import InodeNumbers, names_in
from hashtrail.scan import hashing, recorder
from hashtrail.scan.excludes import ExcludeRules
from hashtrail.scan.hashing import HashOutcome, read_and_hash
from hashtrail.scan.listing import FolderListing
from hashtrail.scan.recorder import record_snapshot
from hashtrail.scan.results import DifferentFolder, FolderDisappeared, FolderIsGone, MassRemovalRefused, ScanCancelled
from hashtrail.scan.scanner import scan_address
from hashtrail.scan.targets import FolderNotFound, resolve_scan_target
from hashtrail.scan.walker import walk_folders

from helpers import (
    FIXED_MTIME,
    OddStat,
    cannot_open,
    catalog_state,
    copy_folder,
    give_own_times,
    scan_tree,
    set_mtime,
    sha256,
    unplug,
    version_count,
    write_files,
)


@pytest.fixture
def tree(tmp_path):
    """A small folder tree to scan."""
    folder = tmp_path / "tree"
    write_files(
        folder,
        {
            "a.txt": "alpha",
            "photos/b.jpg": "bravo",
            "photos/2024/c.jpg": "charlie",
            "photos/.DS_Store": "skipped by default",
        },
    )
    return folder.resolve()


def test_first_scan_records_every_file(db, tree):
    stats = scan_tree(db, tree).stats
    assert (stats.added, stats.files_hashed) == (3, 3)
    assert catalog_state(db, "test") == {
        "a.txt": sha256("alpha"),
        "photos/b.jpg": sha256("bravo"),
        "photos/2024/c.jpg": sha256("charlie"),
    }


def test_rescan_without_changes_reads_and_writes_nothing(db, tree):
    scan_tree(db, tree)
    stats = scan_tree(db, tree).stats
    assert (stats.unchanged, stats.files_hashed, stats.added, stats.modified, stats.removed) == (3, 0, 0, 0, 0)
    assert version_count(db) == 3


def test_rescan_stores_only_the_changes(db, tree):
    first = scan_tree(db, tree)
    (tree / "photos/b.jpg").write_text("bravo, edited")
    set_mtime(tree / "photos/b.jpg", 1_700_000_100)
    (tree / "a.txt").unlink()
    write_files(tree, {"new.txt": "delta"})

    stats = scan_tree(db, tree).stats
    assert (stats.added, stats.modified, stats.removed, stats.unchanged) == (1, 1, 1, 1)
    assert version_count(db) == 5  # 3 from the first scan, the new file, the edited version
    assert catalog_state(db, "test") == {
        "new.txt": sha256("delta"),
        "photos/b.jpg": sha256("bravo, edited"),
        "photos/2024/c.jpg": sha256("charlie"),
    }
    # How the tree looked after the first scan can still be read back.
    assert catalog_state(db, "test", after_scan=first.scan_id) == {
        "a.txt": sha256("alpha"),
        "photos/b.jpg": sha256("bravo"),
        "photos/2024/c.jpg": sha256("charlie"),
    }


def test_new_mtime_with_same_content_creates_no_version(db, tree):
    scan_tree(db, tree)
    set_mtime(tree / "a.txt", 1_700_000_500)
    stats = scan_tree(db, tree).stats
    assert (stats.touched, stats.files_hashed, stats.modified) == (1, 1, 0)
    assert version_count(db) == 3
    # The new mtime is remembered, so the next scan doesn't read the file again.
    assert scan_tree(db, tree).stats.files_hashed == 0


def test_moved_file_is_recognised_without_reading_it(db, tree):
    give_own_times(tree)
    scan_tree(db, tree)
    (tree / "photos/2024/c.jpg").rename(tree / "c-moved.jpg")
    stats = scan_tree(db, tree).stats
    assert (stats.added, stats.removed, stats.files_hashed, stats.hashes_reused) == (1, 1, 0, 1)
    assert catalog_state(db, "test")["c-moved.jpg"] == sha256("charlie")


def test_files_of_a_deleted_folder_are_removed(db, tree):
    scan_tree(db, tree)
    (tree / "photos/2024/c.jpg").unlink()
    (tree / "photos/2024").rmdir()
    assert scan_tree(db, tree).stats.removed == 1
    assert "photos/2024/c.jpg" not in catalog_state(db, "test")


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every folder")
def test_unreadable_folder_is_not_treated_as_deleted(db, tree):
    scan_tree(db, tree)
    photos = tree / "photos"
    photos.chmod(0)
    try:
        stats = scan_tree(db, tree).stats
    finally:
        photos.chmod(0o755)
    assert (stats.errors, stats.removed) == (1, 0)
    assert "photos/2024/c.jpg" in catalog_state(db, "test")


def test_mass_removal_is_refused_unless_allowed(db, tmp_path):
    folder = tmp_path / "many"
    write_files(folder, {f"file{number}.txt": f"content {number}" for number in range(120)})
    folder = folder.resolve()
    scan_tree(db, folder)
    for path in folder.iterdir():  # now it looks like a share that isn't mounted
        path.unlink()

    with pytest.raises(MassRemovalRefused):
        scan_tree(db, folder)
    assert list_scans(db)[-1]["status"] == ABORTED
    assert len(catalog_state(db, "test")) == 120  # nothing was removed

    assert scan_tree(db, folder, allow_mass_removal=True).stats.removed == 120
    assert catalog_state(db, "test") == {}


def test_subtree_scan_only_changes_that_part(db, tree):
    scan_tree(db, tree)
    (tree / "a.txt").unlink()
    (tree / "photos/b.jpg").unlink()

    assert scan_address(db, str(tree / "photos")).stats.removed == 1

    state = catalog_state(db, "test")
    assert "a.txt" in state  # outside the scanned part, so not looked at
    assert "photos/b.jpg" not in state


def test_moved_file_is_only_in_its_new_place_if_that_is_all_that_is_scanned(db, tree):
    """In both places, it would look like two copies, and somebody could delete the only one that there is."""
    give_own_times(tree)
    scan_tree(db, tree)
    (tree / "sub").mkdir()
    (tree / "a.txt").rename(tree / "sub/a.txt")
    (tree / "photos/2024/c.jpg").rename(tree / "photos/c.jpg")
    stats = scan_address(db, str(tree / "sub")).stats
    assert (stats.added, stats.moved, stats.removed, stats.files_hashed) == (1, 1, 1, 0)
    assert catalog_state(db, "test").keys() == {"sub/a.txt", "photos/b.jpg", "photos/2024/c.jpg"}  # nobody has looked at the photos
    assert catalog_state(db, "test", after_scan=1).keys() == {"a.txt", "photos/b.jpg", "photos/2024/c.jpg"}
    assert find_duplicates(db) == []


@pytest.mark.parametrize("why", ["hard link", "copy", "unreadable", "link to its new place", "link to its new folder", "odd name"])
def test_file_outside_of_the_scanned_part_stays_in_the_catalog_unless_it_is_certainly_gone(db, tree, why):
    give_own_times(tree)
    scan_tree(db, tree)
    (tree / "sub").mkdir()
    photos = tree / "photos"
    if why == "hard link":
        os.link(photos / "b.jpg", tree / "sub/b.jpg")
    elif why == "copy":
        shutil.copy2(photos / "b.jpg", tree / "sub/b.jpg")
    elif why == "unreadable":
        (photos / "b.jpg").rename(tree / "sub/b.jpg")
        photos.chmod(0)
    elif why.startswith("link"):  # scans don't follow links, so for them, nothing is there
        (photos / "b.jpg").rename(tree / "sub/b.jpg")
        if why == "link to its new place":
            (photos / "b.jpg").symlink_to(tree / "sub/b.jpg")
        else:
            shutil.rmtree(photos)
            photos.symlink_to(tree / "sub")
    else:  # a hard link whose name is written differently on the disks of Linux machines than in the catalog
        (photos / "b.jpg").rename(photos / unicodedata.normalize("NFD", "ü.jpg"))
        scan_tree(db, tree)
        os.link(photos / unicodedata.normalize("NFD", "ü.jpg"), tree / "sub/b.jpg")
    try:
        scan_address(db, str(tree / "sub"))
    finally:
        photos.chmod(0o755)
    is_gone = why.startswith("link") or (why == "unreadable" and os.geteuid() == 0)
    state = catalog_state(db, "test")
    assert "sub/b.jpg" in state and ("photos/b.jpg" not in state and "photos/ü.jpg" not in state) == is_gone


@pytest.mark.parametrize("folder_stays", [False, True])
@pytest.mark.parametrize("folders_read_before", [0, 1])
def test_no_file_is_gone_only_because_its_disk_was_unplugged(db, tree, tmp_path, monkeypatch, folders_read_before, folder_stays):
    """While a part of it is scanned. An empty folder can stay where the disk was."""
    give_own_times(tree)
    scan_tree(db, tree)
    (tree / "sub").mkdir()
    os.link(tree / "photos/b.jpg", tree / "sub/b.jpg")
    folders_read = []

    def read_until_unplugged(folder):
        if len(folders_read) == folders_read_before:
            tree.rename(tmp_path / "unplugged")
            if folder_stays:
                tree.mkdir()
        folders_read.append(folder)
        return names_in(folder)

    monkeypatch.setattr(helper, "names_in", read_until_unplugged)
    scan_address(db, str(tree / "sub"))
    assert len(folders_read) > folders_read_before
    assert {"photos/b.jpg", "sub/b.jpg"} <= catalog_state(db, "test").keys()


def test_folder_whose_name_has_an_upper_case_letter_now(db, tree):
    """On a Mac, its old path still leads to it. But it is only one folder."""
    give_own_times(tree)
    scan_tree(db, tree)
    (tree / "photos").rename(tree / "for a moment")
    (tree / "for a moment").rename(tree / "Photos")
    scan_address(db, str(tree / "Photos"))
    assert catalog_state(db, "test").keys() == {"a.txt", "Photos/b.jpg", "Photos/2024/c.jpg"}


def test_stopped_scan_leaves_no_moved_file_in_two_places(db, tmp_path):
    folder = tmp_path / "many"
    write_files(folder, {f"old/file{number}.txt": f"content {number}" for number in range(50)})
    scan_tree(db, folder)
    (folder / "old").rename(folder / "new")
    with pytest.raises(ScanCancelled):
        scan_tree(db, folder, should_stop=lambda: version_count(db) >= 70)
    state = catalog_state(db, "test")
    assert len(state) == 50 and len({name for name in state if name.startswith("new/")}) >= 20
    assert find_duplicates(db) == []
    last = list_scans(db)[-1]
    assert last["status"] == ABORTED and last["removed"] == last["moved"] == last["added"] >= 20


class FakeHasher:
    """Hashes files right away, and lets a test do something before each one."""

    bytes_read = 0

    def __init__(self, before_file=lambda file: None):
        self._before_file = before_file

    def submit(self, file) -> Future:
        self._before_file(file)
        future = Future()
        future.set_result(read_and_hash(file.disk_path))
        return future

    def close(self) -> None:
        pass


def record_with(db, tree, hasher=None, listings=None, **options):
    """Scan `tree` with another hasher, or record other listings of it."""
    root = resolve_scan_target(db, tree, "test").root
    listings = listings or walk_folders(tree, "", ExcludeRules())
    return record_snapshot(
        db, root, "", listings, kind="scan", source="test", hasher=hasher, find_gone=lambda paths: helper.find_gone(str(tree), paths), **options
    )


def test_interrupted_scan_keeps_its_work(db, tree):
    def interrupt_at_second_file(file):
        if file.name == "b.jpg":
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        record_with(db, tree, FakeHasher(interrupt_at_second_file))
    assert list_scans(db)[-1]["status"] == ABORTED
    assert catalog_state(db, "test") == {"a.txt": sha256("alpha")}

    # The next scan continues: a.txt is not read again.
    stats = scan_tree(db, tree).stats
    assert (stats.unchanged, stats.files_hashed) == (1, 2)


def test_scan_stops_when_asked_to(db, tree):
    with pytest.raises(ScanCancelled):
        scan_tree(db, tree, should_stop=lambda: True)
    assert list_scans(db)[-1]["status"] == ABORTED


def test_scan_stops_in_the_middle_of_a_big_file(db, tmp_path):
    with open(tmp_path / "big.bin", "wb") as stream:
        stream.truncate(5_000_000_000)  # takes no space on disk, but seconds to read
    reports = []
    with pytest.raises(ScanCancelled):
        scan_tree(db, tmp_path, on_progress=reports.append, should_stop=lambda: any(r.bytes_read for r in reports))
    assert reports[-1].current_file == "big.bin"
    assert reports[-1].bytes_read < reports[-1].bytes_to_read == 5_000_000_000


def test_catalog_is_not_locked_while_a_big_file_is_read(db, tree, tmp_path):
    slow_file: Future = Future()

    class SlowHasher(FakeHasher):
        def submit(self, file) -> Future:
            return slow_file if file.name == "b.jpg" else super().submit(file)

    def write_from_elsewhere():  # e.g. the GUI, while the command line scans
        other = open_catalog(tmp_path / "catalog.db")
        other.execute("PRAGMA busy_timeout = 5000")
        other.execute("UPDATE root SET name = 'renamed'")
        other.commit()
        other.close()
        slow_file.set_result(HashOutcome(sha256("bravo"), size=5, mtime_ns=1))

    writer = threading.Timer(0.3, write_from_elsewhere)
    writer.start()
    record_with(db, tree, SlowHasher())
    writer.join()
    assert catalog_state(db, "renamed").keys() == {"a.txt", "photos/b.jpg", "photos/2024/c.jpg"}


def test_progress_is_reported(db, tree, monkeypatch):
    monkeypatch.setattr(recorder, "REPORT_PROGRESS_EVERY_SECONDS", 0)
    reports = []
    scan_tree(db, tree, on_progress=reports.append)
    assert reports
    assert reports[-1].files_seen >= 1


def test_verify_reads_everything_and_finds_silent_changes(db, tree):
    scan_tree(db, tree)
    # Same length, and the old modification time put back: an ordinary scan can't notice.
    (tree / "a.txt").write_text("ALPHA")
    set_mtime(tree / "a.txt", FIXED_MTIME)
    assert scan_tree(db, tree).stats.modified == 0

    result = scan_tree(db, tree, verify=True)
    stats = result.stats
    assert (stats.files_hashed, stats.unchanged, stats.modified, stats.silent_changes) == (3, 2, 1, 1)
    [change] = result.silent_changes
    assert (change.path, change.old_sha256, change.new_sha256) == ("a.txt", sha256("alpha"), sha256("ALPHA"))
    assert catalog_state(db, "test")["a.txt"] == sha256("ALPHA")  # the catalog follows the disk
    assert list_scans(db)[-1]["kind"] == "verify"


def test_verify_of_an_unchanged_tree_writes_nothing(db, tree):
    scan_tree(db, tree)
    stats = scan_tree(db, tree, verify=True).stats
    assert (stats.files_hashed, stats.unchanged, stats.touched, stats.modified) == (3, 3, 0, 0)
    assert version_count(db) == 3


def test_hard_links_are_read_once(db, tmp_path):
    write_files(tmp_path / "tree", {"backup1/movie.mkv": "movie"})
    for copy in ("backup2", "backup3"):
        (tmp_path / "tree" / copy).mkdir()
        os.link(tmp_path / "tree/backup1/movie.mkv", tmp_path / "tree" / copy / "movie.mkv")

    stats = scan_tree(db, tmp_path / "tree").stats
    assert (stats.added, stats.files_hashed, stats.hashes_reused) == (3, 1, 2)
    assert set(catalog_state(db, "test").values()) == {sha256("movie")}
    # Also when everything is read again. A silent change is reported for each name.
    path = tmp_path / "tree/backup1/movie.mkv"
    path.write_text("MOVIE")
    set_mtime(path, FIXED_MTIME)
    stats = scan_tree(db, tmp_path / "tree", verify=True).stats
    assert (stats.files_hashed, stats.silent_changes) == (1, 3)


def test_moving_many_files_is_no_mass_removal(db, tmp_path):
    folder = tmp_path / "many"
    write_files(folder, {f"unsorted/file{number}.txt": f"content {number}" for number in range(120)})
    give_own_times(folder)
    scan_tree(db, folder)
    (folder / "unsorted").rename(folder / "sorted")
    stats = scan_tree(db, folder).stats  # nothing is missing, so nothing to be worried about
    assert (stats.added, stats.removed, stats.files_hashed) == (120, 120, 0)


def test_excluded_names_are_remembered_for_the_root(db, tmp_path):
    folder = tmp_path / "many"
    write_files(folder, {f"file{number}.tmp": f"content {number}" for number in range(120)} | {"a.txt": "a"})
    scan_tree(db, folder)
    # Files that are skipped from now on aren't suspicious, however many there are.
    assert scan_tree(db, folder, also_exclude=["*.tmp"]).stats.removed == 120
    assert scan_tree(db, folder).stats.added == 0  # later scans skip them too
    assert catalog_state(db, "test").keys() == {"a.txt"}


def test_hashtrails_own_files_are_skipped(db, tmp_path):
    write_files(tmp_path, {"a.txt": "a"})  # the catalog is in the same folder
    scan_tree(db, tmp_path)
    assert catalog_state(db, "test").keys() == {"a.txt"}


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_unreadable_files_are_reported_until_they_can_be_read(db, tree):
    (tree / "a.txt").chmod(0)
    result = scan_tree(db, tree)
    assert [(problem.path, problem.reason) for problem in result.unreadable] == [("a.txt", "Permission denied")]
    root = require_root(db, "test")
    assert [problem.path for problem in list_unreadable(db, root.id)] == ["a.txt"]
    scan_address(db, str(tree / "photos"))  # says nothing about a.txt
    assert [problem.path for problem in list_unreadable(db, root.id)] == ["a.txt"]

    (tree / "a.txt").chmod(0o644)
    assert scan_tree(db, tree).stats.added == 1
    assert list_unreadable(db, root.id) == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_file_that_a_verify_could_not_read_is_not_forgotten_by_the_next_scan(db, tree):
    """An ordinary scan doesn't read unchanged files. So it took the file for a good one again, and it counted as a copy of others."""
    scan_tree(db, tree)
    root = require_root(db, "test")
    (tree / "a.txt").chmod(0)  # stands for a disk that can't read this file anymore
    assert scan_tree(db, tree).unreadable == ()  # an ordinary scan can't notice that
    assert scan_tree(db, tree, verify=True).no_longer_readable == 1
    for _ in range(2):
        result = scan_tree(db, tree)
        assert [problem.path for problem in result.unreadable] == [problem.path for problem in list_unreadable(db, root.id)] == ["a.txt"]
        assert result.no_longer_readable == 0 and result.stats.files_hashed == 0  # that is no news, and nothing else is read
    # The paths change if the root is extended to the folder above.
    result = scan_tree(db, tree.parent, allow_relocation=True)
    assert [problem.path for problem in result.unreadable] == [problem.path for problem in list_unreadable(db, root.id)] == ["tree/a.txt"]

    (tree / "a.txt").chmod(0o644)
    result = scan_tree(db, tree.parent)
    assert (result.stats.files_hashed, result.stats.unchanged, result.silent_changes) == (1, 3, ())
    assert list_unreadable(db, root.id) == []
    assert scan_tree(db, tree.parent).stats.files_hashed == 0


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_file_that_cannot_be_read_is_not_forgotten_when_it_is_moved(db, tmp_path):
    """A scan recognises a moved file by its number, and doesn't read it. In its new place, it was a good one again."""
    write_files(tmp_path / "disk", {"old/a.txt": "a", "old/b.txt": "b", "new/c.txt": "c"})
    give_own_times(tmp_path / "disk")
    scan_tree(db, tmp_path / "disk", "disk")
    (tmp_path / "disk/old/a.txt").chmod(0)
    assert scan_tree(db, tmp_path / "disk", "disk", verify=True).no_longer_readable == 1
    (tmp_path / "disk/old").rename(tmp_path / "disk/renamed")
    result = scan_tree(db, tmp_path / "disk", "disk")
    assert [problem.path for problem in result.unreadable] == ["renamed/a.txt"] and result.stats.files_hashed == 0  # the other one wasn't read
    assert set(catalog_state(db, "disk")) == {"renamed/b.txt", "new/c.txt"}
    # Also if only the part is scanned that it was moved to.
    write_files(tmp_path / "disk", {"old/d.txt": "d"})
    set_mtime(tmp_path / "disk/old/d.txt", FIXED_MTIME + 12345)
    scan_tree(db, tmp_path / "disk", "disk")
    (tmp_path / "disk/old/d.txt").chmod(0)
    scan_tree(db, tmp_path / "disk", "disk", verify=True)
    (tmp_path / "disk/old/d.txt").rename(tmp_path / "disk/new/d.txt")
    assert [problem.path for problem in scan_tree(db, tmp_path / "disk/new", "disk").unreadable] == ["new/d.txt"]
    # Or if it was a good one before, and only the scan of that part has found out that it can't be read in its new place.
    set_mtime(tmp_path / "disk/new/c.txt", FIXED_MTIME + 54321)
    scan_tree(db, tmp_path / "disk", "disk", allow_mass_removal=True)
    (tmp_path / "disk/new/c.txt").chmod(0)
    (tmp_path / "disk/new/c.txt").rename(tmp_path / "disk/renamed/c.txt")
    assert "renamed/c.txt" in [problem.path for problem in scan_tree(db, tmp_path / "disk/renamed", "disk", verify=True).unreadable]
    assert "renamed/c.txt" in [problem.path for problem in scan_tree(db, tmp_path / "disk", "disk", allow_mass_removal=True).unreadable]


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every folder")
def test_scan_of_an_unreadable_folder_fails(db, tree):
    # E.g. macOS doesn't let the app read the folder: "0 files" would be misleading.
    tree.chmod(0)
    try:
        with pytest.raises(HashtrailError, match="Permission denied"):
            scan_tree(db, tree)
    finally:
        tree.chmod(0o755)


def test_file_that_is_deleted_during_the_scan_is_no_error(db, tree):
    def delete_first(file):
        if file.name == "b.jpg":
            (tree / "photos/b.jpg").unlink()

    stats = record_with(db, tree, FakeHasher(delete_first)).stats
    assert (stats.added, stats.errors) == (2, 0)


def test_file_that_is_saved_during_the_scan_is_recorded_as_it_was_read(db, tree):
    def save_again(file):
        if file.name == "b.jpg":
            write_files(tree, {"photos/b.jpg": "bravo, second edition"})
            set_mtime(tree / "photos/b.jpg", FIXED_MTIME + 5)

    record_with(db, tree, FakeHasher(save_again))
    assert catalog_state(db, "test")["photos/b.jpg"] == sha256("bravo, second edition")
    assert scan_tree(db, tree).stats.unchanged == 3  # size and time were recorded correctly


def test_file_that_changes_while_it_is_read_has_no_valid_hash(tmp_path):
    write_files(tmp_path, {"growing.log": "line 1"})

    def append(byte_count):
        with open(tmp_path / "growing.log", "a") as stream:
            stream.write("x" if stream.tell() < 100 else "")

    outcome = read_and_hash(tmp_path / "growing.log", on_chunk=append)
    assert (outcome.sha256, outcome.error) == (None, "changed while it was read")


def test_umlauts_are_recorded_the_same_way_however_the_disk_writes_them(db, tmp_path):
    folder = tmp_path / "tree"
    decomposed, composed = unicodedata.normalize("NFD", "Bücher/Öl.txt"), unicodedata.normalize("NFC", "Bücher/Öl.txt")
    write_files(folder, {decomposed: "oil"})
    scan_tree(db, folder)
    assert catalog_state(db, "test") == {composed: sha256("oil")}
    assert scan_tree(db, folder).stats.unchanged == 1


def test_root_stays_where_it_was_if_the_new_folder_is_the_wrong_one(db, tmp_path):
    write_files(tmp_path / "disk", {f"file{number}.txt": f"content {number}" for number in range(120)})
    write_files(tmp_path / "wrong", {"x.txt": "x"})
    (tmp_path / "wrong/file7.txt").mkdir(mode=0)
    scan_tree(db, tmp_path / "disk")
    with pytest.raises(DifferentFolder):
        scan_tree(db, tmp_path / "wrong", allow_relocation=True)
    root = require_root(db, "test")
    assert root.path == (tmp_path / "disk").resolve()
    assert list_unreadable(db, root.id) == []  # what can't be read in the wrong folder has nothing to do with the root

    (tmp_path / "disk").rename(tmp_path / "new place")
    assert scan_tree(db, tmp_path / "new place", allow_relocation=True).stats.unchanged == 120
    assert require_root(db, "test").path == (tmp_path / "new place").resolve()


def test_folder_that_stays_behind_when_a_root_moves_is_mentioned(db, tmp_path):
    """Then the new place is probably a copy of the folder, and the former one isn't in the catalog anymore."""
    write_files(tmp_path / "usb1/Photos", {f"{letter}.jpg": letter for letter in "abc"})
    copy_folder(tmp_path / "usb1/Photos", tmp_path / "usb2/Photos")
    scan_tree(db, tmp_path / "usb1/Photos")
    [note] = scan_tree(db, tmp_path / "usb2/Photos", allow_relocation=True).notes
    assert f"{(tmp_path / 'usb1/Photos').resolve()}, where test was before, is still there." in note
    assert scan_tree(db, tmp_path / "usb2/Photos").notes == ()
    # If it was moved, or extended, or if nothing is left there, there is nothing to mention.
    (tmp_path / "usb2/Photos").rename(tmp_path / "usb2/Pictures")
    assert scan_tree(db, tmp_path / "usb2/Pictures", allow_relocation=True).notes == ()
    assert scan_tree(db, tmp_path / "usb2", allow_relocation=True).notes == ()


def test_verify_recognises_moved_files_but_reads_them(db, tmp_path):
    folder = tmp_path / "many"
    write_files(folder, {f"old/file{number}.txt": f"content {number}" for number in range(120)})
    scan_tree(db, folder)
    (folder / "old").rename(folder / "new")
    stats = scan_tree(db, folder, verify=True).stats  # not refused as a mass removal
    assert (stats.moved, stats.files_hashed, stats.hashes_reused) == (120, 120, 0)


def test_moved_files_recorded_by_a_stopped_scan_are_no_mass_removal(db, tmp_path):
    folder = tmp_path / "many"
    write_files(folder, {f"old/file{number}.txt": f"content {number}" for number in range(200)})
    scan_tree(db, folder)
    (folder / "old").rename(folder / "new")
    with pytest.raises(ScanCancelled):
        scan_tree(db, folder, should_stop=lambda: version_count(db) >= 350)
    scan_tree(db, folder)
    assert catalog_state(db, "test").keys() == {f"new/file{number}.txt" for number in range(200)}


def test_folder_that_cannot_even_be_recognised_as_one_is_not_treated_as_deleted(db, tree):
    scan_tree(db, tree)
    [top, *_] = walk_folders(tree, "", ExcludeRules())
    listing = FolderListing("", top.files, unreadable={"photos": "Permission denied"})
    result = record_snapshot(db, require_root(db, "test"), "", [listing], kind="scan", source=str(tree))
    assert result.stats.removed == 0
    assert "photos/2024/c.jpg" in catalog_state(db, "test")


# --- odd disks -----------------------------------------------------------------------------


def pretend_disk_details(monkeypatch, **odd_details):
    """Let every file on the disk have these details."""
    real_scandir, real_fstat = os.scandir, os.fstat

    class OddEntry:
        def __init__(self, entry):
            self._entry = entry

        def stat(self, follow_symlinks=True):
            return OddStat(self._entry.stat(follow_symlinks=follow_symlinks), **odd_details)

        def __getattr__(self, name):
            return getattr(self._entry, name)

    class OddScandir:
        def __init__(self, folder):
            self._entries = real_scandir(folder)

        def __enter__(self):
            return map(OddEntry, self._entries)

        def __exit__(self, *exception_info):
            self._entries.close()

    monkeypatch.setattr("hashtrail.scan.walker.os.scandir", OddScandir)
    monkeypatch.setattr("hashtrail.scan.hashing.os.fstat", lambda file: OddStat(real_fstat(file), **odd_details))


@pytest.mark.parametrize(
    "details",
    [
        {"st_ino": 2**64 - 5},  # exFAT disks and network shares use all 64 bits; SQLite has 63 and a sign
        {"st_mtime_ns": -11_644_473_600 * 10**9},  # 1601, the zero of Windows
        {"st_mtime_ns": 17_179_869_184 * 10**9},  # the year 2514
    ],
)
def test_numbers_that_are_too_big_for_the_catalog_are_no_problem(db, tree, monkeypatch, details):
    pretend_disk_details(monkeypatch, **details)
    assert scan_tree(db, tree).stats.added == 3
    assert scan_tree(db, tree).stats.unchanged == 3  # recognised again


def test_file_that_ends_too_early_has_no_valid_hash(tmp_path, monkeypatch):
    # E.g. a disk that is failing: it says 100 bytes, but only gives 5.
    write_files(tmp_path, {"a.bin": "alpha"})
    real_fstat = os.fstat
    monkeypatch.setattr(hashing.os, "fstat", lambda file: OddStat(real_fstat(file), st_size=100))
    outcome = read_and_hash(tmp_path / "a.bin")
    assert (outcome.sha256, outcome.error) == (None, "only 5 of its 100 bytes could be read")


def test_files_on_another_disk_below_the_root_are_never_taken_for_the_same_file(db, tmp_path):
    # Every disk counts its inodes on its own. A clone even has the same number for each file.
    numbers = InodeNumbers(str(tmp_path))
    here = SimpleNamespace(st_dev=os.stat(tmp_path).st_dev, st_ino=7)
    clone = SimpleNamespace(st_dev=-1, st_ino=7)
    assert numbers.unique(here, str(tmp_path / "photos")) == 7  # on the root's own disk, they stay as they are
    assert numbers.unique(clone, str(tmp_path / "usb")) not in (7, numbers.unique(SimpleNamespace(st_dev=-2, st_ino=7), str(tmp_path / "usb2")))
    # Always the same number for the same file: also in another scan, and for hard links in other folders.
    assert InodeNumbers(str(tmp_path)).unique(clone, str(tmp_path / "usb")) == numbers.unique(clone, str(tmp_path / "usb/sub"))


# --- changes during a scan, and scans that don't get to their end ----------------------------


def test_hard_link_that_is_replaced_during_the_scan_says_nothing_about_the_other_names(db, tmp_path):
    write_files(tmp_path / "tree", {"a.txt": "original"})
    os.link(tmp_path / "tree/a.txt", tmp_path / "tree/b.txt")

    def replace_a(file):
        if file.name == "a.txt":  # like an editor: it writes a new file, and gives it the old name
            write_files(tmp_path, {"new.txt": "something new"})
            (tmp_path / "new.txt").rename(tmp_path / "tree/a.txt")

    record_with(db, tmp_path / "tree", FakeHasher(replace_a))
    assert catalog_state(db, "test") == {"a.txt": sha256("something new"), "b.txt": sha256("original")}


def test_empty_folder_looks_like_a_disk_that_is_not_mounted(db, tmp_path):
    # Fewer files than for an ordinary mass removal, but not a single one is left.
    write_files(tmp_path / "usb", {"a.txt": "alpha", "b.txt": "bravo"})
    scan_tree(db, tmp_path / "usb")
    for path in (tmp_path / "usb").iterdir():
        path.unlink()
    with pytest.raises(MassRemovalRefused, match="2 of 2 files are missing"):
        scan_tree(db, tmp_path / "usb")
    assert len(catalog_state(db, "test")) == 2
    assert scan_tree(db, tmp_path / "usb", allow_mass_removal=True).stats.removed == 2


def test_refused_scan_changes_nothing_in_the_catalog(db, tmp_path):
    write_files(tmp_path / "disk", {f"file{number}.txt": f"content {number}" for number in range(120)})
    write_files(tmp_path / "wrong", {"file1.txt": "content 1"})  # looks unchanged, but is another file
    scan_tree(db, tmp_path / "disk")
    before = [tuple(row) for row in db.execute("SELECT * FROM file_version ORDER BY id")]
    with pytest.raises(DifferentFolder):
        scan_tree(db, tmp_path / "wrong", allow_relocation=True)
    assert [tuple(row) for row in db.execute("SELECT * FROM file_version ORDER BY id")] == before


def test_nothing_is_stored_anymore_once_the_catalog_could_not_be_written(db, tmp_path, monkeypatch):
    # E.g. the disk is full. SQLite then takes back what wasn't committed yet, including new folders.
    # Files that are still being read must not get into a folder that got the same id since.
    write_files(tmp_path / "tree", {f"{letter}/{letter}.txt": letter for letter in "abcdef"})
    real_add, added = recorder.catalog_files.add_file_version, []

    def full_disk(db, *arguments):
        added.append(arguments)
        if len(added) == 3:
            db.rollback()
            raise sqlite3.OperationalError("database or disk is full")
        real_add(db, *arguments)

    monkeypatch.setattr(recorder.catalog_files, "add_file_version", full_disk)
    with pytest.raises(sqlite3.OperationalError, match="disk is full"):  # not an error that follows from it
        scan_tree(db, tmp_path / "tree")
    assert len(added) == 3
    [scan] = list_scans(db)
    assert (scan["status"], scan["reason"]) == (ABORTED, "database or disk is full")

    monkeypatch.undo()
    scan_tree(db, tmp_path / "tree")
    assert catalog_state(db, "test") == {f"{letter}/{letter}.txt": sha256(letter) for letter in "abcdef"}


def test_details_of_unchanged_files_are_updated(db, tree):
    scan_tree(db, tree)
    [top, *others] = walk_folders(tree, "", ExcludeRules())
    top.files = [replace(file, inode=12345) for file in top.files]  # e.g. the files were copied to a new disk
    assert record_with(db, tree, listings=[top, *others]).stats.unchanged == 3
    assert db.execute("SELECT inode FROM file_version WHERE name = 'a.txt'").fetchone()[0] == 12345


# --- deleted folders -------------------------------------------------------------------------


def test_deleted_folder_of_a_root_is_recorded_only_if_the_user_confirms_it(db, tree):
    scan_tree(db, tree)
    shutil.rmtree(tree / "photos")
    with pytest.raises(FolderIsGone, match="still has its 2 files"):
        scan_address(db, str(tree / "photos"))
    assert len(catalog_state(db, "test")) == 3 and len(list_scans(db)) == 1
    assert scan_address(db, str(tree / "photos"), allow_mass_removal=True).stats.removed == 2
    assert catalog_state(db, "test").keys() == {"a.txt"}

    # A typo is still a typo, and a folder can't be recorded under the name of another root.
    for folder, name in ((tree / "phtoos", None), (tree / "photos", "other")):
        with pytest.raises(FolderNotFound):
            scan_address(db, str(folder), root_name=name, allow_mass_removal=True)
    assert [root.name for root in list_roots(db)] == ["test"]


def test_disk_that_is_not_connected_is_never_recorded_as_deleted(db, tmp_path):
    write_files(tmp_path / "disks/usb/Photos", {"a.jpg": "a"})
    scan_tree(db, tmp_path / "disks/usb/Photos", "usb")
    unplug(tmp_path / "disks/usb")
    with pytest.raises(FolderNotFound, match="Is the disk or share connected"):
        scan_tree(db, tmp_path / "disks/usb/Photos", "usb", allow_mass_removal=True)
    assert catalog_state(db, "usb").keys() == {"a.jpg"}


def test_when_a_folder_counts_as_deleted(tmp_path, monkeypatch):
    volumes, home = tmp_path / "Volumes", tmp_path / "home"
    write_files(tmp_path, {"Volumes/Macintosh HD/x": "x", "home/letter.txt": "x", "empty/x": "x"})
    (tmp_path / "empty/x").unlink()
    monkeypatch.setattr(helper, "PLACES_OF_DISKS", (str(volumes),))
    assert helper.folder_is_gone(str(home / "Photos"))
    assert helper.folder_is_gone(str(home / "old/Photos"))  # the folder above was deleted as well
    assert not helper.folder_is_gone(str(home))  # it exists
    assert not helper.folder_is_gone(str(volumes / "usb"))  # disks appear and disappear here
    assert not helper.folder_is_gone(str(volumes / "usb/Photos"))
    assert not helper.folder_is_gone(str(tmp_path / "empty/Photos"))  # maybe a disk is mounted there sometimes


def test_disk_does_not_count_as_deleted_if_the_place_for_disks_is_gone_as_well(tmp_path, monkeypatch):
    """Some Linux systems only make /run/media when a disk is connected. After a restart, it isn't there."""
    write_files(tmp_path, {"run/user/x": "x"})
    monkeypatch.setattr(helper, "PLACES_OF_DISKS", (str(tmp_path / "run/media"),))
    for folder in ("me", "me/usb", "me/usb/Photos"):
        assert not helper.folder_is_gone(str(tmp_path / "run/media" / folder))
    assert helper.folder_is_gone(str(tmp_path / "run/media files/Photos"))  # it only has a similar name


# --- disks that are unplugged during a scan ----------------------------------------------------


def unplug_before(name: str, disk, leave_empty_folder: bool):
    """For FakeHasher: the disk is unplugged right before the file `name` would be read."""

    def before_file(file):
        if file.name == name:
            disk.rename(disk.with_name("unplugged"))
            if leave_empty_folder:  # where it was mounted
                disk.mkdir()

    return before_file


@pytest.mark.parametrize("leave_empty_folder", [False, True])
@pytest.mark.parametrize("verify", [False, True])
def test_disk_that_is_unplugged_during_the_scan_is_an_error(db, tmp_path, monkeypatch, verify, leave_empty_folder):
    # Without that, a verify would say that everything is fine, although it has read only a few files.
    usb = tmp_path / "usb"
    write_files(usb, {f"{letter}.txt": letter for letter in "abcdef"})
    if verify:
        scan_tree(db, usb)
    hasher = FakeHasher(unplug_before("c.txt", usb, leave_empty_folder))
    monkeypatch.setattr(recorder, "LocalHasher", lambda jobs: hasher)
    with pytest.raises(FolderDisappeared, match="Was the disk or share disconnected"):
        scan_tree(db, usb, verify=verify)
    assert list_scans(db)[-1]["status"] == ABORTED
    assert len(catalog_state(db, "test")) == (6 if verify else 2)  # nothing counts as deleted


@pytest.mark.parametrize("leave_empty_folder", [False, True])
def test_disk_that_is_unplugged_while_its_folders_are_listed_is_an_error(db, tmp_path, leave_empty_folder):
    """Then no file disappears, because none had to be read. But not all folders could be looked at."""
    usb = tmp_path / "usb"
    write_files(usb, {"a.txt": "a", "photos/b.jpg": "b", "photos/c.jpg": "c"})
    scan_tree(db, usb)
    moments = iter(["after the first folder"])

    def unplug_after_first_folder() -> bool:
        if next(moments, None):
            usb.rename(tmp_path / "unplugged")
            if leave_empty_folder:
                usb.mkdir()
        return False

    with pytest.raises(FolderDisappeared):
        scan_tree(db, usb, should_stop=unplug_after_first_folder)
    assert list_scans(db)[-1]["status"] == ABORTED
    assert len(catalog_state(db, "test")) == 3


def test_files_that_disappear_during_the_scan_are_mentioned(db, tree):
    def delete_first(file):
        if file.name == "b.jpg":
            (tree / "photos/b.jpg").unlink()

    result = record_with(db, tree, FakeHasher(delete_first))
    assert result.notes == ("1 file disappeared while the scan was running, so it was not read. Scan again to be up to date.",)


def test_files_that_are_listed_but_cannot_be_opened_are_unreadable(db, tree, monkeypatch):
    """They haven't disappeared. Else, "Files without backup" would say that all is well, and nobody would ever hear of them."""
    scan_tree(db, tree)
    write_files(tree, {"photos/Übung.jpg": "new", "photos/other.jpg": "other"})
    cannot_open(monkeypatch, "Übung.jpg")
    result = scan_tree(db, tree)
    problem = UnreadablePath("photos/Übung.jpg", "No such file or directory")
    assert (result.unreadable, result.stats.vanished, result.notes, result.stats.added) == ((problem,), 0, (), 1)
    root = require_root(db, "test")
    assert list_unreadable(db, root.id) == [problem] and "written in another way" in hints_for(result.unreadable)[0]
    cannot_open(monkeypatch, "a.txt", "Übung.jpg")  # one that was read before
    assert len(scan_tree(db, tree, verify=True).unreadable) == 2
    cannot_open(monkeypatch)
    assert scan_tree(db, tree).stats.added == 1 and list_unreadable(db, root.id) == []


def test_file_that_is_there_again_a_moment_later_is_read(db, tree):
    """Many programs save a file by deleting it, and giving another one its name."""

    file_was_there = iter([True])

    def save_first(file):
        if file.name == "b.jpg" and next(file_was_there, False):
            (tree / "photos/b.jpg").unlink()
        elif file.name == "c.jpg":
            write_files(tree, {"photos/b.jpg": "saved"})

    result = record_with(db, tree, FakeHasher(save_first), jobs=1)
    assert result.unreadable == () and result.stats.vanished == 0
    assert catalog_state(db, "test")["photos/b.jpg"] == sha256("saved")


def test_disk_that_is_unplugged_right_before_the_end_is_an_error(db, tree, monkeypatch):
    """After the last file was read, while those are tried once more that weren't there."""
    cannot_open(monkeypatch, "b.jpg")
    answers = iter([True, False])
    with pytest.raises(FolderDisappeared):
        record_with(db, tree, FakeHasher(), is_still_there=lambda: next(answers))
    assert list_scans(db)[-1]["status"] == ABORTED


def test_small_root_stays_where_it_was_if_the_new_folder_is_the_wrong_one(db, tmp_path):
    write_files(tmp_path / "disk", {f"{letter}.txt": letter for letter in "abcdef"})
    write_files(tmp_path / "wrong", {"a.txt": "a", "x.txt": "x"})
    scan_tree(db, tmp_path / "disk")
    with pytest.raises(DifferentFolder):
        scan_tree(db, tmp_path / "wrong", allow_relocation=True)
    assert require_root(db, "test").path == (tmp_path / "disk").resolve()


# --- files that were replaced without a new size or time ---------------------------------------


def replace_file(path, content: str) -> None:
    """Like a program that writes a new file, gives it the old name, and keeps the time (e.g. exiftool -P)."""
    write_files(path.parent, {"new file": content})
    (path.parent / "new file").rename(path)


def test_replaced_file_with_the_same_size_and_time_is_read(db, tree):
    scan_tree(db, tree)
    replace_file(tree / "a.txt", "ALPHA")
    stats = scan_tree(db, tree).stats
    assert (stats.modified, stats.unchanged, stats.files_hashed) == (1, 2, 1)
    assert catalog_state(db, "test")["a.txt"] == sha256("ALPHA")
    replace_file(tree / "a.txt", "ALPHA")  # restored from a backup, for example
    stats = scan_tree(db, tree).stats
    assert (stats.modified, stats.unchanged, stats.files_hashed) == (0, 3, 1)
    assert scan_tree(db, tree).stats.files_hashed == 0  # its new inode is known now


@pytest.mark.parametrize("have_own_times", [True, False])
def test_swapped_files_are_noticed(db, tmp_path, have_own_times):
    write_files(tmp_path / "tree", {f"{letter}.txt": letter for letter in "abcdef"})
    if have_own_times:
        give_own_times(tmp_path / "tree")
    scan_tree(db, tmp_path / "tree")
    for old, new in (("a", "swap"), ("b", "a"), ("swap", "b")):
        (tmp_path / f"tree/{old}.txt").rename(tmp_path / f"tree/{new}.txt")
    stats = scan_tree(db, tmp_path / "tree").stats
    # If all have the same time, only their inodes are different. That isn't enough to tell which is which.
    assert (stats.modified, stats.unchanged, stats.files_hashed) == (2, 4, 0 if have_own_times else 2)
    state = catalog_state(db, "test")
    assert (state["a.txt"], state["b.txt"]) == (sha256("b"), sha256("a"))


def test_all_files_of_a_small_root_can_have_been_replaced(db, tree):
    # Reading a few files again is better than to miss that.
    scan_tree(db, tree)
    for name, content in (("a.txt", "ALPHA"), ("photos/b.jpg", "BRAVO"), ("photos/2024/c.jpg", "CHARLIE")):
        replace_file(tree / name, content)
    assert scan_tree(db, tree).stats.modified == 3
    assert set(catalog_state(db, "test").values()) == {sha256("ALPHA"), sha256("BRAVO"), sha256("CHARLIE")}


def test_other_inodes_everywhere_say_nothing(db, tree):
    # Everything was copied to another disk, or a network disk was mounted again: no reason to read it all.
    write_files(tree, {f"{number}.txt": f"text {number}" for number in range(20)})
    scan_tree(db, tree)
    db.execute("UPDATE file_version SET inode = inode + 1000000")
    assert scan_tree(db, tree).stats.files_hashed == 0
    assert db.execute("SELECT MAX(inode) FROM file_version").fetchone()[0] < 1000000 + (tree / "a.txt").stat().st_ino


def test_other_inodes_are_judged_for_each_disk_on_its_own(db, tmp_path, monkeypatch):
    # A disk that is mounted inside of the root has other numbers now. One file on the root's own disk, too.
    write_files(tmp_path / "tree", {f"{number}.txt": f"text {number}" for number in range(30)})
    write_files(tmp_path / "tree/usb", {f"usb{number}.txt": f"on the disk {number}" for number in range(20)})
    tree = (tmp_path / "tree").resolve()
    monkeypatch.setattr(InodeNumbers, "place_of_disk", lambda self, info, folder: "usb" if folder.endswith("/usb") else "")
    scan_tree(db, tree)
    db.execute("UPDATE file_version SET inode = inode + 1000000 WHERE name LIKE 'usb%' OR name = '5.txt'")
    result = scan_tree(db, tree)
    assert (result.stats.unchanged, result.stats.files_hashed) == (50, 1)  # only 5.txt is in doubt


def test_numbers_that_linux_invents_are_not_used(tmp_path, monkeypatch):
    """It does that for FAT and exFAT disks, and can give a file another number at any time."""
    device = tmp_path.stat().st_dev
    mounts = tmp_path / "mountinfo"
    line = "36 35 {}:{} / {} rw,noatime shared:1 - {} /dev/sdb1 rw\n"
    mounts.write_text(line.format(8, 1, "/", "ext4") + line.format(os.major(device), os.minor(device), "/media/a\\040b", "exfat"))
    assert helper.disks_with_invented_numbers(str(mounts)) == {device}
    mounts.write_text("something else\n")
    assert helper.disks_with_invented_numbers(str(mounts)) == set()
    assert helper.disks_with_invented_numbers(str(tmp_path / "missing")) == set()  # e.g. on a Mac

    monkeypatch.setattr(helper, "disks_with_invented_numbers", lambda: {device})
    write_files(tmp_path / "usb", {"a.txt": "a"})
    [listing] = walk_folders(tmp_path / "usb", "", ExcludeRules())
    assert listing.files[0].inode is None
