"""Tests for the catalog's tables and queries."""

import os
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from hashtrail.catalog import database, files, scans
from hashtrail.catalog.database import NoCatalogYet, open_catalog, save_copy
from hashtrail.catalog.lock import CatalogBusy, catalog_lock
from hashtrail.catalog.roots import (
    create_root,
    default_root_name,
    forget_root,
    get_root,
    known_names,
    relocate_root,
    rename_root,
    require_root,
    root_summaries,
    suggest_root_name,
    suggest_similar_name,
)
from hashtrail.catalog.schema import SCHEMA_VERSION
from hashtrail.errors import HashtrailError

from helpers import catalog_state, scan_tree, two_ways_to_write, write_files

HASH_A = bytes(32)
HASH_B = bytes([1] * 32)


def test_new_catalog_gets_the_current_schema(tmp_path):
    db = open_catalog(tmp_path / "catalog.db")
    assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    db.close()
    # Opening it again must not try to create the tables a second time.
    open_catalog(tmp_path / "catalog.db").close()


def test_catalog_in_unknown_format_is_refused(tmp_path):
    path = tmp_path / "catalog.db"
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA user_version = 99")
    connection.close()
    with pytest.raises(HashtrailError, match="format 99"):
        open_catalog(path)


OLD_SCHEMA = """
CREATE TABLE root (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, path TEXT NOT NULL, host TEXT, created_at TEXT NOT NULL);
CREATE TABLE scan (id INTEGER PRIMARY KEY, root_id INTEGER NOT NULL REFERENCES root (id), subtree TEXT NOT NULL,
    kind TEXT NOT NULL, source TEXT NOT NULL, status TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT, stats TEXT);
CREATE TABLE content (id INTEGER PRIMARY KEY, sha256 BLOB NOT NULL UNIQUE, size INTEGER);
CREATE TABLE folder (id INTEGER PRIMARY KEY, root_id INTEGER NOT NULL REFERENCES root (id), path TEXT NOT NULL, UNIQUE (root_id, path));
CREATE TABLE file_version (id INTEGER PRIMARY KEY, folder_id INTEGER NOT NULL REFERENCES folder (id), name TEXT NOT NULL,
    content_id INTEGER NOT NULL REFERENCES content (id), mtime_ns INTEGER, inode INTEGER,
    added_in_scan_id INTEGER NOT NULL REFERENCES scan (id), removed_in_scan_id INTEGER REFERENCES scan (id));
CREATE INDEX file_version_current ON file_version (folder_id, name) WHERE removed_in_scan_id IS NULL;
CREATE INDEX file_version_content ON file_version (content_id);
CREATE INDEX file_version_inode ON file_version (inode);
CREATE INDEX scan_root ON scan (root_id);
PRAGMA user_version = 1;
"""


def test_catalog_of_the_oldest_format_is_upgraded(tmp_path):
    path = tmp_path / "catalog.db"
    connection = sqlite3.connect(path)
    connection.executescript(OLD_SCHEMA)
    connection.executescript(
        f"""
        INSERT INTO root VALUES (1, 'pool', '/mnt/pool', 'nas', '2025-01-01T00:00:00+00:00');
        INSERT INTO scan VALUES (1, 1, '', 'scan', '/mnt/pool', 'complete', '2025-01-01T00:00:00+00:00', NULL, NULL);
        INSERT INTO content VALUES (1, x'{HASH_A.hex()}', 5), (2, x'{HASH_B.hex()}', 6);
        INSERT INTO folder VALUES (1, 1, 'U\u0308bersicht');
        INSERT INTO file_version VALUES (1, 1, 'O\u0308l.jpg', 1, 111, 42, 1, NULL);
        -- The same file twice, as two scans at the same time could record it:
        INSERT INTO file_version VALUES (2, 1, 'twice.txt', 1, 111, 43, 1, NULL), (3, 1, 'twice.txt', 2, 112, 43, 1, NULL);
        """
    )
    connection.close()

    db = open_catalog(path)
    assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    # Umlauts are written the usual way now, and of the two records only the newer one is left.
    assert catalog_state(db, "pool") == {"\u00dcbersicht/\u00d6l.jpg": HASH_A, "\u00dcbersicht/twice.txt": HASH_B}
    upgraded = [row[0] for row in db.execute("SELECT sql FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL ORDER BY name")]
    db.close()

    # An upgraded catalog has the same indexes as a new one.
    new = open_catalog(tmp_path / "new.db")
    expected = [row[0] for row in new.execute("SELECT sql FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL ORDER BY name")]
    new.close()
    assert [" ".join(sql.split()) for sql in upgraded] == [" ".join(sql.split()) for sql in expected]


def test_opening_a_new_catalog_waits_for_another_program_that_is_creating_it(tmp_path):
    path = tmp_path / "catalog.db"
    other_program = sqlite3.connect(path, check_same_thread=False)
    other_program.execute("BEGIN IMMEDIATE")
    threading.Timer(0.2, other_program.rollback).start()
    open_catalog(path).close()  # failed at once: "database is locked"
    other_program.close()


def test_only_catalogs_are_opened(tmp_path):
    with pytest.raises(NoCatalogYet):
        open_catalog(tmp_path / "typo.db", must_exist=True)
    assert not (tmp_path / "typo.db").exists()

    text_file = tmp_path / "letter.txt"
    text_file.write_text("Dear all, this is not a database. " * 50)
    with pytest.raises(HashtrailError, match="not a hashtrail catalog"):
        open_catalog(text_file)
    other_database = tmp_path / "other.db"
    connection = sqlite3.connect(other_database)
    connection.execute("CREATE TABLE songs (title TEXT)")
    connection.close()
    before = other_database.read_bytes()
    with pytest.raises(HashtrailError, match="another program"):
        open_catalog(other_database)
    assert other_database.read_bytes() == before  # it wasn't changed in any way


def test_roots_can_be_created_found_and_relocated(db):
    root = create_root(db, "pool", Path("/mnt/pool"), "nas")
    assert get_root(db, "pool") == root

    moved = relocate_root(db, root, Path("/Volumes/pool"), "laptop")
    assert get_root(db, "pool") == moved
    assert moved.id == root.id

    assert get_root(db, "unknown") is None
    with pytest.raises(HashtrailError, match="no root named"):
        require_root(db, "unknown")


def test_content_size_is_filled_in_once_known(db):
    content_id = files.get_or_create_content_id(db, HASH_A, None)
    assert files.get_or_create_content_id(db, HASH_A, 10) == content_id
    assert db.execute("SELECT size FROM content").fetchone()[0] == 10
    assert files.get_or_create_content_id(db, HASH_B, 3) != content_id


def test_versions_are_current_until_removed(db):
    root = create_root(db, "pool", Path("/mnt/pool"), "nas")
    first_scan = scans.start_scan(db, root.id, "", "scan", "/mnt/pool", "2026-01-01T00:00:00+00:00")
    folder_id = files.get_or_create_folder_id(db, root.id, "photos")
    content_id = files.get_or_create_content_id(db, HASH_A, 5)
    files.add_file_version(db, folder_id, "a.jpg", content_id, 111, 42, 1, first_scan)

    current = files.current_files_in_folder(db, folder_id)
    assert list(current) == ["a.jpg"]
    assert current["a.jpg"].sha256 == HASH_A
    assert files.current_file_count_by_folder(db, root.id) == {"photos": 1}
    assert root_summaries(db)[0]["files"] == 1

    # Same inode, size and mtime: that seems to be the same file.
    assert files.find_same_file(db, root.id, 42, 5, 111) == [(current["a.jpg"].version_id, "photos", "a.jpg", HASH_A)]
    assert files.find_same_file(db, root.id, 42, 5, 222) == []

    second_scan = scans.start_scan(db, root.id, "", "scan", "/mnt/pool", "2026-01-02T00:00:00+00:00")
    files.mark_versions_removed(db, [current["a.jpg"].version_id], second_scan)
    assert files.current_files_in_folder(db, folder_id) == {}
    assert files.current_file_count_by_folder(db, root.id) == {}


def test_scans_can_be_found_by_id_or_date(db):
    root = create_root(db, "pool", Path("/mnt/pool"), "nas")
    first = scans.start_scan(db, root.id, "", "scan", "x", "2026-01-15T10:00:00+00:00")
    second = scans.start_scan(db, root.id, "", "scan", "x", "2026-01-25T10:00:00+00:00")
    scans.finish_scan(db, first, scans.COMPLETE, {"added": 3})

    assert scans.resolve_scan_reference(db, root.id, str(second)) == second
    assert scans.resolve_scan_reference(db, root.id, "2026-01-20") == first
    assert scans.resolve_scan_reference(db, root.id, "2026-01-30") == second
    with pytest.raises(HashtrailError):
        scans.resolve_scan_reference(db, root.id, "2025-01-01")

    listed = scans.list_scans(db, root.id)
    assert [scan["id"] for scan in listed] == [first, second]
    assert listed[0]["status"] == scans.COMPLETE
    assert listed[0]["added"] == 3


def test_scans_left_running_count_as_aborted(db):
    root = create_root(db, "pool", Path("/mnt/pool"), "nas")
    scans.start_scan(db, root.id, "", "scan", "x", "2026-01-18T10:00:00+00:00")
    scans.abort_interrupted_scans(db, root.id)
    assert scans.list_scans(db)[0]["status"] == scans.ABORTED


def test_root_names_must_be_usable_in_commands(db):
    create_root(db, "pool", Path("/mnt/pool"), "nas")
    for name in ("", " ", "a:b"):
        with pytest.raises(HashtrailError):
            create_root(db, name, Path("/mnt/other"), "nas")
    with pytest.raises(HashtrailError, match="Did you mean 'pool'"):
        require_root(db, "pol")


def test_new_roots_get_names_that_tell_them_apart(monkeypatch):
    pictures = Path("/Volumes/usb2/Bilder")
    assert suggest_root_name(pictures, taken=[]) == "Bilder"
    assert suggest_root_name(pictures, taken=["Bilder"]) == "usb2-Bilder"
    assert suggest_root_name(pictures, taken=["Bilder", "usb2-Bilder"]) == "Bilder-2"
    assert suggest_root_name(pictures, taken=["Bilder"], host="ssh://admin@qnap:2222") == "qnap-Bilder"
    assert suggest_root_name(pictures, taken=["Bilder"], host="ssh://[fe80::1]") == "fe80--1-Bilder"
    assert suggest_root_name(Path("/usb/Bilder "), taken=["Bilder"]) == "usb-Bilder"  # nobody would see the space
    from_finder, typed = two_ways_to_write("Bücher")
    assert suggest_root_name(Path("/usb") / from_finder, taken=[typed]) == "usb-" + typed
    # The folder above a whole disk says nothing about it.
    monkeypatch.setattr("os.path.ismount", lambda folder: True)
    assert suggest_root_name(Path("/Volumes/NO NAME"), taken=["NO NAME"]) == "NO NAME-2"


@pytest.mark.parametrize(
    ("wanted", "taken", "suggested"),
    [
        ("qnap", ["qnap"], "qnap-Docs"),  # the name of the device, for a second folder there
        ("qnap", ["qnap", "qnap-Docs"], "qnap-Docs-2"),
        ("qnap-docs", ["qnap-docs"], "qnap-docs-2"),  # not "qnap-docs-Docs"
    ],
)
def test_similar_name_if_the_wanted_one_is_taken(wanted, taken, suggested):
    assert suggest_similar_name(wanted, "Docs", taken) == suggested


def test_umlauts_in_root_names_can_be_typed_in_either_way(db):
    from_finder, typed = two_ways_to_write("Bücher")
    root = create_root(db, default_root_name(Path("/Volumes/usb") / from_finder), Path("/Volumes/usb/Bücher"), "laptop")
    assert root.name == typed
    assert get_root(db, from_finder) == get_root(db, typed) == root
    assert known_names(db, [from_finder]) == [typed]
    for name in (from_finder, typed):
        with pytest.raises(HashtrailError, match="already is a root"):
            create_root(db, name, Path("/Volumes/usb2/Bücher"), "laptop")
    assert rename_root(db, root, two_ways_to_write("Hörbücher")[0]).name == two_ways_to_write("Hörbücher")[1]


def test_root_names_that_were_stored_as_they_came(db):
    """Older versions did that, so a name can have the other kind of umlauts, or two names can look the same."""
    from_finder, typed = two_ways_to_write("Bücher")
    db.execute("INSERT INTO root (name, path, created_at) VALUES (?, '/one', '2026')", (from_finder,))
    assert require_root(db, typed).path == Path("/one") and known_names(db, [typed]) == [from_finder]
    db.execute("INSERT INTO root (name, path, created_at) VALUES (?, '/two', '2026')", (typed,))
    assert require_root(db, from_finder).path == Path("/one")
    assert require_root(db, typed).path == Path("/two")  # so that nobody removes the wrong one


def test_root_can_be_renamed(db, tmp_path):
    write_files(tmp_path / "a", {"x.txt": "x"})
    write_files(tmp_path / "b", {"y.txt": "y"})
    scan_tree(db, tmp_path / "a", "a")
    scan_tree(db, tmp_path / "b", "b")
    with pytest.raises(HashtrailError, match="already is a root named 'b'"):
        rename_root(db, require_root(db, "a"), "b")
    rename_root(db, require_root(db, "a"), "laptop")
    assert catalog_state(db, "laptop").keys() == {"x.txt"}


def test_forgetting_a_root_leaves_the_others_and_the_files_alone(db, tmp_path):
    write_files(tmp_path / "a", {"x.txt": "x", "shared.txt": "s"})
    write_files(tmp_path / "b", {"y.txt": "y", "shared.txt": "s"})
    scan_tree(db, tmp_path / "a", "a")
    scan_tree(db, tmp_path / "b", "b")

    copy = forget_root(db, require_root(db, "a"))
    assert get_root(db, "a") is None
    assert catalog_state(db, "b").keys() == {"y.txt", "shared.txt"}
    assert db.execute("SELECT COUNT(*) FROM content").fetchone()[0] == 2  # x is not needed anymore
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert (tmp_path / "a/x.txt").read_text() == "x"

    before = open_catalog(copy)  # the history isn't lost: this is the catalog as it was
    assert catalog_state(before, "a").keys() == {"x.txt", "shared.txt"} and catalog_state(before, "b") == catalog_state(db, "b")
    assert [scan["root"] for scan in scans.list_scans(before)] == ["a", "b"]
    before.close()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write everywhere")
def test_root_stays_if_its_history_cannot_be_saved(db, tmp_path):
    write_files(tmp_path / "a", {"x.txt": "x"})
    scan_tree(db, tmp_path / "a", "a")
    tmp_path.chmod(0o500)  # e.g. a full disk has the same effect
    try:
        with pytest.raises(HashtrailError, match="could not be saved"):
            forget_root(db, require_root(db, "a"))
    finally:
        tmp_path.chmod(0o700)
    assert catalog_state(db, "a").keys() == {"x.txt"} and len(scans.list_scans(db)) == 1
    assert not list(tmp_path.glob("*unfinished*"))


def test_copies_of_the_catalog_never_replace_each_other(db, tmp_path):
    write_files(tmp_path / "a", {"x.txt": "x"})
    scan_tree(db, tmp_path / "a", "a")
    copies = [save_copy(db, "before removing Fotos/alt & neu " + "x" * 300) for _ in range(3)]  # within one second
    assert len(set(copies)) == 3 and all(copy.is_file() for copy in copies)
    assert "before-removing-Fotos-alt-neu-xxx" in copies[0].name
    assert {path.name for path in tmp_path.glob("catalog-*")} == {copy.name for copy in copies}  # a single file each


def test_copy_on_a_full_disk_leaves_nothing_behind(db, tmp_path, monkeypatch):
    write_files(tmp_path / "data", {f"{number}.txt": str(number) for number in range(500)})
    scan_tree(db, tmp_path / "data", "data")
    connect = sqlite3.connect

    class FullDisk(sqlite3.Connection):
        def close(self):
            super().close()
            Path(f"{self.path}-journal").touch()  # on a disk that is really full, SQLite can't even delete this file

    def connect_on_a_full_disk(path):
        connection = connect(path, factory=FullDisk)
        connection.path = path
        connection.execute("PRAGMA max_page_count = 10")
        return connection

    monkeypatch.setattr(database.sqlite3, "connect", connect_on_a_full_disk)
    files_before = sorted(tmp_path.iterdir())
    with pytest.raises(HashtrailError, match="could not be saved in .*: database or disk is full"):
        forget_root(db, require_root(db, "data"))
    assert sorted(tmp_path.iterdir()) == files_before
    assert len(catalog_state(db, "data")) == 500


def test_number_of_a_removed_scan_is_not_used_again(db, tmp_path):
    # The log only knows the numbers. Before, "Show this scan in the log" also showed a scan of a removed root.
    for name in ("right", "wrong"):
        write_files(tmp_path / name, {"a.txt": name})
    assert [scan_tree(db, tmp_path / name, name).scan_id for name in ("right", "wrong", "wrong")] == [1, 2, 3]
    forget_root(db, require_root(db, "wrong"))
    assert scan_tree(db, tmp_path / "right", "right").scan_id == 4
    forget_root(db, require_root(db, "right"))
    assert scan_tree(db, tmp_path / "wrong", "wrong").scan_id == 5  # not even if there is no root at all


def test_numbers_of_scans_go_on_after_an_upgrade(db, tmp_path):
    write_files(tmp_path / "data", {"a.txt": "a"})
    for _ in range(3):
        scan_tree(db, tmp_path / "data", "data")
    db.executescript("DROP TABLE discarded_content; DROP TABLE discard;")
    db.executescript("DROP TABLE used_scan_ids; ALTER TABLE root DROP COLUMN note; ALTER TABLE root DROP COLUMN is_backup; PRAGMA user_version = 4;")
    upgraded = open_catalog(tmp_path / "catalog.db")
    root = require_root(upgraded, "data")
    assert scans.start_scan(upgraded, root.id, "", "scan", "x", "2026-12-26T10:00:00+00:00") == 4
    # An older version is still running, and doesn't know that its scans have to be counted.
    upgraded.execute("INSERT INTO scan VALUES (5, ?, '', 'scan', 'x', 'complete', '2026-12-26T11:00:00+00:00', NULL, NULL)", (root.id,))
    assert scans.start_scan(upgraded, root.id, "", "scan", "x", "2026-12-26T12:00:00+00:00") == 6
    upgraded.close()


def test_name_of_a_copy_is_short_enough_for_every_disk(db):
    # Linux counts bytes: a root with a long Chinese name couldn't be removed there.
    for name in ("写真" * 60, "Ü" * 200, "𠀀" * 100):
        copy = save_copy(db, f"before removing {name}")
        assert copy.is_file() and len(copy.name.encode()) < 250 and name[0] in copy.name


@pytest.mark.parametrize("knows_hard_links", [True, False])
def test_copy_never_replaces_another_one(db, tmp_path, monkeypatch, knows_hard_links):
    # Two programs can make one in the same second, e.g. if both begin to upgrade the catalog.
    def not_supported(*arguments):
        raise OSError(45, "Operation not supported")

    if not knows_hard_links:  # e.g. on a FAT disk
        monkeypatch.setattr(database.os, "link", not_supported)
    monkeypatch.setattr(database, "datetime", SimpleNamespace(now=lambda: datetime.fromisoformat("2026-12-26 12:00:00")))
    first = tmp_path / "catalog-2026-12-26-120000-x.db"
    first.write_bytes(b"the one of another program")
    assert [save_copy(db, "x").name for _ in range(2)] == ["catalog-2026-12-26-120000-x-2.db", "catalog-2026-12-26-120000-x-3.db"]
    assert first.read_bytes() == b"the one of another program" and not list(tmp_path.glob("*unfinished*"))


def test_root_without_history_leaves_no_copy(db, tmp_path):
    forget_root(db, create_root(db, "never-scanned", tmp_path / "x", host=None))
    assert not list(tmp_path.glob("catalog-*"))


def test_only_one_scan_at_a_time(db, tmp_path):
    write_files(tmp_path / "a", {"x.txt": "x"})
    other_connection = open_catalog(tmp_path / "catalog.db")
    with catalog_lock(other_connection):
        with pytest.raises(CatalogBusy):
            scan_tree(db, tmp_path / "a", "a")
        assert get_root(db, "a") is None  # nothing was started
    assert scan_tree(db, tmp_path / "a", "a").stats.added == 1  # free again
    other_connection.close()
