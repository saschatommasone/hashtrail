"""Tests of the backups of the catalog and the log: that they are made, that they are complete, and that nothing gets lost.

(The window's part is in test_backups_dialog.py.)
"""

import errno
import json
import os
import random
import shutil
import sqlite3
import threading
from collections import namedtuple
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
import structlog
from typer.testing import CliRunner

from hashtrail import backups
from hashtrail.backups import (
    KEEP_MONTHS,
    KEEP_NEWEST,
    BackupStatus,
    back_up,
    back_up_if_due,
    choose_folder,
    describe_last_backup,
    find_backups,
    find_backups_if_lost,
    list_backups,
    look_at_backups,
    read_status,
    switch,
)
from hashtrail.catalog.database import open_catalog
from hashtrail.catalog.roots import forget_root, list_roots, rename_root, require_root, set_root_backup, set_root_note, set_root_schedule
from hashtrail.catalog.scans import list_scans
from hashtrail.cli import app
from hashtrail.errors import HashtrailError
from hashtrail.logging_setup import configure_logging
from hashtrail.mounted_disks import DiskBehind

from helpers import catalog_state, scan_tree, unplug, write_files

needs_locked_files = pytest.mark.skipif(os.geteuid() == 0, reason="root can write everywhere")


@pytest.fixture
def place(db, tmp_path) -> Path:
    """The folder with a catalog in which one root was scanned, and with its log."""
    configure_logging(tmp_path / "hashtrail.log.jsonl")
    write_files(tmp_path / "data", {"a.txt": "a", "b.txt": "b"})
    scan_tree(db, tmp_path / "data", "data")
    return tmp_path


def folder_of(place: Path) -> Path:
    return place / "hashtrail.backups"


def names(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir()) if folder.exists() else []


def let_time_pass(place: Path, days: int = 1, folder: Path | None = None) -> None:
    """As if all backups had been made some days earlier."""
    folder = folder or folder_of(place)
    for backup in reversed(list_backups(folder, "catalog.db")):  # the oldest first, so that no name is taken
        earlier = backup.made_at - timedelta(days=days)
        number = f"-{backup.number}" if backup.number > 1 else ""
        backup.folder.rename(folder / f"{earlier:%Y-%m-%d-%H%M%S}{number}")
    status = read_status(place / "catalog.db")
    if status.made_at:
        earlier = datetime.fromisoformat(status.made_at) - timedelta(days=days)
        backups._change_status(place / "catalog.db", made_at=earlier.isoformat())


def scan_something_new(db, place: Path) -> None:
    write_files(place / "data", {f"{len(list_scans(db))}.txt": f"new {len(list_scans(db))}"})
    scan_tree(db, place / "data", "data")


# --- what is in a backup -------------------------------------------------------------------


def test_backup_is_the_catalog_with_its_whole_history_and_the_log(db, place):
    scan_something_new(db, place)
    log_then = (place / "hashtrail.log.jsonl").read_bytes()
    backup = back_up(db)
    assert names(backup.folder) == ["catalog.db", "hashtrail.log.jsonl"]  # two whole files, without helper files of SQLite
    assert backup.log.read_bytes() == log_then and backup.size == backup.catalog.stat().st_size + len(log_then)
    with closing(open_catalog(backup.catalog)) as copy:  # like any other catalog
        assert catalog_state(copy, "data") == catalog_state(db, "data") and list_scans(copy) == list_scans(db)
        assert catalog_state(copy, "data", after_scan=1).keys() == {"a.txt", "b.txt"}
    scan_something_new(db, place)
    assert len(list_scans(db)) == 3  # and the catalog goes on as before


def test_backup_without_a_log(db, place):
    (place / "hashtrail.log.jsonl").unlink()
    assert names(back_up(db).folder) == ["catalog.db"]


@pytest.mark.parametrize("block_size", [1, 7, 10_000])
def test_line_that_is_being_written_right_now_is_left_out_of_the_log(db, place, monkeypatch, block_size):
    monkeypatch.setattr(backups, "BLOCK_SIZE", block_size)
    log_file = place / "hashtrail.log.jsonl"
    log_file.write_bytes(b'{"event": "one"}\n{"event": "two"}\n{"event": "thr')
    assert back_up(db).log.read_bytes() == b'{"event": "one"}\n{"event": "two"}\n'
    log_file.write_bytes(b'{"event": "on')
    assert back_up(db).log.read_bytes() == b""


def test_backup_during_a_scan_of_another_program(db, place):
    """It has everything that was stored until then, and doesn't disturb the scan."""
    write_files(place / "big", {f"{number}.txt": str(number) for number in range(300)})
    is_scanning, may_go_on = threading.Event(), threading.Event()

    def wait_in_the_middle() -> bool:  # is asked all the time during a scan
        is_scanning.set()
        may_go_on.wait(10)
        return False

    def scan():
        with closing(open_catalog(place / "catalog.db")) as other:
            scan_tree(other, place / "big", "big", should_stop=wait_in_the_middle)

    thread = threading.Thread(target=scan, daemon=True)
    thread.start()
    is_scanning.wait(10)
    try:
        backup = back_up(db)
    finally:
        may_go_on.set()
    thread.join()
    with closing(open_catalog(backup.catalog)) as copy:
        assert catalog_state(copy, "data") == catalog_state(db, "data")
        assert [scan["status"] for scan in list_scans(copy)] == ["complete", "running"]
    assert len(catalog_state(db, "big")) == 300


# --- when one is made ----------------------------------------------------------------------


def test_one_backup_a_day_if_there_is_anything_new(db, place):
    assert back_up_if_due(db) == "" and len(names(folder_of(place))) == 1
    scan_something_new(db, place)
    assert back_up_if_due(db) == "" and len(names(folder_of(place))) == 1  # not twice on one day
    let_time_pass(place)
    back_up_if_due(db)
    assert len(names(folder_of(place))) == 2
    let_time_pass(place)
    back_up_if_due(db)
    assert len(names(folder_of(place))) == 2  # nothing is new since then
    # What somebody has set or written counts, too.
    changes = [
        lambda root: set_root_schedule(db, root, "week"), lambda root: set_root_note(db, root, "in the cellar"), lambda root: set_root_backup(db, root, True),
    ]  # fmt: skip
    for number, change in enumerate(changes, start=3):
        change(require_root(db, "data"))
        back_up_if_due(db)
        assert len(names(folder_of(place))) == number
        let_time_pass(place)


@pytest.mark.parametrize("on_another_disk", [False, True])
def test_backups_that_somebody_has_deleted_are_made_again(db, place, on_another_disk):
    """Nothing was new since the last one, so it was never missed: the window went on saying "Last backup: …", although there was none."""
    folder = folder_of(place)
    if on_another_disk:
        (place / "disks/usb").mkdir(parents=True)
        write_files(place / "disks/usb", {"something else": "x"})
        folder = choose_folder(db, place / "disks/usb").folder.parent
    else:
        back_up(db)
    let_time_pass(place, folder=folder)
    assert back_up_if_due(db) == "" and len(names(folder)) == 1  # all is well
    shutil.rmtree(folder / names(folder)[0])
    assert back_up_if_due(db) == "" and len(names(folder)) == 1
    let_time_pass(place, folder=folder)
    shutil.rmtree(folder)
    problem = back_up_if_due(db)
    if on_another_disk:  # it is never made there again without asking: maybe this is only the empty place of another disk
        assert "isn't there" in problem and describe_last_backup(place / "catalog.db")[1] is True
        unplug(place / "disks/usb")
        assert back_up_if_due(db) == ""  # nothing is new, and the backup may be on that disk
    else:
        assert problem == "" and len(names(folder)) == 1


def test_only_the_last_backup_was_deleted(db, place):
    for _ in range(3):
        scan_something_new(db, place)
        back_up_if_due(db)
        for _ in range(4):
            let_time_pass(place)
    folder = folder_of(place)
    assert len(names(folder)) == 3 and back_up_if_due(db) == "" and len(names(folder)) == 3
    shutil.rmtree(folder / names(folder)[-1])
    assert back_up_if_due(db) == "" and len(names(folder)) == 3


def test_two_volumes_of_one_disk_are_one_disk(db, place, monkeypatch):
    (place / "disks/usb").mkdir(parents=True)
    keys = {"usb": "disk:4"}
    monkeypatch.setattr(backups, "disk_behind", lambda folder, is_there: DiskBehind(keys["usb"] if "usb" in folder.parts else "disk:4", "x"))
    choose_folder(db, place / "disks/usb")
    assert look_at_backups(db).is_on_same_disk
    keys["usb"] = "disk:5"
    assert not look_at_backups(db).is_on_same_disk


def test_catalog_without_any_scan_needs_no_backup(db, tmp_path):
    assert back_up_if_due(db) == "" and names(tmp_path) == ["catalog.db", "catalog.db-shm", "catalog.db-wal"]


def test_scan_that_ends_after_the_backup_is_something_new(db, place):
    # The backup was made during the scan, by another program. Its number is in there already, but not what it has found.
    from hashtrail.catalog.scans import finish_scan, start_scan

    scan_id = start_scan(db, require_root(db, "data").id, "", "scan", "x", "2026-12-26T10:00:00+00:00")
    back_up(db)
    let_time_pass(place)
    finish_scan(db, scan_id, "complete", {})
    back_up_if_due(db)
    assert len(names(folder_of(place))) == 2


def test_backups_can_be_switched_off(db, place):
    switch(place / "catalog.db", is_on=False)
    assert back_up_if_due(db) == "" and names(folder_of(place)) == []
    assert describe_last_backup(place / "catalog.db") == ("Backups are off", False)
    assert "makes no backups" in look_at_backups(db).when
    back_up(db)  # by hand, that is still possible
    switch(place / "catalog.db", is_on=True)
    assert describe_last_backup(place / "catalog.db") == (f"Last backup: {date.today()}", False)


@pytest.mark.parametrize("text", ["", "[]", '{"is_on": tr', '{"made_at": "yesterday"}', '{"made_at": 5}', '{"another": "version"}'])
def test_status_that_nobody_understands_is_no_problem(db, place, text):
    (place / "catalog.db.backups.json").write_text(text)
    assert read_status(place / "catalog.db") == BackupStatus()
    assert back_up_if_due(db) == "" and len(names(folder_of(place))) == 1


def test_catalog_that_cannot_be_read_is_a_problem_but_no_error(db, place, monkeypatch):
    """A scan is complete when this is called. It must not fail because of anything that has to do with a backup."""

    def fail(db):
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(backups, "_describe_content", fail)
    assert back_up_if_due(db) == "There was no backup, because of this problem: database disk image is malformed."


@needs_locked_files
def test_place_that_cannot_be_written_to_is_a_problem_but_no_error(db, place):
    place.chmod(0o500)
    try:
        assert "There can't be any backups in" in back_up_if_due(db)
    finally:
        place.chmod(0o700)


# --- old backups ---------------------------------------------------------------------------


def test_newest_backups_are_kept_and_the_last_one_of_each_month(db, place, monkeypatch):
    class Clock(datetime):
        today_is = datetime(2026, 1, 1, 12, 0)

        @classmethod
        def now(cls, tz=None):
            return cls.today_is

    monkeypatch.setattr(backups, "datetime", Clock)
    for day in range(200):
        Clock.today_is = datetime(2026, 1, 1, 12, 0) + timedelta(days=day)
        if day % 7 == 0:
            scan_something_new(db, place)
        back_up(db)
    kept = [backup.made_at.date() for backup in list_backups(folder_of(place), "catalog.db")]
    last_day = date(2026, 1, 1) + timedelta(days=199)
    assert last_day == date(2026, 7, 19)
    assert kept == [last_day - timedelta(days=n) for n in range(KEEP_NEWEST)] + [date(2026, 6, 30), date(2026, 5, 31)]
    assert KEEP_MONTHS == 3  # this month is one of them


def everything_in(backup) -> tuple[set, bytes]:
    """All scans and versions of files that are in a backup, and its log."""
    with closing(sqlite3.connect(f"file:{backup.catalog}?mode=ro", uri=True)) as copy:
        scans = {("scan", *row) for row in copy.execute("SELECT id, started_at, source FROM scan WHERE status != 'running'")}
        versions = copy.execute(
            """
            SELECT 'version', v.id, f.path, v.name, c.sha256, s.started_at FROM file_version AS v
            JOIN folder AS f ON f.id = v.folder_id JOIN content AS c ON c.id = v.content_id JOIN scan AS s ON s.id = v.added_in_scan_id
            """
        )
        return scans | set(versions), backup.log.read_bytes() if backup.log.exists() else b""


@pytest.mark.parametrize("seed", range(12))
def test_whatever_was_in_a_backup_once_is_always_in_one_of_them(tmp_path, seed, monkeypatch):
    """The key promise, with random days: roots are removed, the log is deleted, a new catalog is begun, or an old one is back."""
    rng = random.Random(seed)
    monkeypatch.setattr(backups, "KEEP_NEWEST", rng.choice([1, 2, 3]))
    monkeypatch.setattr(backups, "KEEP_MONTHS", 1)
    catalog, log_file = tmp_path / "catalog.db", tmp_path / "hashtrail.log.jsonl"
    ever, deleted = [], 0
    for _ in range(40):
        action = rng.choice(["scan"] * 8 + ["nothing", "forget", "delete log", "begin anew", "go back", "note", "look at it"])
        configure_logging(log_file)
        folders = [folder for folder in tmp_path.glob("hashtrail.backups*") if folder.is_dir()]
        existing = [backup for folder in folders for backup in list_backups(folder, "catalog.db")]
        with closing(open_catalog(catalog)) as db:
            if action == "scan":
                name = rng.choice(["one", "two", "three"])
                write_files(tmp_path / "data" / name, {f"{rng.randrange(5)}.txt": f"{rng.random()}"})
                os.utime(tmp_path / "data" / name, (rng.randrange(10**9),) * 2)
                for file in (tmp_path / "data" / name).iterdir():
                    os.utime(file, (rng.randrange(10**9),) * 2)
                scan_tree(db, tmp_path / "data" / name, name)
            elif action == "forget" and list_roots(db):
                forget_root(db, rng.choice(list_roots(db)))
        if action == "delete log":
            log_file.unlink(missing_ok=True)
        elif action == "begin anew":
            catalog.unlink()
        elif action == "go back" and existing:
            shutil.copy(rng.choice(existing).catalog, catalog)
        elif action == "note" and existing:
            (rng.choice(existing).folder / "note.txt").write_text("the one from before the holidays")
        elif action == "look at it" and existing:  # as with "Open other catalog…"
            chosen = rng.choice(existing)
            open_catalog(chosen.catalog).close()
            configure_logging(chosen.log)
            structlog.get_logger("test").info("looked at")
            ever.append(everything_in(chosen))
        configure_logging(log_file)
        with closing(open_catalog(catalog)) as db:
            for folder in folders:
                let_time_pass(tmp_path, days=rng.choice([1, 1, 1, 20]), folder=folder)
            before = {backup.folder.name for folder in folders for backup in list_backups(folder, "catalog.db")}
            ever.append(everything_in(back_up(db)))
        there = [b for folder in tmp_path.glob("hashtrail.backups*") for b in list_backups(folder, "catalog.db")]
        deleted += len(before - {backup.folder.name for backup in there})
        contents = [everything_in(backup) for backup in there]
        for rows, log in ever:
            assert any(rows <= rows_there and log_there.startswith(log) for rows_there, log_there in contents), action
    assert deleted > 3  # and yet, old ones disappear
    assert not list(tmp_path.glob("*/*.unfinished"))


def test_backups_of_a_removed_root_stay(db, place):
    write_files(place / "old disk", {"photo.jpg": "photo"})
    scan_tree(db, place / "old disk", "old disk")
    back_up(db)
    forget_root(db, require_root(db, "old disk"))
    for _ in range(KEEP_NEWEST + 20):
        let_time_pass(place, days=10)
        scan_something_new(db, place)
        back_up(db)
    *_, oldest = list_backups(folder_of(place), "catalog.db")
    with closing(open_catalog(oldest.catalog)) as copy:
        assert catalog_state(copy, "old disk").keys() == {"photo.jpg"}
    assert len(names(folder_of(place))) <= KEEP_NEWEST + KEEP_MONTHS + 1  # that one, and no others


def test_what_somebody_has_put_into_a_backup_is_never_deleted(db, place):
    first = back_up(db)
    (first.folder / "note.txt").write_text("before the holidays")
    (first.folder / ".DS_Store").write_text("the Finder leaves this everywhere")
    second = back_up(db)
    (second.folder / ".DS_Store").write_text("the Finder leaves this everywhere")
    (second.folder / "._catalog.db").write_text("and this on foreign disks")
    (folder_of(place) / "my own folder").mkdir()
    for _ in range(KEEP_NEWEST + 5):
        let_time_pass(place, days=100)
        back_up(db)
    assert len(list(folder_of(place).glob("*/note.txt"))) == 1
    assert (folder_of(place) / "my own folder").is_dir()
    assert not list(folder_of(place).glob("*/._catalog.db"))  # but such clutter doesn't keep a backup alive


@pytest.mark.parametrize(
    ("change", "has_everything"),
    [
        ("SELECT 1", True),
        ("UPDATE root SET name = 'x', path = '/x', schedule = 'day'", True),  # that can be changed at any time
        ("UPDATE file_version SET inode = 5, mtime_ns = 5, links = 5", True),
        ("UPDATE file_version SET removed_in_scan_id = 2 WHERE id = 1", True),  # a later scan has found that it is gone
        ("UPDATE file_version SET removed_in_scan_id = 9 WHERE id = 3", False),  # but it was gone before
        ("DELETE FROM file_version WHERE id = 1", False),
        ("UPDATE file_version SET name = 'other.txt' WHERE id = 1", False),
        ("UPDATE file_version SET content_id = 2 WHERE id = 1", False),
        ("UPDATE content SET sha256 = zeroblob(32) WHERE id = 1", False),
        ("UPDATE folder SET root_id = 2", False),
        ("DELETE FROM scan WHERE id = 2", False),
        ("UPDATE scan SET source = '/another/computer' WHERE id = 1", False),
        ("UPDATE scan SET stats = '{}' WHERE id = 1", False),
        ("UPDATE scan SET stats = '{}', finished_at = 'now', status = 'complete' WHERE id = 3", True),  # it was still running
        ("UPDATE scan SET started_at = 'another time' WHERE id = 3", False),
    ],
)
def test_what_a_newer_backup_must_have(db, place, change, has_everything):
    (place / "data/a.txt").unlink()
    write_files(place / "data", {"c.txt": "c"})
    scan_tree(db, place / "data", "data")  # file version 1 is gone since then, and 3 is new
    db.execute("UPDATE file_version SET removed_in_scan_id = CASE id WHEN 1 THEN NULL WHEN 3 THEN 2 ELSE removed_in_scan_id END")
    db.execute("INSERT INTO scan VALUES (3, 1, '', 'scan', 'x', 'running', '2026-12-26T10:00:00+00:00', NULL, NULL)")
    db.commit()
    old, new = back_up(db), back_up(db)
    with closing(sqlite3.connect(new.catalog)) as copy:
        copy.execute(change)
        copy.commit()
    assert backups._has_everything(new, old) == has_everything


def test_log_that_was_deleted_is_missing_in_newer_backups(db, place):
    old = back_up(db)
    (place / "hashtrail.log.jsonl").unlink()
    new = back_up(db)
    assert not backups._has_everything(new, old)
    (place / "hashtrail.log.jsonl").write_bytes(old.log.read_bytes().replace(b"data", b"DATA") + b"more\n")
    assert not backups._has_everything(back_up(db), old)
    (place / "hashtrail.log.jsonl").write_bytes(old.log.read_bytes() + b"more\n")
    assert backups._has_everything(back_up(db), old)


def test_no_backup_is_deleted_because_of_one_that_is_damaged(db, place, monkeypatch):
    monkeypatch.setattr(backups, "KEEP_NEWEST", 1)
    monkeypatch.setattr(backups, "KEEP_MONTHS", 0)
    write_files(place / "data", {f"{number} with a long name.txt": str(number) for number in range(300)})
    scan_tree(db, place / "data", "data")
    old, new = back_up(db), None
    monkeypatch.setattr(backups, "_delete_superfluous", lambda *arguments: 0)
    new = back_up(db)
    monkeypatch.undo()
    assert backups._has_everything(new, old)
    content = bytearray(new.catalog.read_bytes())
    content[-20_000:-10_000] = b"\xab" * 10_000  # bit rot: the scans can still be read
    new.catalog.write_bytes(content)
    assert not backups._has_everything(new, old)
    new.catalog.unlink()
    assert not backups._has_everything(new, old)


# --- where they are ------------------------------------------------------------------------


def test_backups_can_be_on_another_disk(db, place):
    back_up(db)
    (place / "disks/usb").mkdir(parents=True)
    backup = choose_folder(db, place / "disks/usb")
    assert backup.folder.parent == (place / "disks/usb/hashtrail.backups").resolve()
    assert len(names(folder_of(place))) == 1  # those so far stay where they are
    let_time_pass(place, folder=backup.folder.parent)
    scan_something_new(db, place)
    assert back_up_if_due(db) == "" and len(names(backup.folder.parent)) == 2

    choose_folder(db, place / "disks/usb/hashtrail.backups")  # the one that is in use already: no folder in a folder
    assert len(names(backup.folder.parent)) == 3
    choose_folder(db, place)  # back to where they were
    assert read_status(place / "catalog.db").folder is None and len(names(folder_of(place))) == 2


def test_disk_that_is_not_connected_is_a_problem_until_it_is_back(db, place):
    (place / "disks/usb").mkdir(parents=True)
    choose_folder(db, place / "disks/usb")
    let_time_pass(place, folder=place / "disks/usb/hashtrail.backups")
    scan_something_new(db, place)
    unplug(place / "disks/usb")
    for _ in range(3):  # every hour
        assert "Is its disk connected?" in back_up_if_due(db)
    assert names(place / "disks") == []  # nothing was created in the place where the disk is mounted otherwise
    assert (place / "hashtrail.log.jsonl").read_text().count("backup.failed") == 1
    overview = look_at_backups(db)
    assert overview.backups == () and "can't be looked at right now" in overview.what and "isn't there" in overview.problem
    assert describe_last_backup(place / "catalog.db") == (f"Last backup: {date.today() - timedelta(days=1)}", True)

    (place / "unplugged usb").rename(place / "disks/usb")
    assert back_up_if_due(db) == "" and look_at_backups(db).problem == ""
    assert len(look_at_backups(db).backups) == 2


def test_hashtrail_never_writes_to_folders_that_it_scans(db, place):
    before = names(place / "data")
    for chosen in (place / "data", place / "data/sub"):
        chosen.mkdir(exist_ok=True)
        with pytest.raises(HashtrailError, match="is a part of the root data: hashtrail never writes to folders that it scans"):
            choose_folder(db, chosen)
    assert names(place / "data") == [*before, "sub"] and names(place / "data/sub") == []
    assert read_status(place / "catalog.db") == BackupStatus()  # as before

    # The folder of the backups can become a part of a root later.
    (place / "disk").mkdir()
    folder = choose_folder(db, place / "disk").folder.parent
    write_files(place / "disk", {"x.txt": "x"})
    scan_tree(db, place / "disk", "disk")
    assert sum("hashtrail.backups" in path for path in catalog_state(db, "disk")) == 2  # it is no secret that they are there
    let_time_pass(place, folder=folder)
    assert "is a part of the root disk" in back_up_if_due(db)
    assert len(names(folder)) == 1


def test_scans_skip_the_backups_next_to_the_catalog(db, tmp_path):
    # As ~/.hashtrail, if somebody scans the whole home folder. But there, its name is skipped anyway.
    write_files(tmp_path, {"a.txt": "a"})
    scan_tree(db, tmp_path, "home")
    back_up_if_due(db)
    assert scan_tree(db, tmp_path, "home").stats.files_seen == 1
    assert catalog_state(db, "home").keys() == {"a.txt"}


def test_catalogs_do_not_mix_up_their_backups(db, place):
    """E.g. two computers whose backups are in the same folder of a NAS, or somebody has begun a new catalog."""
    (place / "nas").mkdir()
    first = choose_folder(db, place / "nas").folder
    write_files(place / "other computer/data", {"x.txt": "x"})
    with closing(open_catalog(place / "other computer/catalog.db")) as other:
        scan_tree(other, place / "other computer/data", "data")
        second = choose_folder(other, place / "nas").folder
        assert (first.parent.name, second.parent.name) == ("hashtrail.backups", "hashtrail.backups-2")
        assert choose_folder(other, place / "nas").folder.parent == second.parent  # it finds its own again
        assert len(look_at_backups(other).backups) == 2
    assert len(look_at_backups(db).backups) == 1


def test_folder_that_does_not_work_changes_nothing(db, place, monkeypatch):
    back_up(db)
    before = read_status(place / "catalog.db")
    (place / "usb").mkdir()
    with pytest.raises(HashtrailError, match="is not a folder"):
        choose_folder(db, place / "missing")
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(backups.shutil, "disk_usage", lambda folder: usage(0, 0, 1 if "usb" in str(folder) else 10**12))
    with pytest.raises(HashtrailError, match="There isn't enough space for a backup in .*usb"):
        choose_folder(db, place / "usb")
    assert read_status(place / "catalog.db") == before and names(place / "usb") == []


# --- if something goes wrong ---------------------------------------------------------------


def test_damaged_catalog_does_not_replace_good_backups(db, place):
    write_files(place / "data", {f"{number}.txt": str(number) for number in range(300)})
    scan_tree(db, place / "data", "data")
    back_up(db)
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    content = bytearray((place / "catalog.db").read_bytes())
    content[-20_000:-10_000] = b"\xab" * 10_000
    (place / "catalog.db").write_bytes(content)
    with closing(open_catalog(place / "catalog.db")) as damaged, pytest.raises(HashtrailError, match="The catalog is damaged"):
        back_up(damaged)
    assert len(names(folder_of(place))) == 1


def test_backup_on_a_disk_that_gets_full_leaves_nothing_behind(db, place, monkeypatch):
    def full_disk(source, target, *arguments):
        target.write_bytes(b"a part")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(backups, "_copy_log", full_disk)
    with pytest.raises(HashtrailError, match="could not be saved in .*: No space left on device"):
        back_up(db)
    assert names(folder_of(place)) == []
    assert "No space left" in back_up_if_due(db) and names(folder_of(place)) == []


@pytest.fixture
def other_disk(place, monkeypatch) -> Path:
    """A folder to which files can only be copied, as to another disk."""
    (place / "usb").mkdir()
    rename = Path.rename

    def rename_on_one_disk(file, target):
        if (place / "usb") in Path(target).parents and (place / "usb") not in file.parents:
            raise OSError(errno.EXDEV, "Cross-device link")
        return rename(file, target)

    monkeypatch.setattr(Path, "rename", rename_on_one_disk)
    return place / "usb"


def test_backup_on_another_disk_is_the_same(db, place, other_disk):
    backup = choose_folder(db, other_disk)
    with closing(open_catalog(backup.catalog)) as copy:
        assert catalog_state(copy, "data") == catalog_state(db, "data")
    assert not list(place.glob("*.unfinished*")) and names(other_disk) == ["hashtrail.backups"]


def test_backup_that_is_damaged_on_its_way_to_another_disk_does_not_count(db, place, other_disk, monkeypatch):
    def copy_with_a_bad_cable(source, copy, *arguments):
        content = bytearray(source.read())
        content[len(content) // 2] ^= 1
        copy.write(content)

    monkeypatch.setattr(backups.shutil, "copyfileobj", copy_with_a_bad_cable)
    before = names(place)
    with pytest.raises(HashtrailError, match="was damaged while it was written to .*usb"):
        choose_folder(db, other_disk)
    assert names(other_disk) == [] and set(names(place)) - set(before) == {"catalog.db.backups.json"}


def test_unfinished_backup_is_no_backup_and_disappears_after_a_day(db, place):
    # hashtrail was killed while it made the very first one, or the battery was empty.
    left_over = folder_of(place) / f"hashtrail-{'0' * 32}.unfinished"
    write_files(left_over, {"catalog.db": "half of it", "catalog.db-journal": "x"})
    copy = place / f"hashtrail-{'1' * 32}.unfinished"  # next to the catalog
    write_files(place, {copy.name: "half of it", f"{copy.name}-journal": "x", "my own.unfinished": "x"})
    write_files(place, {f"hashtrail-{'2' * 32}.unfinished-wal": "x"})  # it was killed while it went back to a backup
    now = datetime.now().timestamp()
    os.utime(left_over, (now, now))
    os.utime(copy, (now, now))
    assert look_at_backups(db).backups == ()
    backup = back_up(db)
    assert backup.folder.parent == folder_of(place)
    assert left_over.exists() and copy.exists()  # another program may be making it right now
    os.utime(left_over, (now - 90_000, now - 90_000))
    os.utime(copy, (now - 90_000, now - 90_000))
    back_up(db)
    assert not left_over.exists() and len(look_at_backups(db).backups) == 2
    assert [name for name in names(place) if "unfinished" in name] == ["my own.unfinished"]


def test_backups_never_replace_each_other(db, place):
    made = [back_up(db) for _ in range(3)]  # within a second
    assert len({backup.folder for backup in made}) == 3
    assert [backup.folder for backup in look_at_backups(db).backups] == [backup.folder for backup in reversed(made)]


def test_silent_disk_does_not_hold_up_anything(db, place, monkeypatch):
    (place / "nas").mkdir()
    choose_folder(db, place / "nas")
    monkeypatch.setattr(backups, "ask_disk", lambda ask, folder, if_silent: if_silent)
    with pytest.raises(HashtrailError, match="doesn't answer"):
        back_up(db)
    assert look_at_backups(db).backups == ()


# --- on the command line -------------------------------------------------------------------


@pytest.fixture
def run(tmp_path):
    def run(*arguments, exit_code=0):
        result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "cat/catalog.db"), *map(str, arguments)])
        assert result.exit_code == exit_code, result.output
        return result

    return run


def test_scans_and_imports_make_a_backup(run, tmp_path):
    write_files(tmp_path / "data", {"a.txt": "a"})
    result = run("scan", tmp_path / "data")
    assert "hashtrail backup" not in result.output  # nothing to worry about
    [backup] = names(tmp_path / "cat/hashtrail.backups")
    listed = json.loads(run("backup", "-f", "json").stdout)
    assert [entry["folder"] for entry in listed] == [str(tmp_path / "cat/hashtrail.backups" / backup)]
    text = run("backup").stdout
    assert "once a day" in text and "There is 1 backup" in text and "on the same disk" in text
    assert "a.txt" in run("export", "data").stdout

    (tmp_path / "old.sha256").write_text(f"{'ab' * 32}  /share/x.pdf\n")
    shutil.rmtree(tmp_path / "cat")
    run("import", tmp_path / "old.sha256", "--root", "nas", "--prefix", "/share")
    assert len(names(tmp_path / "cat/hashtrail.backups")) == 1


def test_scan_succeeds_even_if_no_backup_is_possible(run, tmp_path):
    write_files(tmp_path / "data", {"a.txt": "a"})
    (tmp_path / "disks/usb").mkdir(parents=True)
    run("scan", tmp_path / "data")
    assert "saved in" in run("backup", "--folder", tmp_path / "disks/usb").stdout
    unplug(tmp_path / "disks/usb")
    let_time_pass(tmp_path / "cat", folder=tmp_path / "unplugged usb/hashtrail.backups")
    write_files(tmp_path / "data", {"b.txt": "b"})
    result = run("scan", "data")
    assert "1 new, 1 unchanged files" in result.stdout and "Is its disk connected?" in result.stderr
    assert "Is its disk connected?" in run("backup").stdout


@needs_locked_files
def test_scan_succeeds_even_if_the_folder_with_the_backups_cannot_be_read(run, tmp_path):
    write_files(tmp_path / "data", {"a.txt": "a"})
    run("scan", tmp_path / "data")
    let_time_pass(tmp_path / "cat")
    write_files(tmp_path / "data", {"b.txt": "b"})
    (tmp_path / "cat/hashtrail.backups").chmod(0)
    try:
        result = run("scan", "data")
        assert "1 new, 1 unchanged files" in result.stdout and "Permission denied" in result.stderr
    finally:
        (tmp_path / "cat/hashtrail.backups").chmod(0o700)


@pytest.mark.parametrize("error", [OSError(5, "Input/output error"), sqlite3.OperationalError("disk I/O error")])
def test_new_backup_counts_even_if_old_ones_cannot_be_looked_at(db, place, monkeypatch, error):
    def fail(*arguments):
        raise error

    monkeypatch.setattr(backups, "_worth_keeping", fail)  # e.g. the disk was unplugged right after the backup
    assert back_up_if_due(db) == ""
    assert read_status(place / "catalog.db").made_at and len(names(folder_of(place))) == 1


def test_backup_command(run, tmp_path):
    write_files(tmp_path / "data", {"a.txt": "a"})
    run("scan", tmp_path / "data")
    assert "are saved in" in run("backup", "now").stdout
    assert "makes no backups" in run("backup", "off").stdout and "There are 2 backups" in run("backup", "on").stdout
    refused = run("backup", "off", "--folder", tmp_path, exit_code=1)
    assert "Either choose a folder" in str(refused.exception)


@pytest.mark.parametrize("problem", ["gone", "empty", "new"])
def test_command_line_mentions_the_backups_if_the_catalog_was_lost(run, tmp_path, problem):
    """Everything seems to be lost, and the history is right there."""
    catalog = tmp_path / "cat/catalog.db"
    write_files(tmp_path / "data", {"a.txt": "a"})
    run("scan", tmp_path / "data")
    for file in catalog.parent.glob("catalog.db*"):
        file.unlink()
    if problem != "gone":
        catalog.write_bytes(b"")  # e.g. after the disk was full
    run("background", "run")
    assert catalog.exists() == (problem != "gone") and (problem == "gone" or catalog.stat().st_size == 0)  # so the window offers them
    if problem == "new":
        open_catalog(catalog).close()
    for command in (["roots"], ["backup"]):
        result = CliRunner().invoke(app, ["--catalog", str(catalog), *command])
        said = f"{result.output} {result.exception or ''}"
        assert "hashtrail backup --restore last" in said and "the newest one from" in said
    assert "The catalog is as it was" in run("backup", "--restore", "last").output
    assert "hashtrail backup --restore" not in run("roots").output
    run("forget", "data", "--yes")  # now it is empty, too, but nothing was lost
    assert "hashtrail backup --restore" not in run("roots").output and find_backups_if_lost(catalog) == []


def test_catalog_that_is_a_link(tmp_path):
    """SQLite writes next to the file that the link leads to. If anything else was next to the link, it would not fit together."""
    link, real = tmp_path / "home/catalog.db", tmp_path / "disk/real.db"
    for folder in (link.parent, real.parent):
        folder.mkdir()

    def call(*arguments, catalog=link):
        result = CliRunner().invoke(app, ["--catalog", str(catalog), *map(str, arguments)])
        assert result.exit_code == 0, (result.output, result.exception)
        return result.output

    write_files(tmp_path / "data", {"a.txt": "a"})
    call("scan", tmp_path / "data", catalog=real)
    link.symlink_to(real)
    (real.parent / "hashtrail.log.jsonl").rename(link.parent / "hashtrail.log.jsonl")  # as version 1.0.0 did it
    before = (link.parent / "hashtrail.log.jsonl").read_bytes()
    call("backup", "now")
    assert find_backups(real)[0].log.read_bytes().startswith(before)  # nothing is missing in the log
    assert "off" not in call("backup") and "makes no backups" in call("backup", "off")
    assert not read_status(real).is_on
    assert "The catalog is as it was" in call("backup", "--restore", "last")
    assert (link.parent / "hashtrail.log.jsonl").read_bytes() == before and len(list(link.parent.iterdir())) == 2


def test_background_job_makes_a_backup_too(run, tmp_path):
    # Nobody has to open the window for that. It also tries again if the disk was not connected before.
    write_files(tmp_path / "data", {"a.txt": "a"})
    run("scan", tmp_path / "data")
    let_time_pass(tmp_path / "cat")
    with closing(open_catalog(tmp_path / "cat/catalog.db")) as db:
        rename_root(db, require_root(db, "data"), "laptop")
    assert run("background", "run").output == ""
    assert len(names(tmp_path / "cat/hashtrail.backups")) == 2
