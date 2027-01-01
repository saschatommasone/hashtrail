"""Tests of going back to a backup of the catalog. (The window's part is in test_backups_dialog.py.)"""

import json
import os
import random
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hashtrail import restoring
from hashtrail.backups import Backup, _has_everything, back_up, choose_folder, find_backups, list_backups, look_at_backups
from hashtrail.catalog.database import open_catalog
from hashtrail.catalog.lock import CatalogBusy, catalog_lock
from hashtrail.catalog.roots import forget_root, rename_root, require_root
from hashtrail.catalog.scans import list_scans
from hashtrail.cli import app
from hashtrail.errors import HashtrailError
from hashtrail.logging_setup import configure_logging
from hashtrail.restoring import find_backup, restore

from helpers import catalog_state, scan_tree, unplug, write_files


@pytest.fixture
def catalog(tmp_path) -> Path:
    """A catalog with a log, a backup from after its first scan, and one more scan after that."""
    catalog = tmp_path / "catalog.db"
    with closing(open_catalog(catalog)) as db:
        configure_logging(tmp_path / "hashtrail.log.jsonl")
        write_files(tmp_path / "data", {"a": "first", "b": "b"})
        scan_tree(db, tmp_path / "data", "data")
        back_up(db)
        write_files(tmp_path / "data", {"a": "changed since", "c": "c"})
        scan_tree(db, tmp_path / "data", "data")
    return catalog


def everything_in(catalog: Path) -> list:
    """All that is in a catalog, apart from the counter of scans."""
    with closing(open_catalog(catalog)) as db:
        tables = ("root", "scan", "content", "folder", "file_version", "unreadable")
        return [[tuple(row) for row in db.execute(f"SELECT * FROM {table}")] for table in tables]


def damage(catalog: Path, how: str) -> None:
    for ending in ("-wal", "-shm"):
        catalog.with_name(catalog.name + ending).unlink(missing_ok=True)
    if how == "gone":
        catalog.unlink()
        return
    content = bytearray(catalog.read_bytes())
    start = 0 if how == "beginning" else 4096
    content[start : start + 8192] = b"\xa5" * 8192
    catalog.write_bytes(content)


def test_there_and_back_again(catalog, tmp_path):
    now, log_before = everything_in(catalog), (tmp_path / "hashtrail.log.jsonl").read_bytes()
    [backup] = find_backups(catalog)
    then = everything_in_backup(backup.catalog, tmp_path)
    restored = restore(catalog, backup)
    assert everything_in(catalog) == then != now
    assert (tmp_path / "hashtrail.log.jsonl").read_bytes().startswith(log_before)  # the log stays, and goes on
    assert restored.saved_as.parent == tmp_path / "hashtrail.backups"
    restore(catalog, find_backup(catalog, str(restored.saved_as)))
    assert everything_in(catalog) == now
    assert not list(tmp_path.glob("*.unfinished*"))


def everything_in_backup(file: Path, tmp_path: Path) -> list:
    """Without changing the backup itself."""
    copy = tmp_path / "copy of a backup.db"
    shutil.copyfile(file, copy)
    return everything_in(copy)


@pytest.mark.parametrize("state", ["healthy", "root removed", "beginning", "middle", "gone"])
def test_numbers_of_scans_are_not_used_again(catalog, tmp_path, state):
    """The log already has a scan 2. If the catalog can't tell its last number anymore, its backups can."""
    with closing(open_catalog(catalog)) as db:
        back_up(db)
        if state == "root removed":  # together with all its scans
            forget_root(db, require_root(db, "data"))
    if state not in ("healthy", "root removed"):
        damage(catalog, state)
    restore(catalog, find_backups(catalog)[-1])
    with closing(open_catalog(catalog)) as db:
        assert [scan["id"] for scan in list_scans(db)] == [1]
        assert scan_tree(db, tmp_path / "data", "data").scan_id == 3


def test_open_window_goes_on_with_the_same_catalog(catalog, tmp_path):
    """If a healthy catalog was replaced as a file, an open window would go on writing to the old one, and that would be lost."""
    [backup] = find_backups(catalog)
    with closing(open_catalog(catalog)) as window:
        assert len(list_scans(window)) == 2
        file_before = catalog.stat().st_ino
        restore(catalog, backup)
        assert catalog.stat().st_ino == file_before
        assert [scan["id"] for scan in list_scans(window)] == [1]  # it sees the older state
        number = scan_tree(window, tmp_path / "data", "data").scan_id
    with closing(open_catalog(catalog)) as db:
        assert sorted(scan["id"] for scan in list_scans(db)) == [1, number]


@pytest.mark.parametrize("how", ["beginning", "middle", "gone"])
def test_catalog_that_is_damaged_or_gone(catalog, tmp_path, how):
    [backup] = find_backups(catalog)
    then = everything_in_backup(backup.catalog, tmp_path)
    damage(catalog, how)
    damaged = catalog.read_bytes() if how != "gone" else None
    restored = restore(catalog, backup)
    assert everything_in(catalog) == then
    if how == "gone":
        assert restored.saved_as is None
    else:
        assert restored.saved_as.name.endswith("-damaged.db") and restored.saved_as.read_bytes() == damaged
    with closing(open_catalog(catalog)) as db:
        assert scan_tree(db, tmp_path / "data", "data").scan_id > (1 if how == "gone" else 0)
        assert look_at_backups(db).backups


def test_backups_are_listed_although_the_catalog_is_damaged(catalog):
    damage(catalog, "middle")
    with closing(sqlite3.connect(catalog)) as db:
        db.row_factory = sqlite3.Row
        assert len(look_at_backups(db).backups) == 1


@pytest.mark.parametrize("how", ["beginning", "middle", "empty", "no catalog"])
def test_damaged_backup_changes_nothing(catalog, tmp_path, how):
    [backup] = find_backups(catalog)
    if how == "empty":
        backup.catalog.write_bytes(b"")
    elif how == "no catalog":
        backup.catalog.unlink()
        with closing(sqlite3.connect(backup.catalog)) as other:
            other.execute("CREATE TABLE somebody_elses (x)")
    else:
        damage(backup.catalog, how)
    before, files = everything_in(catalog), sorted(os.listdir(tmp_path))
    with pytest.raises(HashtrailError, match="damaged|wasn't possible"):
        restore(catalog, backup)
    assert everything_in(catalog) == before and sorted(os.listdir(tmp_path)) == files


def test_nothing_happens_during_a_scan_or_without_space(catalog, monkeypatch):
    before, [backup] = everything_in(catalog), find_backups(catalog)
    with closing(open_catalog(catalog)) as db, catalog_lock(db), pytest.raises(CatalogBusy):
        restore(catalog, backup)
    monkeypatch.setattr(restoring.shutil, "disk_usage", lambda folder: shutil._ntuple_diskusage(10, 10, 0))
    with pytest.raises(HashtrailError, match="There isn't enough space"):
        restore(catalog, backup)
    assert everything_in(catalog) == before


def test_current_state_is_saved_somewhere_else_if_no_backup_is_possible(catalog, tmp_path):
    (tmp_path / "disks/usb").mkdir(parents=True)
    with closing(open_catalog(catalog)) as db:
        choose_folder(db, tmp_path / "disks/usb")
    [backup] = find_backups(catalog)
    kept = tmp_path / "kept"
    shutil.copytree(backup.folder, kept / backup.folder.name)
    unplug(tmp_path / "disks/usb")
    assert find_backups(catalog) == []
    now = everything_in(catalog)
    restored = restore(catalog, list_backups(kept, "catalog.db")[0])
    assert "before-going-back-to-a-backup" in restored.saved_as.name and everything_in(restored.saved_as) == now


def test_reader_is_not_disturbed(catalog):
    [backup] = find_backups(catalog)
    with closing(open_catalog(catalog)) as reader:
        rows = reader.execute("SELECT id FROM file_version ORDER BY id")
        first = next(rows)[0]
        restore(catalog, backup)
        assert [first, *(row[0] for row in rows)] == [1, 2, 3, 4]  # as it was when the question was asked
        assert reader.execute("SELECT COUNT(*) FROM file_version").fetchone()[0] == 2


def test_backup_that_was_opened_and_not_closed(catalog, tmp_path):
    """What a scan has added to a backup is in a second file next to it, as long as the backup is open, or if hashtrail was killed."""
    [backup] = find_backups(catalog)
    with closing(open_catalog(backup.catalog)) as opened:
        write_files(tmp_path / "more", {"x": "x"})
        scan_tree(opened, tmp_path / "more", "more")
        files = {file.name: file.read_bytes() for file in backup.folder.iterdir() if not file.name.endswith("-shm")}
        assert files["catalog.db-wal"]
        restore(catalog, backup)
        assert {file.name: file.read_bytes() for file in backup.folder.iterdir() if not file.name.endswith("-shm")} == files
    with closing(open_catalog(catalog)) as db:
        assert set(catalog_state(db, "more")) == {"x"} and set(catalog_state(db, "data")) == {"a", "b"}
    assert not list(tmp_path.glob("*.unfinished*"))


def test_on_a_new_computer(catalog, tmp_path):
    """The disk with the catalog has broken. Only the backups on another disk are left, and nothing says where they are."""
    (tmp_path / "usb").mkdir()
    with closing(open_catalog(catalog)) as db:
        backup = choose_folder(db, tmp_path / "usb")
    then = everything_in(catalog)
    for number, place in enumerate([backup.folder, f"{backup.folder}/", backup.folder.parent]):
        new_catalog = tmp_path / f"new computer {number}/.hashtrail/catalog.db"
        result = CliRunner().invoke(app, ["--catalog", str(new_catalog), "backup", "--restore", str(place)])
        assert result.exit_code == 0, result.output
        assert everything_in(new_catalog) == then
        assert (new_catalog.parent / "hashtrail.log.jsonl").read_bytes().startswith(backup.log.read_bytes())
    with pytest.raises(HashtrailError, match="There is no backup of a catalog with the name catalog.db in"):
        find_backup(new_catalog, str(tmp_path / "usb"))
    # From now on, the backups can go on in the same folder.
    with closing(open_catalog(new_catalog)) as db:
        assert choose_folder(db, tmp_path / "usb").folder.parent == backup.folder.parent


class ConnectionOnFullDisk(sqlite3.Connection):
    def backup(self, target, **options) -> None:
        error = sqlite3.OperationalError("database or disk is full")
        error.sqlite_errorcode = sqlite3.SQLITE_FULL
        raise error


def test_healthy_catalog_is_never_replaced_as_a_file(catalog, tmp_path, monkeypatch):
    """If the disk is full, nothing changes. An open window must not go on writing to a file that isn't the catalog anymore."""
    [backup] = find_backups(catalog)
    before, connect, replace_content = everything_in(catalog), sqlite3.connect, restoring._replace_content

    def replace_on_full_disk(*files) -> None:
        with monkeypatch.context() as full:
            full.setattr(sqlite3, "connect", lambda *args, **options: connect(*args, **options, factory=ConnectionOnFullDisk))
            replace_content(*files)

    monkeypatch.setattr(restoring, "_replace_content", replace_on_full_disk)
    with closing(open_catalog(catalog)) as window:
        with pytest.raises(HashtrailError, match="It wasn't possible to go back to the backup: .*full"):
            restore(catalog, backup)
        write_files(tmp_path / "data", {"d": "scanned by the window"})
        scan_tree(window, tmp_path / "data", "data")
    now = everything_in(catalog)
    assert now[0] == before[0] and len(now[1]) == len(before[1]) + 1
    assert not list(tmp_path.glob("*.unfinished*"))


def test_log_that_is_gone_comes_back(catalog, tmp_path):
    [backup] = find_backups(catalog)
    (tmp_path / "hashtrail.log.jsonl").unlink()
    restore(catalog, backup)
    events = [json.loads(line)["event"] for line in (tmp_path / "hashtrail.log.jsonl").read_text().splitlines()]
    assert events[0] == "root.created" and events[-1] == "backup.restored"


def test_log_that_is_gone_comes_back_on_the_command_line(catalog, tmp_path):
    log_file = tmp_path / "hashtrail.log.jsonl"
    [backup] = find_backups(catalog)
    log_file.unlink()
    result = CliRunner().invoke(app, ["--catalog", str(catalog), "backup", "--restore", "last"])
    assert result.exit_code == 0, result.output
    assert log_file.read_bytes().startswith(backup.log.read_bytes())
    assert json.loads(log_file.read_text().splitlines()[-1])["event"] == "backup.restored"  # and it goes on


@pytest.mark.parametrize("seed", range(15))
def test_no_history_is_ever_lost(tmp_path, seed):
    """Whatever somebody does, and however often they go back: all that ever was in the catalog is still in one of the backups."""
    rng = random.Random(seed)
    catalog, states = tmp_path / "catalog.db", tmp_path / "states"
    states.mkdir()
    write_files(tmp_path / "data", {"always": "there"})
    for step in range(14):
        with closing(open_catalog(catalog)) as db:
            action = rng.choice(["scan", "scan", "scan", "rename", "forget", "backup"])
            if action == "rename" and db.execute("SELECT 1 FROM root WHERE name = 'data'").fetchone():
                rename_root(db, require_root(db, "data"), f"data {step}")
            elif action == "forget" and (root := db.execute("SELECT name FROM root").fetchone()):
                forget_root(db, require_root(db, root[0]))
            else:
                write_files(tmp_path / "data", {rng.choice("abc"): f"content {step}"})
                scan_any(db, tmp_path / "data")
            if action == "backup":
                back_up(db)
        backups = find_backups(catalog)
        if backups and rng.random() < 0.4:
            shutil.copyfile(catalog, states / f"{step}.db")
            restore(catalog, rng.choice(backups))
    with closing(open_catalog(catalog)) as db:
        back_up(db)
    for state in states.iterdir():
        folder = states / f"folder {state.stem}"
        folder.mkdir()
        shutil.move(state, folder / "catalog.db")
        then = Backup(folder, find_backups(catalog)[0].made_at, 1, folder / "catalog.db")
        assert any(_has_everything(backup, then) for backup in find_backups(catalog))


def scan_any(db, folder: Path) -> None:
    """Scan the folder, whatever its root is called now."""
    row = db.execute("SELECT name FROM root").fetchone()
    scan_tree(db, folder, row[0] if row else "data", allow_mass_removal=True)


def test_command(catalog, tmp_path):
    def run(*arguments, exit_code=0):
        result = CliRunner().invoke(app, ["--catalog", str(catalog), "backup", *arguments])
        assert result.exit_code == exit_code, result.output
        return result.stdout

    [backup] = find_backups(catalog)
    with pytest.raises(HashtrailError, match="There is no backup 'typo'. The newest one is"):
        find_backup(catalog, "typo")
    assert "The catalog is as it was on" in run("--restore", backup.folder.name)
    with closing(open_catalog(catalog)) as db:
        assert set(catalog_state(db, "data")) == {"a", "b"}
    damage(catalog, "beginning")
    assert "-damaged.db" in run("--restore", "last")
    with closing(open_catalog(catalog)) as db:
        assert set(catalog_state(db, "data")) == {"a", "b", "c"}  # the last one is from right before
    with pytest.raises(HashtrailError, match="can't be combined"):
        CliRunner().invoke(app, ["--catalog", str(catalog), "backup", "now", "--restore", "last"], catch_exceptions=False)
    with pytest.raises(HashtrailError, match="There are no backups"):
        find_backup(tmp_path / "other/catalog.db", "last")
