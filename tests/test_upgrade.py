"""Tests for upgrading the catalog of an older version (MIGRATIONS in catalog/schema.py): nothing in it may get lost or change.

The catalogs here are made without hashtrail's own code, as the older versions have made them. A new step needs no new test: these
compare every row, and the structure of every table, with a new catalog. But after a release with a new format, add it to TABLES.
"""

import sqlite3
import threading
from contextlib import closing
from pathlib import Path

import pytest

from hashtrail.catalog import database
from hashtrail.catalog.database import open_catalog
from hashtrail.catalog.roots import list_roots, require_root
from hashtrail.catalog.schema import SCHEMA_VERSION

from helpers import catalog_state, scan_tree, two_ways_to_write, write_files

# The very first format. No release had it, but the steps from there are still in the code.
FORMAT_1 = """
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
"""

# The format of the versions 1.0.0 and 1.1.0.
FORMAT_5 = """
    CREATE TABLE root (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, path TEXT NOT NULL, host TEXT, created_at TEXT NOT NULL,
        excludes TEXT, schedule TEXT);
    CREATE TABLE scan (id INTEGER PRIMARY KEY, root_id INTEGER NOT NULL REFERENCES root (id), subtree TEXT NOT NULL,
        kind TEXT NOT NULL, source TEXT NOT NULL, status TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT, stats TEXT);
    CREATE TABLE used_scan_ids (highest INTEGER NOT NULL);
    INSERT INTO used_scan_ids VALUES (0);
    CREATE TABLE content (id INTEGER PRIMARY KEY, sha256 BLOB NOT NULL UNIQUE, size INTEGER);
    CREATE TABLE folder (id INTEGER PRIMARY KEY, root_id INTEGER NOT NULL REFERENCES root (id), path TEXT NOT NULL, UNIQUE (root_id, path));
    CREATE TABLE file_version (id INTEGER PRIMARY KEY, folder_id INTEGER NOT NULL REFERENCES folder (id), name TEXT NOT NULL,
        content_id INTEGER NOT NULL REFERENCES content (id), mtime_ns INTEGER, inode INTEGER, links INTEGER,
        added_in_scan_id INTEGER NOT NULL REFERENCES scan (id), removed_in_scan_id INTEGER REFERENCES scan (id));
    CREATE TABLE unreadable (root_id INTEGER NOT NULL REFERENCES root (id), path TEXT NOT NULL, reason TEXT NOT NULL,
        PRIMARY KEY (root_id, path)) WITHOUT ROWID;
    CREATE UNIQUE INDEX file_version_current ON file_version (folder_id, name) WHERE removed_in_scan_id IS NULL;
    CREATE INDEX file_version_path ON file_version (folder_id, name);
    CREATE INDEX file_version_content ON file_version (content_id);
    CREATE INDEX file_version_inode ON file_version (inode);
    CREATE INDEX scan_root ON scan (root_id);
"""
TABLES = {1: FORMAT_1, 5: FORMAT_5}

# Something of every kind: files that were changed or are gone, a scan that was stopped and one that is running, an imported list.
ROWS = f"""
    INSERT INTO root (id, name, path, host, created_at) VALUES
        (1, 'pool', '/mnt/pool', 'nas', '2025-01-01T10:00:00+00:00'), (3, 'Bücher', '/Volumes/usb/Bücher', 'laptop', '2025-01-02T10:00:00+00:00'),
        (4, 'list', '/share', NULL, '2025-01-03T10:00:00+00:00');
    INSERT INTO scan VALUES
        (1, 1, '', 'scan', '/mnt/pool', 'complete', '2025-01-01T10:00:00+00:00', '2025-01-01T10:05:00+00:00', '{{"added": 3, "errors": 1}}'),
        (2, 1, 'Photos/2024', 'verify', '/mnt/pool', 'aborted', '2025-01-02T10:00:00+00:00', '2025-01-02T10:05:00+00:00', '{{"modified": 1}}'),
        (4, 3, '', 'scan', '/Volumes/usb/Bücher', 'complete', '2025-01-02T11:00:00+00:00', '2025-01-02T11:05:00+00:00', NULL),
        (5, 4, '', 'import', 'list.sha256', 'complete', '2025-01-03T10:00:00+00:00', '2025-01-03T10:00:01+00:00', '{{"added": 1}}'),
        (7, 1, '', 'scan', '/mnt/pool', 'running', '2025-01-04T10:00:00+00:00', NULL, NULL);
    INSERT INTO content VALUES (1, x'{"00" * 32}', 5), (2, x'{"01" * 32}', 0), (4, x'{"02" * 32}', NULL);
    INSERT INTO folder VALUES (1, 1, ''), (2, 1, 'Photos/2024'), (3, 3, 'Öl & Co'), (4, 4, '');
    INSERT INTO file_version (id, folder_id, name, content_id, mtime_ns, inode, added_in_scan_id, removed_in_scan_id) VALUES
        (1, 1, 'a.jpg', 1, 1700000000000000000, 42, 1, NULL),
        (2, 2, 'b.jpg', 1, 1700000000123456789, -9000000000000000000, 1, 2), (3, 2, 'b.jpg', 2, 1700000001123456789, 43, 2, NULL),
        (4, 2, 'it''s gone.jpg', 2, -5, 44, 1, 7), (5, 3, 'Übung.txt', 1, 1700000000000000000, 42, 4, NULL), (6, 4, 'x.jpg', 4, NULL, NULL, 5, NULL);
"""
MORE_ROWS_OF_FORMAT_5 = """
    UPDATE root SET excludes = '{"own": ["*.tmp"]}', schedule = 'week' WHERE id = 1;
    UPDATE file_version SET links = 2 WHERE id = 1;
    INSERT INTO unreadable VALUES (1, 'Photos/2024/broken.jpg', 'Permission denied'), (3, 'Öl & Co', 'Input/output error');
    UPDATE used_scan_ids SET highest = 9; -- a root was removed, and its scans had the numbers 8 and 9
"""


def make_catalog(path: Path, version: int, rows: str = ROWS) -> Path:
    """A catalog as an older version has made it, with these rows."""
    more = MORE_ROWS_OF_FORMAT_5 if version == 5 and rows == ROWS else ""
    with closing(sqlite3.connect(path)) as db:
        db.executescript(f"PRAGMA journal_mode = WAL; {TABLES[version]} {rows} {more} PRAGMA user_version = {version};")
    return path


def format_of(path: Path) -> int:
    with closing(sqlite3.connect(path)) as db:
        return db.execute("PRAGMA user_version").fetchone()[0]


def columns_of(path: Path) -> dict[str, list[str]]:
    """{table: its columns}."""
    with closing(sqlite3.connect(path)) as db:
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        return {table: [column[1] for column in db.execute(f"PRAGMA table_info({table})")] for table in tables}


def rows_of(path: Path, columns: dict[str, list[str]]) -> dict[str, list[tuple]]:
    """Every row of these tables, but only these columns."""
    with closing(sqlite3.connect(path)) as db:
        return {table: sorted(db.execute(f"SELECT {', '.join(names)} FROM {table}"), key=repr) for table, names in columns.items()}


def structure_of(path: Path) -> dict[str, tuple]:
    """What SQLite knows about every table and index. The order of the columns doesn't matter: new ones are always the last ones."""
    with closing(sqlite3.connect(path)) as db:
        structure = {}
        for _, table, _, _, has_no_row_id, _ in db.execute("PRAGMA main.table_list").fetchall():
            columns = {name: details for _, name, *details in db.execute(f"PRAGMA table_info({table})")}
            references = sorted(row[2:] for row in db.execute(f"PRAGMA foreign_key_list({table})"))
            indexes = {name: is_unique for _, name, is_unique, *_ in db.execute(f"PRAGMA index_list({table})")}
            structure[table] = (has_no_row_id, columns, references, indexes)
        for name, sql in db.execute("SELECT name, sql FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL"):
            structure[name] = (" ".join(sql.split()),)
        return structure


def assert_upgraded(path: Path, columns: dict[str, list[str]], rows: dict[str, list[tuple]]) -> None:
    """It is like a new catalog now, and has these rows."""
    new = path.with_name("new.db")
    open_catalog(new).close()
    assert format_of(path) == SCHEMA_VERSION and structure_of(path) == structure_of(new)
    assert rows_of(path, columns) == rows
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)] and not db.execute("PRAGMA foreign_key_check").fetchall()


# --- everything is still there -------------------------------------------------------------


@pytest.mark.parametrize("version", TABLES)
def test_nothing_is_lost_or_changed(tmp_path, version):
    path = make_catalog(tmp_path / "catalog.db", version)
    columns = columns_of(path)
    rows = rows_of(path, columns)
    open_catalog(path).close()
    assert_upgraded(path, columns, rows)

    # What is new is empty, apart from the highest number that a scan had.
    new_columns = {table: [name for name in names if name not in columns.get(table, ())] for table, names in columns_of(path).items()}
    found = rows_of(path, {table: names for table, names in new_columns.items() if names})
    assert found.pop("used_scan_ids", [(7,)]) == [(7,)]
    assert {value for rows_of_table in found.values() for row in rows_of_table for value in row} <= {None, 0}

    [copy] = tmp_path.glob("catalog-*-before-the-upgrade-to-format-*.db")
    assert format_of(copy) == version and columns_of(copy) == columns and rows_of(copy, columns) == rows


@pytest.mark.parametrize("version", TABLES)
def test_catalog_without_any_root_is_upgraded(tmp_path, version):
    path = make_catalog(tmp_path / "catalog.db", version, rows="")
    write_files(tmp_path / "data", {"a.txt": "a"})
    with closing(open_catalog(path)) as db:
        assert scan_tree(db, tmp_path / "data", "data").scan_id == 1


def test_names_are_written_in_one_way_since_format_3(tmp_path):
    """The Finder writes an umlaut as two characters. And two scans at the same time could record a file twice: then, the newer record stays."""
    finder, keyboard = two_ways_to_write("Übersicht")
    path = make_catalog(tmp_path / "catalog.db", 1, rows=f"""
        INSERT INTO root VALUES (1, 'pool', '/mnt/pool', 'nas', '2025-01-01T00:00:00+00:00');
        INSERT INTO scan VALUES (1, 1, '', 'scan', '/mnt/pool', 'complete', '2025-01-01T00:00:00+00:00', NULL, NULL);
        INSERT INTO content VALUES (1, x'{"00" * 32}', 5), (2, x'{"01" * 32}', 6);
        INSERT INTO folder VALUES (1, 1, '{finder}'), (2, 1, '{finder}/both'), (3, 1, '{keyboard}/both');
        INSERT INTO file_version VALUES (1, 1, '{two_ways_to_write("Öl.jpg")[0]}', 1, 111, 42, 1, NULL), (2, 1, 'twice.txt', 1, 111, 43, 1, NULL),
            (3, 1, 'twice.txt', 2, 112, 43, 1, NULL), (4, 2, 'x.txt', 1, 111, 44, 1, NULL), (5, 3, 'x.txt', 2, 111, 45, 1, NULL);
    """)
    with closing(open_catalog(path)) as db:
        # A folder that is there in both ways stays like that: the next scan finds out which one exists.
        assert catalog_state(db, "pool") == {
            "Übersicht/Öl.jpg": bytes(32), "Übersicht/twice.txt": b"\1" * 32, f"{finder}/both/x.txt": bytes(32), "Übersicht/both/x.txt": b"\1" * 32
        }  # fmt: skip


# --- if something goes wrong ---------------------------------------------------------------


@pytest.mark.parametrize(("version", "failing"), [(version, step) for version in TABLES for step in range(version + 1, SCHEMA_VERSION + 1)])
def test_step_that_fails_leaves_nothing_behind(tmp_path, monkeypatch, version, failing):
    """Everything up to the step before it stays, and the next start goes on from there. So this also is a test for each format in between."""
    path = make_catalog(tmp_path / "catalog.db", version)
    columns = columns_of(path)
    rows = rows_of(path, columns)
    with monkeypatch.context() as patch:
        patch.setitem(database.MIGRATIONS, failing, f"{database.MIGRATIONS[failing]}; INSERT INTO no_such_table VALUES (1);")
        with pytest.raises(sqlite3.OperationalError, match="no_such_table"):
            open_catalog(path)
    assert format_of(path) == failing - 1 and rows_of(path, columns) == rows
    open_catalog(path).close()
    assert_upgraded(path, columns, rows)


# --- several programs at the same time -----------------------------------------------------


@pytest.mark.parametrize("version", TABLES)
def test_several_programs_can_begin_the_upgrade_at_the_same_time(tmp_path, version):
    path = make_catalog(tmp_path / "catalog.db", version)
    columns = columns_of(path)
    rows = rows_of(path, columns)
    everyone_is_ready, names = threading.Barrier(5), []

    def open_it() -> None:
        everyone_is_ready.wait(timeout=60)
        with closing(open_catalog(path)) as db:
            names.append([root.name for root in list_roots(db)])

    programs = [threading.Thread(target=open_it) for _ in range(5)]
    for program in programs:
        program.start()
    for program in programs:
        program.join()
    assert names == [["Bücher", "list", "pool"]] * 5
    assert_upgraded(path, columns, rows)
    for copy in tmp_path.glob("catalog-*.db"):
        assert rows_of(copy, columns) == rows


def test_another_program_is_faster(tmp_path, monkeypatch):
    path = make_catalog(tmp_path / "catalog.db", 5)
    columns = columns_of(path)
    rows, save_copy = rows_of(path, columns), database.save_copy

    def let_the_other_one_go_first(db: sqlite3.Connection, occasion: str) -> Path:
        monkeypatch.setattr(database, "save_copy", save_copy)
        open_catalog(path).close()
        return save_copy(db, occasion)

    monkeypatch.setattr(database, "save_copy", let_the_other_one_go_first)
    with closing(open_catalog(path)) as db:
        assert not db.in_transaction  # else, nobody else could write
        assert_upgraded(path, columns, rows)


def test_older_version_can_go_on_with_its_scan(tmp_path):
    """It is in the middle of writing when the upgrade begins, and doesn't know the new columns after that."""
    path = make_catalog(tmp_path / "catalog.db", 5)
    with closing(sqlite3.connect(path, check_same_thread=False)) as older_version:
        add_file = "INSERT INTO file_version (folder_id, name, content_id, mtime_ns, inode, links, added_in_scan_id) VALUES (1, ?, 1, 1, 1, 1, 7)"
        older_version.execute(add_file, ("before.jpg",))
        threading.Timer(0.2, older_version.commit).start()
        with closing(open_catalog(path)) as db:
            older_version.execute(add_file, ("after.jpg",))
            older_version.execute("INSERT INTO root (name, path, host, created_at) VALUES ('usb', '/usb', 'laptop', '2025-01-05T00:00:00+00:00')")
            older_version.commit()
            assert catalog_state(db, "pool").keys() == {"a.jpg", "Photos/2024/b.jpg", "before.jpg", "after.jpg"}
            usb = require_root(db, "usb")
            assert (usb.note, usb.is_backup) == (None, False)
