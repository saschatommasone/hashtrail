"""Helpers for tests: building folder trees, scanning them and reading back the catalog."""

import errno
import hashlib
import os
import shutil
import signal
import sqlite3
import stat
import subprocess
import time
import unicodedata
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

from hashtrail.analysis import disk_check
from hashtrail.paths import catalog_name, join
from hashtrail.remote import helper
from hashtrail.remote.helper import InodeNumbers
from hashtrail.scan import hashing, walker
from hashtrail.scan.results import ScanResult
from hashtrail.scan.scanner import scan_address

FIXED_MTIME = 1_700_000_000  # seconds; tests set it so they don't depend on the clock

# Every one that runs a script as `sh` on some system, as far as this one has it.
SHELLS = [shell for shell in ("/bin/sh", "/bin/dash", "/bin/bash", "/bin/zsh --emulate sh") if Path(shell.split()[0]).exists()]


def listen_to_signals() -> None:
    """They are ignored if the tests run in the background, and a script can't change that."""
    for number in (signal.SIGHUP, signal.SIGINT):
        signal.signal(number, signal.SIG_DFL)


def interrupt_question(script: Path, shell: str, how: signal.Signals, question: str = "Go on? [y/N] ", answers: str = "", path: str = "/usr/bin:/bin") -> None:
    """Send a signal to a script while it waits for the answer to this question. It has to end, although nobody presses Enter."""
    with subprocess.Popen(
        [*shell.split(), str(script)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env={"PATH": path}, preexec_fn=listen_to_signals
    ) as process:
        try:
            process.stdin.write(answers.encode())
            process.stdin.flush()
            shown = b""
            while not shown.endswith(question.encode()):
                letter = os.read(process.stdout.fileno(), 1)
                assert letter, f"it has ended without this question: {shown}"
                shown += letter
            time.sleep(0.1)  # until it really waits
            process.send_signal(how)
            assert process.wait(timeout=10) != 0
        finally:
            process.kill()


def cannot_open(monkeypatch, *names: str) -> None:
    """Files with these names are listed by their disk, but can't be opened: some network disks do that, e.g. if an umlaut is written in
    another way on the NAS. (`cannot_open(monkeypatch)`: that is over.)
    """

    def open_most_files(path, *arguments, **options):
        if Path(path).name in names:
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(path))
        return open(path, *arguments, **options)

    monkeypatch.setattr(hashing, "open", open_most_files, raising=False)


def write_files(folder: Path, files: dict[str, str | bytes]) -> None:
    """Create files below `folder`, e.g. {"photos/a.jpg": "content"}, with a fixed mtime."""
    for relative_path, content in files.items():
        path = folder / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode() if isinstance(content, str) else content)
        set_mtime(path, FIXED_MTIME)


def replace_by_link(file: Path, target: Path) -> None:
    """Move a file to another place, and leave a symbolic link to it."""
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(file, target)
    file.symlink_to(target)


def set_mtime(path: Path, seconds: int) -> None:
    os.utime(path, ns=(seconds * 10**9, seconds * 10**9))


def give_own_times(folder: Path) -> None:
    """Let every file have a time of its own, as if they had been saved one after the other.

    `write_files` gives all files the same rounded time. That happens in reality, too (e.g. for unpacked
    files), but then a scan can't recognise moved files by it (see scan/known_files.py).
    """
    files = sorted(path for path in folder.rglob("*") if path.is_file())
    for seconds, path in enumerate(files, start=FIXED_MTIME):
        os.utime(path, ns=(seconds * 10**9 + 123_456_789,) * 2)


def sha256(content: str | bytes) -> bytes:
    return hashlib.sha256(content.encode() if isinstance(content, str) else content).digest()


class OddStat:
    """What os.stat says about a file, but with some details as an odd disk would report them."""

    def __init__(self, stat, **odd_details):
        self._stat = stat
        self.__dict__.update(odd_details)

    def __getattr__(self, name):
        return getattr(self._stat, name)


def simulate_inodes(monkeypatch, number_of: Callable[[int], int]) -> None:
    """Let scans see other inode numbers than the real ones: `number_of(real inode)`."""
    unique = InodeNumbers.unique
    monkeypatch.setattr(
        InodeNumbers,
        "unique",
        lambda self, info, folder: unique(self, OddStat(info, st_ino=number_of(info.st_ino)), folder),
    )


def simulate_cloud(monkeypatch) -> None:
    """Let hashtrail take hidden files for files that are only in the cloud. (Only macOS can set the real flag.)"""
    for module in (walker, helper, disk_check):
        monkeypatch.setattr(module, "SF_DATALESS", stat.UF_HIDDEN)


def move_to_cloud(*files: Path) -> None:
    """Only a Mac can do that, and only after `simulate_cloud` it means something."""
    for file in files:
        os.chflags(file, stat.UF_HIDDEN)


def download_from_cloud(*files: Path) -> None:
    for file in files:
        os.chflags(file, 0)


def scan_tree(db: sqlite3.Connection, folder: Path, root_name: str = "test", **options) -> ScanResult:
    """Scan `folder` as the root `root_name`, which is created on first use."""
    return scan_address(db, str(folder), root_name=root_name, **options)


def disk_state(folder: Path) -> dict[str, bytes]:
    """{path: sha256} of the files that are in a folder right now, as a catalog should list them."""
    return {
        catalog_name(path.relative_to(folder).as_posix()): sha256(path.read_bytes())
        for path in folder.rglob("*")
        if path.is_file() and not path.is_symlink()
    }


def catalog_state(db: sqlite3.Connection, root_name: str, after_scan: int | None = None) -> dict[str, bytes]:
    """{path: sha256} of a root's files: now, or as they were right after scan `after_scan`."""
    if after_scan is None:
        condition, params = "v.removed_in_scan_id IS NULL", ()
    else:
        condition = (
            "v.added_in_scan_id <= ? AND (v.removed_in_scan_id IS NULL OR v.removed_in_scan_id > ?)"
        )
        params = (after_scan, after_scan)
    rows = db.execute(
        f"""
        SELECT f.path AS folder, v.name, c.sha256
        FROM file_version AS v
        JOIN folder  AS f ON f.id = v.folder_id
        JOIN root    AS r ON r.id = f.root_id
        JOIN content AS c ON c.id = v.content_id
        WHERE r.name = ? AND {condition}
        """,
        (root_name, *params),
    )
    return {join(row["folder"], row["name"]): row["sha256"] for row in rows}


def version_count(db: sqlite3.Connection) -> int:
    """Number of file versions stored, current and past."""
    return db.execute("SELECT COUNT(*) FROM file_version").fetchone()[0]


def copy_folder(source: Path, target: Path) -> None:
    """Copy like a backup tool: new files with the same modification times."""
    shutil.copytree(source, target, copy_function=shutil.copy2)


def unplug(disk: Path) -> None:
    """Let a folder disappear like a disk: the folder above, where it was mounted, is still there, but empty."""
    disk.rename(disk.parent.with_name(f"unplugged {disk.name}"))
    assert not list(disk.parent.iterdir()), "only an empty folder looks like a place where a disk was mounted"


def let_days_pass(db: sqlite3.Connection, days: int) -> None:
    """Move all scans into the past, as if that many days had passed since."""
    for row in db.execute("SELECT id, started_at, finished_at FROM scan").fetchall():
        times = [text and (datetime.fromisoformat(text) - timedelta(days=days)).isoformat() for text in row[1:]]
        db.execute("UPDATE scan SET started_at = ?, finished_at = ? WHERE id = ?", (*times, row[0]))
    db.commit()


NEW_COLUMNS_OF_ROOTS = {"schedule": 4, "note": 6, "is_backup": 7}  # the format of the catalog that has added them
NEW_TABLES = {"used_scan_ids": 5, "discarded_content": 8, "discard": 8}


def make_older_catalog(catalog: Path, version: int) -> None:
    """Turn a catalog into one of an older format (3 or newer), as an older version of hashtrail has made it. Nobody else may have it open.

    DROP COLUMN would be shorter, but older versions of SQLite stumble over the comments in the table.
    """
    db = sqlite3.connect(catalog)
    columns = [row[1] for row in db.execute("PRAGMA table_info(root)")]
    kept = [name for name in columns if NEW_COLUMNS_OF_ROOTS.get(name, 0) <= version]
    kinds = {"id": "INTEGER PRIMARY KEY", "name": "TEXT NOT NULL UNIQUE", "path": "TEXT NOT NULL", "created_at": "TEXT NOT NULL", "is_backup": "INTEGER NOT NULL DEFAULT 0"}
    db.executescript(f"""
        CREATE TABLE older_root ({", ".join(f"{name} {kinds.get(name, 'TEXT')}" for name in kept)});
        INSERT INTO older_root SELECT {", ".join(kept)} FROM root;
        DROP TABLE root;
        ALTER TABLE older_root RENAME TO root;
        {" ".join(f"DROP TABLE {name};" for name, since in NEW_TABLES.items() if since > version)}
        PRAGMA user_version = {version};
    """)
    db.close()


def two_ways_to_write(name: str) -> tuple[str, str]:
    """A name with umlauts, as the Finder writes it ("u" and two dots), and as the keyboard does ("ü")."""
    return unicodedata.normalize("NFD", name), unicodedata.normalize("NFC", name)


def ignores_case(folder: Path) -> bool:
    """True if the disk doesn't tell upper and lower case apart, as usual on a Mac."""
    probe = folder / "Case-Probe"
    probe.touch()
    try:
        return (folder / "case-probe").exists()
    finally:
        probe.unlink()
