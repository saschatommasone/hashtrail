"""Tests of scanning roots regularly: when a root is due, and what automatic scans must not do.

(What the window does with that is tested in test_automatic_scans.py.)
"""

import json
import os
import shutil
from datetime import date, datetime, timedelta

import pytest
from typer.testing import CliRunner

from hashtrail.catalog.database import open_catalog
from hashtrail.catalog.roots import forget_root, list_roots, rename_root, require_root, set_root_schedule
from hashtrail.catalog.scans import list_scans
from hashtrail.catalog.schema import SCHEMA_VERSION
from hashtrail.cli import app, collect_commands
from hashtrail.errors import HashtrailError
from hashtrail.importing.manifest import import_manifests
from hashtrail.scan.results import MassRemovalRefused, NoLongerDue, ScanCancelled
from hashtrail.scan.scanner import roots_to_scan_again, scan_address
from hashtrail.scan.schedule import SCHEDULES, describe_schedule, is_due

from helpers import catalog_state, let_days_pass, scan_tree, sha256, unplug, write_files

TODAY = date.today()


def scheduled_root(db, tmp_path, schedule: str | None = "day"):
    write_files(tmp_path / "data", {"a.txt": "a", "photos/b.txt": "b"})
    scan_tree(db, tmp_path / "data", "data")
    return set_root_schedule(db, require_root(db, "data"), schedule)


def let_it_be_due(db, root_name: str) -> None:
    set_root_schedule(db, require_root(db, root_name), "day")
    let_days_pass(db, 1)


@pytest.mark.parametrize(
    "schedule, days_until_due", [("day", 1), ("week", 7), ("month", 30), (None, None)], ids=describe_schedule
)
def test_when_a_root_is_due(db, tmp_path, schedule, days_until_due):
    root = scheduled_root(db, tmp_path, schedule)
    due = [days for days in range(100) if is_due(db, root, TODAY + timedelta(days=days))]
    assert due == ([] if days_until_due is None else list(range(days_until_due, 100)))


def test_days_on_the_calendar_count_and_not_hours(db, tmp_path):
    root = scheduled_root(db, tmp_path)
    late_in_the_evening = datetime(2026, 12, 25, 23, 59).astimezone().isoformat()
    db.execute("UPDATE scan SET started_at = ?, finished_at = ?", (late_in_the_evening, late_in_the_evening))
    assert not is_due(db, root, date(2026, 12, 25)) and is_due(db, root, date(2026, 12, 26))
    # A scan that took the whole night has ended today: one is enough.
    db.execute("UPDATE scan SET finished_at = ?", (datetime(2026, 12, 26, 6, 0).astimezone().isoformat(),))
    assert not is_due(db, root, date(2026, 12, 26)) and is_due(db, root, date(2026, 12, 27))


def test_there_is_only_one_try_per_day(db, tmp_path):
    root = scheduled_root(db, tmp_path)
    let_days_pass(db, 3)
    assert is_due(db, root)
    with pytest.raises(ScanCancelled):
        scan_tree(db, tmp_path / "data", "data", should_stop=lambda: True)
    assert not is_due(db, root)  # else, it would begin again and again
    assert is_due(db, root, TODAY + timedelta(days=1))


def test_only_scans_of_the_whole_root_count(db, tmp_path):
    root = scheduled_root(db, tmp_path)
    let_days_pass(db, 1)
    scan_address(db, str(tmp_path / "data/photos"))
    assert is_due(db, root)
    scan_tree(db, tmp_path / "data", "data", verify=True)  # that reads even more
    assert not is_due(db, root)


def test_imported_roots_cannot_have_a_schedule(db, tmp_path):
    (tmp_path / "old.sha256").write_text(f"{sha256('a').hex()}  a.txt\n")
    import_manifests(db, "old", [tmp_path / "old.sha256"], ".")
    with pytest.raises(HashtrailError, match="no folder to scan"):
        set_root_schedule(db, require_root(db, "old"), "day")


def test_scan_from_the_future_does_not_stop_the_schedule(db, tmp_path):
    root = scheduled_root(db, tmp_path)
    let_days_pass(db, -1000)  # the clock was wrong when it was scanned
    assert is_due(db, root)
    scan_tree(db, tmp_path / "data", "data")
    assert not is_due(db, root)  # and it isn't scanned all the time either
    assert is_due(db, root, TODAY + timedelta(days=1))


def test_only_connected_roots_are_scanned(db, tmp_path):
    for place in ("laptop", "disks/usb", "deleted", "not-due"):
        write_files(tmp_path / place, {"a.txt": place})
        scan_tree(db, tmp_path / place, place.split("/")[-1])
    for name in ("laptop", "usb", "deleted"):
        set_root_schedule(db, require_root(db, name), "week")
    let_days_pass(db, 8)
    unplug(tmp_path / "disks/usb")
    shutil.rmtree(tmp_path / "deleted")
    due = roots_to_scan_again(db, only_due=True)
    names = [[root.name for root in roots] for roots in (due.connected, due.not_connected, due.gone)]
    assert names == [["laptop"], ["usb"], ["deleted"]]


def test_automatic_scan_is_only_done_if_it_is_still_due(db, tmp_path):
    # Deciding that and doing it can be far apart: the scans of other roots can come in between, and other programs.
    root = scheduled_root(db, tmp_path)
    let_days_pass(db, 1)

    def scan_automatically(name="data"):
        return scan_address(db, str(root.path), root_name=name, is_automatic=True)

    set_root_schedule(db, root, None)
    with pytest.raises(NoLongerDue):
        scan_automatically()
    set_root_schedule(db, root, "day")
    assert scan_automatically().stats.unchanged == 2
    with pytest.raises(NoLongerDue):  # not twice on one day
        scan_automatically()
    let_days_pass(db, 1)
    rename_root(db, root, "renamed")
    with pytest.raises(NoLongerDue):
        scan_automatically()
    forget_root(db, require_root(db, "renamed"))
    for name in ("data", "renamed"):
        with pytest.raises(NoLongerDue):
            scan_automatically(name)
    assert list_roots(db) == []  # else, it would be back


def test_what_waits_the_longest_is_scanned_first(db, tmp_path):
    for name in ("a", "b", "c"):
        write_files(tmp_path / name, {"file.txt": name})
        scan_tree(db, tmp_path / name, name)
        set_root_schedule(db, require_root(db, name), "day")
    let_days_pass(db, 3)

    def due():
        return [root.name for root in roots_to_scan_again(db, only_due=True).connected]

    assert due() == ["a", "b", "c"]
    # "a" is so big that its scan is interrupted every day. Before, the others were never scanned then.
    with pytest.raises(ScanCancelled):
        scan_tree(db, tmp_path / "a", "a", is_automatic=True, should_stop=lambda: True)
    let_days_pass(db, 1)
    assert due() == ["b", "c", "a"]


def test_automatic_scan_does_not_take_another_disk_for_the_root(db, tmp_path):
    # Two USB sticks can have the same name, and nobody is watching. By hand, a few files can be removed.
    write_files(tmp_path / "NO NAME", {f"{number}.txt": f"old {number}" for number in range(5)} | {"both.txt": "both"})
    scan_tree(db, tmp_path / "NO NAME", "stick")
    let_it_be_due(db, "stick")
    before = catalog_state(db, "stick")
    shutil.rmtree(tmp_path / "NO NAME")
    write_files(tmp_path / "NO NAME", {f"new {number}.txt": f"new {number}" for number in range(5)} | {"both.txt": "both"})
    with pytest.raises(MassRemovalRefused, match="5 of 6 files are missing"):
        scan_tree(db, tmp_path / "NO NAME", "stick", is_automatic=True)
    assert catalog_state(db, "stick") == before
    assert scan_tree(db, tmp_path / "NO NAME", "stick").stats.removed == 5  # the user has asked for it


def test_automatic_scan_records_normal_changes(db, tmp_path):
    write_files(tmp_path / "data", {f"{number}.txt": f"{number}" for number in range(10)})
    scan_tree(db, tmp_path / "data", "data")
    let_it_be_due(db, "data")
    for number in range(5):
        (tmp_path / f"data/{number}.txt").unlink()  # half of them: not "most"
    assert scan_tree(db, tmp_path / "data", "data", is_automatic=True).stats.removed == 5


# --- on the command line -------------------------------------------------------------------


def test_root_that_somebody_else_has_just_scanned_is_skipped(tmp_path, monkeypatch):
    db = open_catalog(tmp_path / "catalog.db")
    scheduled_root(db, tmp_path)
    let_days_pass(db, 1)

    def look_and_be_slower_than_the_window(db, only_due):
        roots = roots_to_scan_again(db, only_due)
        scan_tree(db, tmp_path / "data", "data")
        return roots

    monkeypatch.setattr(collect_commands, "roots_to_scan_again", look_and_be_slower_than_the_window)
    result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), "scan", "--due"])
    assert result.exit_code == 0 and "data: skipped. An automatic scan of data isn't due anymore" in result.output
    assert len(list_scans(db)) == 2
    db.close()


def test_schedule_command_and_scan_due(tmp_path):
    catalog = tmp_path / "catalog.db"

    def run(*arguments, exit_code=0) -> str:
        result = CliRunner().invoke(app, ["--catalog", str(catalog), *map(str, arguments)])
        assert result.exit_code == exit_code, result.output
        return result.stdout

    for name in ("data", "other"):
        write_files(tmp_path / name, {"a.txt": "a"})
        run("scan", tmp_path / name)
    assert run("schedule", "data") == "Automatic scans of data: off.\n"
    assert run("schedule", "data", "week") == "Automatic scans of data: every week.\n"
    assert run("scan", "--due") == "No scan is due.\n"
    schedules = {root["name"]: root["schedule"] for root in json.loads(run("roots", "-f", "json"))}
    assert schedules == {"data": "week", "other": None}

    db = open_catalog(catalog)
    let_days_pass(db, 7)
    assert run("schedule", "data").endswith("A scan is due now.\n")
    assert run("scan", "--due") == "data: 1 unchanged file.\n"  # and not the other one
    assert run("scan", "--due") == "No scan is due.\n"
    logged = [json.loads(line) for line in (tmp_path / "hashtrail.log.jsonl").read_text().splitlines()]
    assert [(entry["root"], entry["schedule"]) for entry in logged if entry["event"] == "scan.due"] == [("data", "week")]
    assert run("schedule", "data", "off") == "Automatic scans of data: off.\n"
    let_days_pass(db, 100)
    assert run("scan", "--due") == "No scan is due.\n"
    db.close()


# --- the catalog's format ------------------------------------------------------------------


def make_format_3(catalog) -> None:
    """Turn a catalog into one of an older version: without schedules, and without the numbers of removed scans."""
    db = open_catalog(catalog)
    # DROP COLUMN would be shorter, but some older versions of SQLite stumble over the comments in the table.
    db.executescript("""
        PRAGMA foreign_keys = OFF;
        CREATE TABLE older_root (
            id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, path TEXT NOT NULL, host TEXT, created_at TEXT NOT NULL, excludes TEXT
        );
        INSERT INTO older_root SELECT id, name, path, host, created_at, excludes FROM root;
        DROP TABLE root;
        ALTER TABLE older_root RENAME TO root;
        DROP TABLE used_scan_ids;
        DROP TABLE discarded_content;
        DROP TABLE discard;
        PRAGMA user_version = 3;
    """)
    db.close()


def test_catalog_is_copied_before_its_format_is_upgraded(db, tmp_path):
    write_files(tmp_path / "data", {"a.txt": "a"})
    scan_tree(db, tmp_path / "data", "data")
    state, scans = catalog_state(db, "data"), list_scans(db)
    make_format_3(tmp_path / "catalog.db")

    upgraded = open_catalog(tmp_path / "catalog.db")
    assert upgraded.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert (catalog_state(upgraded, "data"), list_scans(upgraded)) == (state, scans)
    assert set_root_schedule(upgraded, require_root(upgraded, "data"), "day").schedule == "day"
    upgraded.close()
    [copy] = tmp_path.glob("catalog-*-before-the-upgrade-to-format-*.db")
    open_catalog(tmp_path / "catalog.db").close()
    assert list(tmp_path.glob("catalog-*")) == [copy]  # only once
    from_before = open_catalog(copy)  # it is upgraded itself then, and has everything
    assert (catalog_state(from_before, "data"), list_scans(from_before)) == (state, scans)
    from_before.close()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write everywhere")
def test_catalog_stays_as_it_is_if_it_cannot_be_copied(db, tmp_path):
    make_format_3(tmp_path / "catalog.db")
    tmp_path.chmod(0o500)
    try:
        with pytest.raises(HashtrailError, match="could not be saved"):
            open_catalog(tmp_path / "catalog.db")
    finally:
        tmp_path.chmod(0o700)
    assert db.execute("PRAGMA user_version").fetchone()[0] == 3


def test_all_schedules_have_a_name_for_people():
    assert [describe_schedule(schedule) for schedule in (None, *SCHEDULES)] == ["off", "every day", "every week", "every month"]
