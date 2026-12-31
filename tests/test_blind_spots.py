"""The backup checks say what the catalog can't know.

Files that no scan has seen, and files that are gone although the catalog lists them: then
"every file has a backup" must not stand there alone.
"""

import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from hashtrail.analysis.backup_checks import files_without_copy_in_other_roots, find_lost_contents
from hashtrail.analysis.blind_spots import (
    doubts_about_backups,
    doubts_about_copies,
    doubts_about_losses,
    doubts_about_old_scans,
    doubts_about_places,
    doubts_about_unknown_files,
    doubts_about_whole_folders,
    skipped_patterns,
)
from hashtrail.analysis.discarding import mark_as_discarded, plan_discarding
from hashtrail.analysis.comparing import compare_folders
from hashtrail.analysis.coverage import check_coverage
from hashtrail.catalog import roots
from hashtrail.catalog.roots import create_root, describe_state, require_root, root_summaries, set_root_excludes
from hashtrail.catalog.scans import list_scans, unfinished_parts
from hashtrail.importing.manifest import import_manifests
from hashtrail.scan.results import MassRemovalRefused, ScanCancelled
from hashtrail.scan.scanner import scan_address
from hashtrail.timestamps import format_day, format_local

from helpers import let_days_pass, scan_tree, sha256, unplug, write_files


def scan_until(db: sqlite3.Connection, folder: Path, file_count: int, root_name: str) -> None:
    """A scan that is stopped after reading about as many files."""
    moments_left = iter(range(2 * file_count + 3))
    with pytest.raises(ScanCancelled):
        scan_tree(db, folder, root_name, jobs=1, should_stop=lambda: next(moments_left, None) is None)


def stop_scan_of(db: sqlite3.Connection, folder: Path) -> None:
    """A later scan that is stopped right away."""
    with pytest.raises(ScanCancelled):
        scan_address(db, str(folder), should_stop=lambda: True)


def date_scans(db: sqlite3.Connection, *dates: str) -> None:
    """As if the scans had been made on these days."""
    for scan, date in zip(list_scans(db), dates, strict=True):
        db.execute("UPDATE scan SET started_at = ? WHERE id = ?", (at_noon(date), scan["id"]))


def at_noon(date: str) -> str:
    return f"{date}T12:00:00+00:00"


def summary_of(db: sqlite3.Connection, root_name: str) -> dict:
    return next(summary for summary in root_summaries(db) if summary["name"] == root_name)


# --- which parts of a root wait for a complete scan ------------------------------------------


def test_part_is_unfinished_until_a_scan_of_it_gets_to_its_end(db, tmp_path):
    folder = tmp_path / "nas"
    write_files(folder, {"Docs/d.txt": "d", "Docs/2019/e.txt": "e", "Docs 2/f.txt": "f"})
    scan_tree(db, folder, "nas")
    nas = require_root(db, "nas")
    assert unfinished_parts(db, nas.id) == []

    stop_scan_of(db, folder / "Docs/2019")
    assert unfinished_parts(db, nas.id) == ["Docs/2019"]
    stop_scan_of(db, folder / "Docs")
    stop_scan_of(db, folder / "Docs/2019")
    assert unfinished_parts(db, nas.id) == ["Docs"]  # this includes the smaller part

    scan_address(db, str(folder / "Docs 2"))  # another folder, although its name begins like the other one's
    scan_address(db, str(folder / "Docs/2019"))
    assert unfinished_parts(db, nas.id) == ["Docs"]
    assert describe_state(summary_of(db, "nas")) == "last scan not finished"
    scan_address(db, str(folder))
    assert unfinished_parts(db, nas.id) == []
    assert describe_state(summary_of(db, "nas")) == ""


def test_root_that_was_never_scanned_is_unfinished(db, tmp_path):
    """The program can be killed between creating a root and scanning it."""
    root = create_root(db, "nas", tmp_path, host="this Mac")
    assert unfinished_parts(db, root.id) == [""]


def test_last_scan_of_a_root_is_the_last_one_that_saw_all_of_it(db, tmp_path):
    folder = tmp_path / "nas"
    write_files(folder, {"a.txt": "a", "Docs/d.txt": "d"})
    scan_tree(db, folder, "nas")
    scan_address(db, str(folder / "Docs"))
    for file in ("a.txt", "Docs/d.txt"):
        (folder / file).unlink()
    with pytest.raises(MassRemovalRefused):
        scan_tree(db, folder, "nas")
    date_scans(db, "2020-01-01", "2021-01-01", "2022-01-01")
    assert summary_of(db, "nas")["last_scan"] == at_noon("2020-01-01")
    assert describe_state(summary_of(db, "nas")) == "last scan not finished"


# --- files without a backup ------------------------------------------------------------------


def test_files_that_a_stopped_scan_did_not_reach_may_have_no_backup(db, tmp_path):
    files = {f"{number:02}.jpg": f"photo {number}" for number in range(30)}
    write_files(tmp_path / "laptop", files | {"zz.jpg": "only here", "Docs/a.txt": "photo 1"})
    write_files(tmp_path / "nas", files)
    scan_tree(db, tmp_path / "nas", "nas")
    scan_until(db, tmp_path / "laptop", 10, "laptop")
    laptop = require_root(db, "laptop")

    assert files_without_copy_in_other_roots(db, laptop) == []  # it doesn't know zz.jpg
    [doubt] = doubts_about_backups(db, laptop)
    assert "The last scan of laptop:/ isn't complete" in doubt
    # A complete scan of another part doesn't settle it.
    scan_address(db, str(tmp_path / "laptop/Docs"))
    assert doubts_about_backups(db, laptop) == [doubt]
    scan_tree(db, tmp_path / "laptop", "laptop")
    assert doubts_about_backups(db, laptop) == []
    assert [file.location.path for file in files_without_copy_in_other_roots(db, laptop)] == ["zz.jpg"]


def test_backups_that_a_refused_scan_did_not_find_are_in_doubt(db, tmp_path):
    files = {f"{number}.jpg": f"photo {number}" for number in range(5)}
    for name in ("laptop", "nas", "usb"):
        write_files(tmp_path / name, files)
        scan_tree(db, tmp_path / name, name)
    for file in (tmp_path / "nas").iterdir():
        file.unlink()
    with pytest.raises(MassRemovalRefused):
        scan_tree(db, tmp_path / "nas", "nas")

    laptop = require_root(db, "laptop")
    for others in ([], ["nas"], ["usb", "nas"]):
        assert files_without_copy_in_other_roots(db, laptop, others) == []
        [doubt] = doubts_about_backups(db, laptop, others)
        assert "nas:/" in doubt and "gone" in doubt
    assert doubts_about_backups(db, laptop, ["usb"]) == []  # nas doesn't matter here
    [doubt] = doubts_about_losses(db, ["laptop"])  # but a content can seem to exist in any root
    assert "nas:/" in doubt


def test_names_that_scans_skip_are_mentioned(db, tmp_path):
    write_files(tmp_path / "laptop", {"a.jpg": "a", "a.raw": "raw", "b.tmp": "b"})
    write_files(tmp_path / "nas", {"a.jpg": "a"})
    scan_tree(db, tmp_path / "laptop", "laptop", also_exclude=["*.raw"])
    scan_tree(db, tmp_path / "nas", "nas")
    [doubt] = doubts_about_backups(db, require_root(db, "laptop"))
    assert "Scans of laptop skip *.raw" in doubt
    assert doubts_about_backups(db, require_root(db, "nas")) == []


def test_patterns_of_the_last_scan_matter_even_if_they_were_changed_since(db, tmp_path):
    nas = tmp_path / "mnt/nas"
    write_files(nas, {"old/a.jpg": "a", "old/a.raw": "raw", "copy/a.jpg": "a"})
    scan_tree(db, nas, "nas", also_exclude=["*.raw"])
    set_root_excludes(db, require_root(db, "nas"), None)
    assert skipped_patterns(db, require_root(db, "nas"), "old") == ("*.raw",)
    scan_tree(db, nas, "nas")  # without the pattern: now a.raw is in the catalog
    assert skipped_patterns(db, require_root(db, "nas"), "old") == ()

    scan_tree(db, nas, "nas", also_exclude=["*.raw"])
    set_root_excludes(db, require_root(db, "nas"), None)
    unplug(nas)
    report = check_coverage(db, require_root(db, "nas"), "old")
    assert "Scans of nas skip *.raw" in " ".join(report.remarks)


# --- scans that were a long time ago -----------------------------------------------------------


def days_ago(days: int) -> str:
    return format_day((datetime.now(timezone.utc) - timedelta(days=days)).isoformat())


def test_copies_that_no_scan_has_seen_for_a_long_time(db, tmp_path):
    """After a year, nobody knows whether they are still there. "All files also exist in another root" is no good news then."""
    for name, files in {"laptop": "abc", "nas": "ab", "usb": "c"}.items():
        write_files(tmp_path / name, {f"{letter}.jpg": letter for letter in files})
        scan_tree(db, tmp_path / name, name)
    laptop = require_root(db, "laptop")
    let_days_pass(db, 89)
    assert doubts_about_backups(db, laptop) == doubts_about_copies(db) == doubts_about_old_scans(db) == doubts_about_losses(db) == []
    let_days_pass(db, 2)
    scan_tree(db, tmp_path / "usb", "usb")
    old, copies = doubts_about_backups(db, laptop)
    assert old == f"No scan has looked at all of this for a long time: laptop (last scan {days_ago(91)}). Nobody knows what is new, changed or gone there."
    assert copies == (
        f"2 files of laptop only have copies where no scan has looked for a long time: nas (last scan {days_ago(91)}). Nobody knows whether they are still there."
    )
    assert files_without_copy_in_other_roots(db, laptop) == []
    scan_tree(db, tmp_path / "laptop", "laptop")
    assert doubts_about_backups(db, laptop) == doubts_about_backups(db, laptop, ["nas"]) == [copies]
    assert doubts_about_backups(db, laptop, ["usb"]) == []  # the others aren't meant
    # One of them is also in a root that was scanned today.
    write_files(tmp_path / "usb", {"a.jpg": "a"})
    scan_tree(db, tmp_path / "usb", "usb")
    assert doubts_about_backups(db, laptop)[0].startswith("1 file of laptop only has a copy where") and "whether it is still there" in doubts_about_backups(db, laptop)[0]
    # The lists of copies and of whole folders say it, too, but not a search for names.
    [doubt] = doubts_about_copies(db)
    assert "a long time: nas (last scan" in doubt and doubts_about_whole_folders(db) == [doubt] and doubts_about_places(db) == []
    assert doubts_about_copies(db, ["laptop", "usb"]) == []
    [doubt] = compare_folders(db, laptop, "", require_root(db, "nas"), "").doubts
    assert doubt == f"nas:/ was last scanned on {days_ago(91)}. Nobody knows what is new, changed or gone there."
    # Nothing seems to be lost, because the old list still has it.
    (tmp_path / "laptop/b.jpg").unlink()
    scan_tree(db, tmp_path / "laptop", "laptop")
    [doubt] = doubts_about_losses(db)
    assert find_lost_contents(db) == [] and "1 content is only left where no scan has looked for a long time" in doubt and "laptop:b.jpg" in doubt
    scan_tree(db, tmp_path / "nas", "nas")
    assert doubts_about_backups(db, laptop) == doubts_about_copies(db) == doubts_about_losses(db) == []


def test_each_folder_has_its_own_last_scan(db, tmp_path):
    """Whoever scans only the folders that change must not hear every time that the root was scanned a long time ago."""
    write_files(tmp_path / "laptop", {"a": "a", "b": "b"})
    write_files(tmp_path / "nas", {"photos/new/a": "a", "old/b": "b"})
    for name in ("laptop", "nas"):
        scan_tree(db, tmp_path / name, name)
    let_days_pass(db, 200)
    scan_address(db, str(tmp_path / "nas/photos"))
    let_days_pass(db, 10)
    scan_tree(db, tmp_path / "laptop", "laptop")
    laptop, nas = require_root(db, "laptop"), require_root(db, "nas")
    [doubt] = doubts_about_backups(db, laptop)
    assert doubt.startswith("1 file of laptop only has a copy where") and f"nas (last scan {days_ago(210)})" in doubt
    [old] = doubts_about_backups(db, nas)
    assert f"all of this for a long time: nas (last scan {days_ago(210)})" in old
    assert compare_folders(db, laptop, "", nas, "photos/new").doubts == []
    assert "nas:old was last scanned" in compare_folders(db, laptop, "", nas, "old").doubts[0]
    scan_address(db, str(tmp_path / "nas/old"))
    assert doubts_about_backups(db, laptop) == []


def test_lists_that_were_imported_have_no_age(db, tmp_path):
    """Their files never count, and an old list is meant to be old."""
    write_files(tmp_path / "laptop", {"a": "a"})
    (tmp_path / "list").write_text(f"{sha256('a').hex()}  /old/a\n")
    import_manifests(db, "old", [tmp_path / "list"], "/old")
    let_days_pass(db, 1000)
    scan_tree(db, tmp_path / "laptop", "laptop")
    assert doubts_about_old_scans(db) == []


# --- can a folder be deleted? ----------------------------------------------------------------


def test_folder_that_no_scan_has_seen_completely_is_not_covered(db, tmp_path):
    files = {f"{number:02}.jpg": f"photo {number}" for number in range(30)}
    disk = tmp_path / "mnt/nas"
    write_files(disk, files | {"old/a.jpg": "photo 1"})
    write_files(tmp_path / "laptop", files)
    scan_tree(db, tmp_path / "laptop", "laptop")
    scan_until(db, disk, 10, "nas")
    scan_address(db, str(disk / "old"))
    unplug(disk)

    nas = require_root(db, "nas")
    report = check_coverage(db, nas, "")
    assert report.uncovered == [] and not report.is_covered and report.tone == "bad"
    assert "Don't delete nas:/ yet: no scan has ever seen all of it" in report.verdict
    assert check_coverage(db, nas, "old").is_covered  # this part was scanned completely


def test_dates_are_those_of_the_scans_that_saw_the_folders(db, tmp_path):
    disk = tmp_path / "mnt/nas"
    write_files(disk, {"Photos/a.jpg": "a", "Docs/d.txt": "d"})
    write_files(tmp_path / "laptop", {"a.jpg": "a", "sub/d.txt": "d"})
    scan_tree(db, disk, "nas")
    scan_address(db, str(disk / "Docs"))  # says nothing about Photos
    scan_tree(db, tmp_path / "laptop", "laptop")
    date_scans(db, "2020-01-01", "2021-01-01", "2022-01-01")
    unplug(disk)

    def date_of_copies(folder: str) -> str:
        [place] = check_coverage(db, require_root(db, "laptop"), folder).copy_places
        assert not place.checked_now
        return place.last_seen

    assert date_of_copies("sub") == at_noon("2021-01-01")
    assert date_of_copies("") == at_noon("2020-01-01")  # the oldest one matters

    nas = require_root(db, "nas")
    assert check_coverage(db, nas, "Docs").last_scan == at_noon("2021-01-01")
    report = check_coverage(db, nas, "Photos")
    assert report.last_scan == at_noon("2020-01-01")
    assert format_local(report.last_scan) in report.doubts[-1]


def test_copies_are_in_doubt_if_the_last_scan_there_did_not_get_to_its_end(db, tmp_path):
    disk = tmp_path / "mnt/nas"
    write_files(disk, {"Photos/a.jpg": "a", "Docs/d.txt": "d"})
    write_files(tmp_path / "laptop", {"photos/a.jpg": "a", "docs/d.txt": "d"})
    scan_tree(db, tmp_path / "laptop", "laptop")
    scan_tree(db, disk, "nas")
    stop_scan_of(db, disk / "Photos")
    laptop = require_root(db, "laptop")

    # As long as the copies can be looked at, an old scan doesn't matter.
    assert not any("isn't complete" in remark for remark in check_coverage(db, laptop, "").remarks)
    unplug(disk)
    remarks = " ".join(check_coverage(db, laptop, "photos").remarks)
    assert "The last scan of nas isn't complete, so the copies there may be gone." in remarks
    assert "isn't complete" not in " ".join(check_coverage(db, laptop, "docs").remarks)


# --- lost files ------------------------------------------------------------------------------


def test_contents_that_only_an_imported_list_knows_may_be_lost(db, tmp_path):
    """It was "Nothing is lost: everything that the catalog knows still exists", although no scan has found them anywhere."""
    write_files(tmp_path / "nas", {"a.jpg": "a", "b.jpg": "b", "empty": ""})
    scan_tree(db, tmp_path / "nas", "nas")
    lines = [f"{sha256(text).hex()}  /old/{path}\n" for path, text in {"a": "a", "b": "b", "c": "c", "copy of c": "c", "#recycle/d": "d", "empty": ""}.items()]
    (tmp_path / "list").write_text("".join(lines))
    import_manifests(db, "old", [tmp_path / "list"], "/old", use_default_excludes=False)
    assert find_lost_contents(db) == []
    [doubt] = doubts_about_losses(db)
    assert doubt.startswith("2 contents are only known from imported lists. No scan has found them on a disk") and "e.g. old:c." in doubt
    assert doubts_about_losses(db, ["old"]) == [doubt] and doubts_about_losses(db, ["nas"]) == []
    # What a scan has found gone is in the answer itself.
    (tmp_path / "nas/b.jpg").unlink()
    scan_tree(db, tmp_path / "nas", "nas")
    assert [content.last_location.label for content in find_lost_contents(db)] == ["nas:b.jpg"] and doubts_about_losses(db) == [doubt]
    mark_as_discarded(db, plan_discarding(db, "old:c"))
    [doubt] = doubts_about_losses(db)
    assert doubt.startswith("1 content is only known")
    write_files(tmp_path / "nas", {"found.jpg": "d"})
    scan_tree(db, tmp_path / "nas", "nas")
    assert doubts_about_losses(db) == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_contents_that_cannot_be_read_anymore_may_be_lost(db, tmp_path):
    folder = tmp_path / "nas"
    write_files(folder, {"a.jpg": "a", "locked/b.jpg": "b", "locked/a.jpg": "a", "locked/empty": ""})
    scan_tree(db, folder, "nas")
    assert doubts_about_losses(db) == []
    os.chmod(folder / "locked", 0)
    try:
        scan_tree(db, folder, "nas")
    finally:
        os.chmod(folder / "locked", 0o755)

    assert find_lost_contents(db) == []
    [doubt] = doubts_about_losses(db)  # only about b: there is another a, and empty files hold nothing
    assert doubt.startswith("1 file can't be read anymore") and "nas:locked/b.jpg" in doubt
    write_files(tmp_path / "laptop", {"c.txt": "c"})
    scan_tree(db, tmp_path / "laptop", "laptop")
    assert doubts_about_losses(db, ["laptop"]) == []
    assert doubts_about_losses(db, ["laptop", "nas"]) == [doubt]


def test_files_that_were_moved_to_another_root_are_mentioned_until_the_first_one_is_scanned_again(db, tmp_path):
    """Until then, both roots list them, and e.g. two folders look the same. But they exist only once."""
    others = {f"{root}/{number}": f"{root} {number}" for root in ("downloads", "pictures") for number in range(10)}
    write_files(tmp_path, {"downloads/trip/1.jpg": "1", "downloads/trip/2.jpg": "2", "downloads/x": "x", **others})
    for name in ("downloads", "pictures"):
        scan_tree(db, tmp_path / name, name)
    (tmp_path / "downloads/trip").rename(tmp_path / "pictures/trip")
    os.link(tmp_path / "downloads/x", tmp_path / "pictures/x")  # this one is in both
    scan_tree(db, tmp_path / "pictures", "pictures")
    doubt = (
        "2 files of downloads were probably moved to pictures after downloads was scanned the last time. Both list them, but they exist only "
        "once, e.g. downloads:trip/1.jpg. Scan downloads again."
    )
    assert doubts_about_places(db) == doubts_about_places(db, ["downloads"]) == doubts_about_copies(db) == [doubt]
    assert doubts_about_places(db, ["pictures"]) == []  # what is listed there is there
    scan_tree(db, tmp_path / "downloads", "downloads")
    assert doubts_about_places(db) == []
    write_files(tmp_path, {"downloads/part/z": "z"})
    os.link(tmp_path / "downloads/0", tmp_path / "downloads/part/0")  # two names in one root are no reason to doubt either
    scan_address(db, str(tmp_path / "downloads/part"))
    db.execute("UPDATE file_version SET links = 1")  # as on network disks, which don't tell
    assert doubts_about_places(db) == []


@pytest.mark.parametrize("where", ["cloned disk", "another machine"])
def test_same_inode_numbers_on_another_disk_mean_nothing(db, tmp_path, monkeypatch, where):
    write_files(tmp_path, {"one/a.jpg": "pixels", "two/b.jpg": "b"})
    for name in ("one", "two"):
        scan_tree(db, tmp_path / name, name)
    (tmp_path / "one/a.jpg").rename(tmp_path / "two/a.jpg")
    scan_tree(db, tmp_path / "two", "two")
    if where == "cloned disk":
        monkeypatch.setattr(roots, "number_of_disk", lambda folder: folder)
    else:
        db.execute("UPDATE root SET host = 'ssh://nas' WHERE name = 'one'")
    assert doubts_about_places(db) == []


# --- answers about all files of a folder -------------------------------------------------------


def test_what_nobody_knows_about_whole_folders(db, tmp_path):
    """ "All of A is also in B" can only be about what the catalog knows of A."""
    write_files(tmp_path, {"usb/a.jpg": "a", "usb/a.raw": "raw", "usb/x/b.jpg": "b", "nas/a.jpg": "a"})
    scan_tree(db, tmp_path / "usb", "usb")
    scan_tree(db, tmp_path / "nas", "nas")
    assert doubts_about_unknown_files(db) == doubts_about_whole_folders(db) == []
    scan_tree(db, tmp_path / "usb", "usb", also_exclude=["*.raw", "*.tmp"])
    db.executemany(
        "INSERT INTO unreadable SELECT id, ?, ? FROM root WHERE name = ?",
        [("x/c", "Input/output error", "usb"), ("d", "Permission denied", "nas"), ("e", "only in the cloud, not on this Mac", "nas")],
    )
    broken, in_cloud, skipped = doubts_about_unknown_files(db)
    assert broken == "2 files or folders of nas, usb could not be read, so nobody knows what is in them, e.g. nas:d (Permission denied)."
    assert in_cloud == "1 file of nas is only in the cloud, so it was not read."
    assert skipped == "Scans skip the names that you have chosen (usb: *.raw, *.tmp), so nobody knows whether there are such files."
    assert doubts_about_whole_folders(db)[-3:] == [broken, in_cloud, skipped]
    assert doubts_about_unknown_files(db, also_in_cloud=False) == [broken, skipped]
    assert [doubt.split(" could")[0] for doubt in doubts_about_unknown_files(db, ["nas"])] == ["1 file or folder of nas", in_cloud]
