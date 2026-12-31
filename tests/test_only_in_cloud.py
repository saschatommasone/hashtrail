"""Files that are only in the cloud, and not on the Mac (in iCloud, Dropbox, ...).

Reading them would download them, so scans leave them alone. They are no problem, so they are counted apart from
files that can't be read.
"""

import json
import os
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from hashtrail.analysis.coverage import check_coverage
from hashtrail.catalog.roots import describe_state, require_root, root_summaries
from hashtrail.catalog.scans import finish_scan, list_scans, start_scan
from hashtrail.catalog.unreadable import (
    UnreadablePath,
    describe_unreadable,
    hints_for,
    is_only_in_cloud,
    problems_first,
    record_unreadable,
)
from hashtrail.cli import app
from hashtrail.errors import HashtrailError
from hashtrail.remote import helper
from hashtrail.remote.helper import InodeNumbers
from hashtrail.scan import hashing, recorder
from hashtrail.scan.hashing import HashOutcome, read_and_hash

from helpers import catalog_state, download_from_cloud, move_to_cloud, scan_tree, simulate_cloud, write_files

needs_a_mac = pytest.mark.skipif(not hasattr(os, "chflags"), reason="only on a Mac")
needs_locked_files = pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")


@needs_a_mac
@needs_locked_files
def test_they_are_counted_apart_from_files_that_cannot_be_read(db, tmp_path, monkeypatch):
    simulate_cloud(monkeypatch)
    folder = tmp_path / "Drive"
    write_files(folder, {"here.txt": "a", "Bilder/1.jpg": "b", "Bilder/2.jpg": "c", "locked.txt": "d"})
    move_to_cloud(folder / "Bilder/1.jpg", folder / "Bilder/2.jpg")
    (folder / "locked.txt").chmod(0)

    stats = scan_tree(db, folder, "drive").stats
    assert (stats.added, stats.only_in_cloud, stats.errors) == (1, 2, 1)
    [root] = root_summaries(db)
    assert (root["only_in_cloud"], root["unreadable"], describe_state(root)) == (2, 1, "1 unreadable")
    [scan] = list_scans(db)
    assert (scan["only_in_cloud"], scan["errors"]) == (2, 1)

    download_from_cloud(folder / "Bilder/1.jpg")
    assert scan_tree(db, folder, "drive").stats.only_in_cloud == 1
    assert [scan["only_in_cloud"] for scan in list_scans(db)] == [2, 1]  # every scan keeps its own number
    assert root_summaries(db)[0]["only_in_cloud"] == 1


@needs_a_mac
def test_file_that_leaves_the_disk_for_the_cloud_is_not_forgotten(db, tmp_path, monkeypatch):
    # That's what "Optimise Mac Storage" does: suddenly, all files of a folder can be gone from the disk.
    simulate_cloud(monkeypatch)
    write_files(tmp_path / "Drive", {"a.txt": "a", "b.txt": "b"})
    scan_tree(db, tmp_path / "Drive", "drive")
    before = catalog_state(db, "drive")
    move_to_cloud(tmp_path / "Drive/a.txt", tmp_path / "Drive/b.txt")
    result = scan_tree(db, tmp_path / "Drive", "drive")
    assert (result.stats.removed, result.stats.only_in_cloud) == (0, 2)
    assert result.stats.describe() == "no files read"  # they were found, so not "no files found"
    assert catalog_state(db, "drive") == before


@needs_a_mac
def test_helper_on_another_mac_gives_a_reason_that_is_recognised(tmp_path, monkeypatch):
    simulate_cloud(monkeypatch)
    write_files(tmp_path, {"a.txt": "a"})
    move_to_cloud(tmp_path / "a.txt")
    files, _, unreadable, _, _ = helper.list_folder(str(tmp_path), lambda name: False, InodeNumbers(str(tmp_path)))
    [[name, reason]] = unreadable
    assert (files, name, reason) == ([], "a.txt", "only in the cloud, not on that Mac") and is_only_in_cloud(reason)
    [hint] = hints_for([UnreadablePath(name, reason)])
    assert "download them first" in hint and "--download" not in hint  # a scan can only do that on this Mac


@pytest.fixture
def cloud(monkeypatch):
    """Reading a file downloads it, as macOS does it. Returns the names of those that were read."""
    simulate_cloud(monkeypatch)
    read, really_read = [], hashing.read_and_hash

    def read_and_download(path, on_chunk):
        read.append(path.name)
        download_from_cloud(path)
        return really_read(path, on_chunk)

    monkeypatch.setattr(hashing, "read_and_hash", read_and_download)
    return read


@needs_a_mac
def test_scan_downloads_them_only_if_it_is_told_to(db, tmp_path, cloud):
    folder = tmp_path / "Drive"
    write_files(folder, {"here": "h", "known": "k", "sub/new": "new one"})
    move_to_cloud(folder / "sub/new")
    scan_tree(db, folder, "drive")
    move_to_cloud(folder / "known")
    for _ in range(2):  # a verify doesn't download anything either
        result = scan_tree(db, folder, "drive", verify=True)
        assert result.stats.only_in_cloud == 2 and "new" not in cloud and "known" not in cloud[2:]
    cloud.clear()

    result = scan_tree(db, folder, "drive", download=True)
    assert sorted(cloud) == ["known", "new"]  # also the one that the catalog knows: only reading downloads it
    assert (result.stats.added, result.stats.unchanged, result.stats.only_in_cloud, result.unreadable) == (1, 2, 0, ())
    assert result.notes == ("2 files (8 B) were only in the cloud, and were downloaded to be read. On this Mac, they take space now.",)
    assert set(catalog_state(db, "drive")) == {"here", "known", "sub/new"} and root_summaries(db)[0]["only_in_cloud"] == 0
    cloud.clear()
    assert scan_tree(db, folder, "drive", download=True).notes == () and cloud == []  # nothing is left to download


@needs_a_mac
def test_moved_file_is_downloaded_too(db, tmp_path, cloud):
    write_files(tmp_path / "Drive", {"a.txt": "a"})
    os.utime(tmp_path / "Drive/a.txt", ns=(1_700_000_000_123_456_789,) * 2)
    scan_tree(db, tmp_path / "Drive", "drive")
    (tmp_path / "Drive/a.txt").rename(tmp_path / "Drive/b.txt")
    move_to_cloud(tmp_path / "Drive/b.txt")
    cloud.clear()
    result = scan_tree(db, tmp_path / "Drive", "drive", download=True)
    assert cloud == ["b.txt"] and (result.stats.moved, result.stats.only_in_cloud) == (1, 0)


@needs_a_mac
def test_download_that_does_not_fit_or_does_not_work(db, tmp_path, cloud, monkeypatch):
    folder = tmp_path / "Drive"
    write_files(folder, {"a": "a" * 100, "b": "b"})
    move_to_cloud(folder / "a", folder / "b")
    monkeypatch.setattr(recorder, "SPACE_TO_LEAVE", 50)
    monkeypatch.setattr(recorder.shutil, "disk_usage", lambda path: SimpleNamespace(free=150))
    with pytest.raises(HashtrailError, match="2 files that are only in the cloud need 101 B, but only 150 B are free"):
        scan_tree(db, folder, "drive", download=True)
    assert cloud == [] and catalog_state(db, "drive") == {}
    monkeypatch.setattr(recorder.shutil, "disk_usage", lambda path: SimpleNamespace(free=151))

    def read(path, on_chunk):
        return HashOutcome(error="Operation timed out") if path.name == "a" else read_and_hash(path)

    monkeypatch.setattr(hashing, "read_and_hash", read)
    result = scan_tree(db, folder, "drive", download=True)
    assert set(catalog_state(db, "drive")) == {"b"} and result.stats.only_in_cloud == 1 and result.stats.errors == 0
    assert result.unreadable == (UnreadablePath("a", "only in the cloud, and can't be downloaded: Operation timed out"),)
    assert result.notes[0].startswith("1 file (1 B) was only in the cloud, and was downloaded")


@needs_a_mac
def test_content_that_is_different_after_the_download(db, tmp_path, cloud):
    write_files(tmp_path / "Drive", {"a": "before"})
    scan_tree(db, tmp_path / "Drive", "drive")
    write_files(tmp_path / "Drive", {"a": "after!"})  # with the same size and time
    move_to_cloud(tmp_path / "Drive/a")
    assert [change.path for change in scan_tree(db, tmp_path / "Drive", "drive", download=True).silent_changes] == ["a"]


@needs_a_mac
def test_download_on_the_command_line(tmp_path, cloud):
    def run(*arguments):
        return CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), *map(str, arguments)])

    write_files(tmp_path / "Drive", {"a": "a"})
    move_to_cloud(tmp_path / "Drive/a")
    assert "--download" in run("scan", tmp_path / "Drive").stdout and cloud == []
    assert "downloaded to be read" in run("scan", "Drive", "--download").stdout and cloud == ["a"]
    for wrong, reason in ((["--all"], "Say which folder"), (["--due"], "Say which folder"), (["ssh://nas/x"], "only be downloaded on this computer")):
        assert reason in str(run("scan", *wrong, "--download").exception)


def test_catalogs_of_older_versions_are_understood(db, tmp_path):
    write_files(tmp_path / "Drive", {"a.txt": "a"})
    scan_tree(db, tmp_path / "Drive", "drive")
    root = require_root(db, "drive")
    # Older versions called every cloud "iCloud", and counted such files as errors.
    formerly = [UnreadablePath("b.jpg", "only in iCloud, not on this Mac"), UnreadablePath("c.jpg", "Permission denied")]
    record_unreadable(db, root.id, "", formerly, complete=True)
    for stats in ({"added": 0, "errors": 2}, {"added": 0, "errors": 0}):
        scan_id = start_scan(db, root.id, "", "scan", str(tmp_path), "2026-12-01T10:00:00+00:00")
        finish_scan(db, scan_id, "complete", stats)

    [summary] = root_summaries(db)
    assert (summary["only_in_cloud"], summary["unreadable"]) == (1, 1)
    _, with_errors, without_errors = list_scans(db)
    assert with_errors["errors"] == 2 and with_errors.get("only_in_cloud") is None  # not 0: nobody knows
    assert without_errors["only_in_cloud"] == 0


def test_placeholders_say_nothing_about_the_real_files(db, tmp_path):
    """Before macOS 14, a file that was only in iCloud was a small, hidden one. Its copy on a NAS seemed to be a copy of the photo."""
    placeholder = "bplist00 the name and size of the real file"
    files = {"Mobile Documents/.1.jpg.icloud": placeholder, "Mobile Documents/2.jpg": "2", "Nextcloud/3.jpg.nextcloud": " "}
    for name in ("laptop", "nas"):
        write_files(tmp_path / name, files)
        stats = scan_tree(db, tmp_path / name, name).stats
        assert (stats.added, stats.only_in_cloud, stats.errors) == (1, 2, 0)
    reason = "only in the cloud, there is only a placeholder"
    report = check_coverage(db, require_root(db, "laptop"), "Mobile Documents")
    assert report.tone == "bad" and report.unreadable == [UnreadablePath("Mobile Documents/.1.jpg.icloud", reason)]
    [hint] = hints_for(report.unreadable)
    assert "download them first" in hint and "--download" not in hint  # reading a placeholder downloads nothing
    _, _, unreadable, _, _ = helper.list_folder(str(tmp_path / "nas/Mobile Documents"), lambda name: False, InodeNumbers(str(tmp_path)))
    assert unreadable == [[".1.jpg.icloud", reason]]
    # Real files can have such names, too.
    for name, size, is_one in (("x.icloud", 5, False), (".x.icloud", 20_000, False), ("x.nextcloud", 300, False), ("x.owncloud", 1, True), ("nextcloud", 1, False)):
        assert helper.is_placeholder(name, size) is is_one


def test_what_the_user_is_told():
    in_cloud = [UnreadablePath(f"{number}.jpg", "only in the cloud, not on this Mac") for number in range(3)]
    locked = UnreadablePath("z.txt", "Permission denied")
    assert describe_unreadable(in_cloud) == "3 files are only in the cloud, so they were not read."
    assert describe_unreadable(in_cloud[:1]) == "1 file is only in the cloud, so it was not read."
    assert describe_unreadable([*in_cloud, locked]) == (
        "1 file or folder could not be read, so what is in there is unknown. "
        "3 files are only in the cloud, so they were not read."
    )
    assert problems_first([*in_cloud, locked]) == [locked, *in_cloud]
    assert hints_for([locked]) == []
    [hint] = hints_for([*in_cloud, locked])
    assert "download them first" in hint


@needs_a_mac
@needs_locked_files
def test_command_line_shows_them(tmp_path, monkeypatch):
    simulate_cloud(monkeypatch)

    def run(*arguments):
        return CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), *map(str, arguments)])

    folder = tmp_path / "Drive"
    write_files(folder, {**{f"{number:02}.jpg": str(number) for number in range(12)}, "z/locked.txt": "x", "z/a.txt": "a"})
    move_to_cloud(*folder.glob("*.jpg"))
    (folder / "z/locked.txt").chmod(0)

    printed = run("scan", folder).stdout
    assert "12 files are only in the cloud, so they were not read." in printed
    assert "z/locked.txt: Permission denied" in printed  # a real problem isn't hidden behind the others
    assert "download them first" in printed
    [root] = json.loads(run("roots", "-f", "json").stdout)
    assert (root["only_in_cloud"], root["unreadable"], root["state"]) == (12, 1, "1 unreadable")
    [scan] = json.loads(run("scans", "-f", "json").stdout)
    assert (scan["only_in_cloud"], scan["errors"]) == (12, 1)
    for command in ("roots", "scans"):
        assert "Only in cloud" in run(command).stdout
    not_read = json.loads(run("roots", "--unreadable", "-f", "json").stdout)
    assert len(not_read) == 13 and not_read[0] == {"location": "Drive:z/locked.txt", "reason": "Permission denied"}
