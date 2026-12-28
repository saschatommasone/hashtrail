"""Tests for extending a root to a folder that contains it, e.g. from share/Photos to the whole share.

Nothing has happened to the files, only their paths in the catalog get longer. So everything that is
known about them must stay, and nothing may depend on recognising the files again.
"""

import os

import pytest

from hashtrail.analysis.backup_checks import find_lost_contents
from hashtrail.analysis.changes import changes_between
from hashtrail.analysis.coverage import check_coverage
from hashtrail.analysis.file_history import versions_of_file
from hashtrail.catalog import roots
from hashtrail.catalog.roots import require_root
from hashtrail.catalog.scans import ABORTED, list_scans
from hashtrail.catalog.unreadable import list_unreadable
from hashtrail.export import snapshot_files
from hashtrail.remote import connection
from hashtrail.scan.results import MassRemovalRefused, ScanCancelled
from hashtrail.scan.scanner import scan_address

from helpers import (
    FIXED_MTIME,
    catalog_state,
    disk_state,
    give_own_times,
    scan_tree,
    set_mtime,
    sha256,
    version_count,
    write_files,
)


@pytest.fixture
def share(db, tmp_path):
    """A share of which only the folder Photos is a root so far."""
    write_files(tmp_path / "share", {"Photos/a.jpg": "a", "Photos/2019/b.jpg": "b", "Photos/2019/c.jpg": "c", "Docs/d.txt": "d"})
    give_own_times(tmp_path / "share")
    scan_tree(db, tmp_path / "share/Photos", "Photos")
    return tmp_path / "share"


def extend(db, folder, **options):
    return scan_tree(db, folder, "Photos", allow_relocation=True, **options)


def test_only_new_files_are_read_whatever_the_inode_numbers_are(db, share):
    write_files(share, {f"Photos/2020/{number}.jpg": f"photo {number}" for number in range(20)})
    before = scan_tree(db, share / "Photos", "Photos").scan_id
    # Network disks can have other numbers each time they are mounted.
    db.execute("UPDATE file_version SET inode = inode + 1000000")
    result = extend(db, share)
    assert (result.stats.unchanged, result.stats.added, result.stats.removed, result.stats.files_hashed) == (23, 1, 0, 1)
    assert catalog_state(db, "Photos") == disk_state(share)
    root = require_root(db, "Photos")
    assert root.path == share.resolve()
    [change] = changes_between(db, root.id, before, result.scan_id)
    assert (change.kind, change.path) == ("added", "Docs/d.txt")


def test_the_past_has_the_longer_paths_too(db, share):
    write_files(share, {"Photos/a.jpg": "a, edited"})
    scan_address(db, str(share / "Photos/2019"))  # a scan of a part
    scan_tree(db, share / "Photos", "Photos")
    extend(db, share)
    root = require_root(db, "Photos")
    versions = versions_of_file(db, root.id, "Photos/a.jpg")
    assert [version.sha256 for version in versions] == [sha256("a"), sha256("a, edited")]
    assert [scan["subtree"] for scan in list_scans(db)] == ["Photos", "Photos/2019", "Photos", ""]
    then = {path for path, _ in snapshot_files(db, root, after_scan=1)}
    assert then == {"Photos/a.jpg", "Photos/2019/b.jpg", "Photos/2019/c.jpg"}


def test_subfolder_with_the_same_name_is_not_mixed_up(db, tmp_path):
    # The inner file was "Photos/x.jpg" in the catalog so far. Now that is the path of the outer one.
    write_files(tmp_path / "share", {"Photos/x.jpg": "outer", "Photos/Photos/x.jpg": "INNER"})
    scan_tree(db, tmp_path / "share/Photos", "Photos")
    write_files(tmp_path / "backup", {"x.jpg": "INNER"})
    scan_tree(db, tmp_path / "backup", "backup")
    assert extend(db, tmp_path / "share").stats.unchanged == 2
    assert catalog_state(db, "Photos") == {"Photos/x.jpg": sha256("outer"), "Photos/Photos/x.jpg": sha256("INNER")}
    # Mixed up, the only copy of the outer file could be deleted.
    report = check_coverage(db, require_root(db, "Photos"), "")
    assert [file.location.path for file in report.uncovered] == ["Photos/x.jpg"]


def test_file_that_was_edited_since_is_changed_and_not_lost(db, share):
    write_files(share, {"Photos/a.jpg": "a, edited"})
    set_mtime(share / "Photos/a.jpg", FIXED_MTIME + 5)
    stats = extend(db, share).stats
    assert (stats.modified, stats.added, stats.removed) == (1, 1, 0)
    assert find_lost_contents(db) == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every folder")
def test_folder_that_cannot_be_read_is_not_treated_as_deleted(db, share):
    (share / "Photos/2019").chmod(0)
    try:
        scan_tree(db, share / "Photos", "Photos")  # remembered as unreadable already
        result = extend(db, share)
    finally:
        (share / "Photos/2019").chmod(0o755)
    assert result.stats.removed == 0 and "Photos/2019/b.jpg" in catalog_state(db, "Photos")
    assert [problem.path for problem in list_unreadable(db, require_root(db, "Photos").id)] == ["Photos/2019"]


def test_scan_that_is_stopped_leaves_no_file_in_two_places(db, tmp_path):
    names = {f"{folder}/{number}.txt": f"{folder} {number}" for folder in ("Docs", "Photos") for number in range(50)}
    write_files(tmp_path / "share", names)
    scan_tree(db, tmp_path / "share/Photos", "Photos")
    with pytest.raises(ScanCancelled):
        extend(db, tmp_path / "share", should_stop=lambda: version_count(db) >= 80)
    paths = catalog_state(db, "Photos").keys()
    assert 80 <= len(paths) < 100 and paths <= names.keys()
    scan_tree(db, tmp_path / "share", "Photos")
    assert catalog_state(db, "Photos").keys() == names.keys()


def test_refused_or_interrupted_extension_changes_nothing(db, tmp_path, monkeypatch):
    write_files(tmp_path / "disks/usb/Photos", {f"{letter}.jpg": letter for letter in "abcdef"})
    write_files(tmp_path / "disks/other", {"x.txt": "x"})
    (tmp_path / "disks/Letters").mkdir(mode=0)  # can't be read, but it isn't in the root
    scan_tree(db, tmp_path / "disks/usb/Photos", "Photos")

    def everything() -> list[tuple]:
        tables = ("root", "folder", "file_version", "unreadable")
        return [tuple(row) for table in tables for row in db.execute(f"SELECT * FROM {table} ORDER BY 1, 2")]

    before = everything()

    def interrupted(*arguments):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(roots, "relocate_root", interrupted)
        with pytest.raises(KeyboardInterrupt):
            extend(db, tmp_path / "disks")
    assert everything() == before and list_scans(db)[-1]["status"] == ABORTED

    # The folder that contains it is there, but the disk itself isn't connected.
    (tmp_path / "disks/usb").rename(tmp_path / "unplugged")
    with pytest.raises(MassRemovalRefused, match="is the disk or share connected"):
        extend(db, tmp_path / "disks")
    assert everything() == before


def test_folder_that_was_renamed_since_is_recognised_by_its_files(db, share):
    (share / "Photos").rename(share / "Pictures")
    stats = extend(db, share).stats
    assert (stats.moved, stats.files_hashed) == (3, 1)
    assert "Pictures/2019/b.jpg" in catalog_state(db, "Photos")


def test_root_on_another_machine_is_extended_in_the_same_way(db, tmp_path, monkeypatch):
    monkeypatch.setattr(connection, "ssh_command", lambda address, command, options: ["sh", "-c", command])
    write_files(tmp_path / "share", {"old/Photos/a.jpg": "a", "old/Photos/Photos/a.jpg": "b", "Docs/d.txt": "d"})
    scan_address(db, f"ssh://nas{tmp_path / 'share/old/Photos'}", root_name="Photos")
    db.execute("UPDATE file_version SET inode = NULL")
    stats = scan_address(db, f"ssh://nas{tmp_path / 'share'}", root_name="Photos", allow_relocation=True).stats
    assert (stats.unchanged, stats.added, stats.removed) == (2, 1, 0)
    assert require_root(db, "Photos").address == f"ssh://nas{(tmp_path / 'share').resolve()}"
    assert catalog_state(db, "Photos").keys() == {"old/Photos/a.jpg", "old/Photos/Photos/a.jpg", "Docs/d.txt"}
