"""Files that are only in the cloud, and not on the Mac (in iCloud, Dropbox, ...).

Reading them would download them, so scans leave them alone. They are no problem, so they are counted apart from
files that can't be read.
"""

import json
import os

import pytest
from typer.testing import CliRunner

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
from hashtrail.remote import helper
from hashtrail.remote.helper import InodeNumbers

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
    files, _, unreadable, _ = helper.list_folder(str(tmp_path), lambda name: False, InodeNumbers(str(tmp_path)))
    [[name, reason]] = unreadable
    assert (files, name, reason) == ([], "a.txt", "only in the cloud, not on that Mac") and is_only_in_cloud(reason)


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
