"""Roots: the folder trees that get scanned, e.g. a NAS share, a home folder or a USB disk.

A root has a short name ("pool") and remembers the folder it was last scanned at. All
paths inside a root are stored relative to that folder, so it doesn't matter where a
disk is mounted.

A root scanned over SSH (see remote/) has a host like "ssh://nas", and its path is the
folder's path on that machine. An imported root (see importing/) has no host: it is a
record of the past, not proof that the files still exist.
"""

import difflib
import itertools
import os
import socket
import sqlite3
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path, PurePath
from urllib.parse import urlsplit

import structlog

from hashtrail.catalog.database import about_one_moment, save_copy
from hashtrail.catalog.files import count_current_files, damaged_versions
from hashtrail.catalog.lock import is_locked
from hashtrail.catalog.scans import last_verify_of_root, unfinished_parts
from hashtrail.catalog.unreadable import count_unreadable
from hashtrail.errors import HashtrailError
from hashtrail.mounted_disks import number_of_disk
from hashtrail.paths import catalog_name, without_surrogates
from hashtrail.remote.helper import folder_is_gone
from hashtrail.silent_disks import ask_disk
from hashtrail.timestamps import utc_now

log = structlog.get_logger(__name__)

SSH_HOST_PREFIX = "ssh://"
MAX_NOTE = 200  # characters
SILENT_DISK = "disk doesn't answer"  # a state of a root, see describe_state


def is_remote_host(host: str | None) -> bool:
    """True for the host of a root that is scanned over SSH."""
    return host is not None and host.startswith(SSH_HOST_PREFIX)


@dataclass(frozen=True)
class Root:
    """A folder in the catalog, with everything in it, under a short name."""

    id: int
    name: str
    path: Path  # folder the root was last scanned at (on `host`)
    host: str | None  # machine it was scanned on; "ssh://..." if over SSH; None if imported
    excludes: str | None = None  # which names to skip (see scan/excludes.py); None = defaults
    schedule: str | None = None  # how often to scan it (see scan/schedule.py); None = only when asked to
    note: str | None = None  # what the user has written about it, e.g. "the blue one, in the drawer"
    is_backup: bool = False  # copies in here are wanted. That never decides whether something can be deleted

    @property
    def is_remote(self) -> bool:
        return is_remote_host(self.host)

    @property
    def is_imported(self) -> bool:
        """True if the root only comes from old manifests and was never scanned."""
        return self.host is None

    @property
    def name_with_note(self) -> str:
        """For a sentence that asks the user to connect its disk."""
        return f"{self.name} ({self.note})" if self.note else self.name

    @property
    def address(self) -> str:
        """Where to scan the root again: its folder, or ssh://HOST/PATH for one on another machine."""
        return _address(self.host, self.path)


def _address(host: str | None, path: Path) -> str:
    return f"{host}{path.as_posix()}" if is_remote_host(host) else str(path)


def current_host() -> str:
    """Name of this machine, stored with the roots it scans."""
    return socket.gethostname()


def is_connected(root: Root) -> bool:
    """True if the root's files can be looked at from this computer right now."""
    return not root.is_imported and not root.is_remote and ask_disk(os.path.isdir, str(root.path), if_silent=False)


def is_gone(root: Root) -> bool:
    """True if the root's folder on this computer was deleted or moved away since the last scan.

    That isn't the same as a disk that isn't connected: the catalog still lists the root's files,
    but they don't exist anymore.
    """
    return not root.is_imported and not root.is_remote and ask_disk(folder_is_gone, str(root.path), if_silent=False)


def first_roots_on_same_disks(db: sqlite3.Connection) -> dict[int, int]:
    """For every root: the first one that is on the same disk, maybe itself (both are ids). If nobody can tell right now: itself.

    On one disk, two files with the same inode number are one file, also if they are in different roots: it has two names, or it was
    moved, and one of the roots wasn't scanned since.
    """
    first_ones: dict[object, int] = {}
    disks = {}
    for root in list_roots(db):
        is_here = not root.is_imported and not root.is_remote
        disk = ask_disk(number_of_disk, str(root.path), if_silent=None) if is_here else None
        disks[root.id] = root.id if disk is None else first_ones.setdefault(disk, root.id)
    return disks


# --- finding roots -------------------------------------------------------------------------


def get_root(db: sqlite3.Connection, name: str) -> Root | None:
    """The root with this name. It doesn't matter how umlauts in it are written (see paths.catalog_name)."""
    roots = {root.name: root for root in list_roots(db)}
    # An exact match comes first: older versions of hashtrail kept names as they were given, so there
    # can be two roots whose names look the same.
    if name in roots:
        return roots[name]
    return next((root for root in roots.values() if catalog_name(root.name) == catalog_name(name)), None)


def require_root(db: sqlite3.Connection, name: str) -> Root:
    """Like `get_root`, but an unknown name is an error that helps to find the right one."""
    root = get_root(db, name)
    if root is None:
        raise HashtrailError(f"There is no root named {name!r}. {describe_known_roots(db, name)}")
    return root


def known_names(db: sqlite3.Connection, names: Iterable[str]) -> list[str]:
    """Typed names of roots, as they are written in the catalog. A typo is an error, not an empty result."""
    return [require_root(db, name).name for name in names]


def describe_known_roots(db: sqlite3.Connection, wanted: str = "") -> str:
    """A hint for error messages: a similar name, or all names."""
    names = [root.name for root in list_roots(db)]
    if not names:
        return "The catalog is still empty: scan a folder first."
    similar = difflib.get_close_matches(wanted, names, n=1)
    if similar:
        return f"Did you mean {similar[0]!r}?"
    return f"There is: {', '.join(names)}."


def list_roots(db: sqlite3.Connection) -> list[Root]:
    return [_root_from_row(row) for row in db.execute("SELECT * FROM root ORDER BY name")]


@about_one_moment
def root_summaries(db: sqlite3.Connection) -> list[dict]:
    """One row per root: its current number of files, their total size, its last scan, and what that couldn't read.

    `last_scan` is when all of it was last scanned to the end. If that has never happened (lists that are
    imported can be about a part each), it is the last scan of a part. `is_finished` is False if a later scan
    didn't get to its end, and was not repeated. `last_verify` is when all of its files were last read again, and `damaged`
    is how many files a verify has found damaged that are still there. For `only_in_cloud` and `unreadable` see `count_unreadable`.
    `is_being_scanned` is True if a scan is running right now, maybe in another program.
    """
    not_read, damaged = count_unreadable(db), Counter(version.root_id for version in damaged_versions(db))
    rows = db.execute(
        """
        SELECT r.id, r.name, r.path, r.host, r.schedule, r.note, r.is_backup,
               COUNT(v.id) AS files,
               SUM(c.size) AS bytes,
               (SELECT s.started_at FROM scan AS s WHERE s.root_id = r.id AND s.status = 'complete'
                ORDER BY s.subtree = '' DESC, s.id DESC LIMIT 1) AS last_scan,
               EXISTS (SELECT 1 FROM scan AS s WHERE s.root_id = r.id AND s.status = 'running') AS seems_to_be_scanned
        FROM root AS r
        LEFT JOIN folder       AS f ON f.root_id = r.id
        LEFT JOIN file_version AS v ON v.folder_id = f.id AND v.removed_in_scan_id IS NULL
        LEFT JOIN content      AS c ON c.id = v.content_id
        GROUP BY r.id
        ORDER BY r.name
        """
    ).fetchall()
    # After a crash, a scan still looks as if it was running, but then nobody holds the lock.
    is_somebody_scanning = any(row["seems_to_be_scanned"] for row in rows) and is_locked(db)
    return [
        {
            **dict(row),
            **not_read[row["id"]],
            "damaged": damaged[row["id"]],
            "last_verify": last_verify_of_root(db, row["id"]),
            "address": _address(row["host"], Path(row["path"])),
            "is_finished": not unfinished_parts(db, row["id"]),
            "is_being_scanned": bool(row["seems_to_be_scanned"]) and is_somebody_scanning,
        }
        for row in rows
    ]


def describe_state(summary: dict) -> str:
    """Anything special about a root, in words. `summary` is a row of `root_summaries`.

    Looks whether the root's folder is there right now, which can take a moment if it is
    on a network share.
    """
    remarks = []
    if summary["host"] is None:
        remarks.append("imported")
    elif is_remote_host(summary["host"]):
        remarks.append("over SSH")
    else:
        remarks.append(_state_of_folder(summary["path"]))
    if summary["is_backup"]:
        remarks.append("backup")
    if summary["is_being_scanned"]:
        remarks.append("being scanned right now")
    elif not summary["is_finished"]:
        remarks.append("last scan not finished")
    if summary["damaged"]:
        remarks.append(f"{summary['damaged']:,} damaged")
    if summary["unreadable"]:
        remarks.append(f"{summary['unreadable']:,} unreadable")
    return ", ".join(filter(None, remarks))


def _state_of_folder(folder: str) -> str:
    """Empty if the folder is there."""
    is_there = ask_disk(os.path.isdir, folder, if_silent=None)
    if is_there is None:
        return SILENT_DISK
    if is_there:
        return ""
    return "folder is gone" if ask_disk(folder_is_gone, folder, if_silent=False) else "not connected"


# --- names for new roots -------------------------------------------------------------------


def default_root_name(folder: PurePath) -> str:
    """The name of the folder. It can contain a colon, and end with a space, but a root's name can't."""
    return catalog_name(folder.name.replace(":", "-").strip())


def suggest_root_name(folder: PurePath, taken: Iterable[str], host: str | None = None) -> str:
    """The default name for a new root, or a similar one if that is `taken` already.

    Disks often have folders of the same name, e.g. several backups of "Photos". Then the
    place of the folder tells them apart: "usb2-Photos", or "nas-Photos" for a folder on another
    machine (`host` is "ssh://..." then). If that doesn't help: "Photos-2".
    """
    name = default_root_name(folder)
    if is_remote_host(host):
        place = (urlsplit(host).hostname or "").replace(":", "-")
    elif os.path.ismount(folder):  # the folder above a whole disk says nothing, as in /Volumes/disk
        place = ""
    else:
        place = default_root_name(folder.parent)
    return _first_free_name([name, f"{place}-{name}"] if place else [name], taken)


def suggest_similar_name(wanted: str, folder_name: str, taken: Iterable[str]) -> str:
    """A free name like `wanted`, which is `taken`.

    Often, that is the name of a device, wanted for a second folder there: "nas" becomes "nas-Photos".
    """
    says_it_already = folder_name.casefold() in wanted.casefold()
    return _first_free_name([wanted if says_it_already else f"{wanted}-{folder_name}"], taken)


def _first_free_name(names: Sequence[str], taken: Iterable[str]) -> str:
    """The first of `names` that isn't taken. If all of them are, the first one gets a number: "Photos-2"."""
    taken = {catalog_name(name) for name in taken}
    numbered_names = (f"{names[0]}-{number}" for number in itertools.count(2))
    return next(name for name in itertools.chain(names, numbered_names) if catalog_name(name) not in taken)


def problem_with_root_name(name: str) -> str:
    """Why no root can have this name, or "" if it is fine (though another root may have it)."""
    if not name.strip():
        return "Please choose a name for this folder."
    if ":" in name:
        return f"A name can't contain a colon ({name!r}), because files are written as NAME:PATH."
    return ""


# --- changing roots ------------------------------------------------------------------------


def check_root_name(db: sqlite3.Connection, name: str) -> None:
    """Refuse names that can't be used for a new root."""
    problem = problem_with_root_name(name)
    if problem:
        raise HashtrailError(problem, "For example: --root photos")
    existing = get_root(db, name)
    if existing is not None:
        raise HashtrailError(f"There already is a root named {name!r}, at {existing.address}.")


def create_root(db: sqlite3.Connection, name: str, path: Path, host: str | None) -> Root:
    check_root_name(db, name)
    name = catalog_name(name)
    root_id = db.execute(
        "INSERT INTO root (name, path, host, created_at) VALUES (?, ?, ?, ?)",
        (name, str(path), host, utc_now()),
    ).lastrowid
    db.commit()
    return Root(id=root_id, name=name, path=path, host=host)


def relocate_root(db: sqlite3.Connection, root: Root, path: Path, host: str | None) -> Root:
    """Remember that a root is now found in another folder (e.g. a disk mounted elsewhere)."""
    db.execute("UPDATE root SET path = ?, host = ? WHERE id = ?", (str(path), host, root.id))
    db.commit()
    return replace(root, path=path, host=host)


def extend_root(db: sqlite3.Connection, root: Root, path: Path, host: str | None, former_folder: str) -> Root:
    """Let a root begin further up, at `path`. In there, its folder so far is `former_folder`, e.g. "Photos".

    All paths in the catalog are relative to the root's folder. So they get `former_folder` in front, also
    those of the past: every file keeps its history, and no file has to be read again.

    Nothing else may be waiting for a `commit()`: if this is interrupted, it is taken back completely.
    """
    try:
        for table, column, condition in (
            ("folder", "path", ""),
            ("unreadable", "path", ""),
            # The running scan is the one that extends the root: it is about the whole new folder already.
            ("scan", "subtree", "AND status != 'running'"),
        ):
            # Two steps, because no two folders may have the same path at any moment: if there is a folder
            # Photos/Photos, then "" becomes "Photos" while there still is another "Photos".
            db.execute(f"UPDATE {table} SET {column} = '/' || {column} WHERE root_id = ? {condition}", (root.id,))
            db.execute(
                f"""
                UPDATE {table}
                SET {column} = CASE {column} WHEN '/' THEN :former_folder ELSE :former_folder || {column} END
                WHERE root_id = :root_id {condition}
                """,
                {"root_id": root.id, "former_folder": former_folder},
            )
        return relocate_root(db, root, path, host)
    except BaseException:  # also Ctrl-C: half of the new paths would be worse than none
        db.rollback()
        raise


def rename_root(db: sqlite3.Connection, root: Root, new_name: str) -> Root:
    check_root_name(db, new_name)
    new_name = catalog_name(new_name)
    db.execute("UPDATE root SET name = ? WHERE id = ?", (new_name, root.id))
    db.commit()
    log.info("root.renamed", root=root.name, new_name=new_name)
    return replace(root, name=new_name)


def tidy_note(note: str) -> str:
    """A note of the user in one line. If it is too long, that is an error."""
    text = " ".join(without_surrogates(note).split())
    if len(text) > MAX_NOTE:
        raise HashtrailError(f"A note can have {MAX_NOTE} characters, but this one has {len(text)}.")
    return text


def set_root_note(db: sqlite3.Connection, root: Root, note: str) -> Root:
    """Remember what the user wants to know about a root, in one line. "": nothing."""
    text = tidy_note(note)
    db.execute("UPDATE root SET note = ? WHERE id = ?", (text or None, root.id))
    db.commit()
    if (text or None) != root.note:
        log.info("root.note_changed", root=root.name, note=text)
    return replace(root, note=text or None)


def set_root_backup(db: sqlite3.Connection, root: Root, is_backup: bool) -> Root:
    """Remember whether a root is a backup: then its copies are wanted, and no waste."""
    db.execute("UPDATE root SET is_backup = ? WHERE id = ?", (is_backup, root.id))
    db.commit()
    if is_backup != root.is_backup:
        log.info("root.backup_changed", root=root.name, is_backup=is_backup)
    return replace(root, is_backup=is_backup)


def names_without_backups(db: sqlite3.Connection) -> list[str]:
    """Where to look for waste: in all roots but the backups. Empty, which means all roots, if none is a backup, or all are."""
    roots = list_roots(db)
    others = [root.name for root in roots if not root.is_backup]
    return others if len(others) < len(roots) else []


def set_root_excludes(db: sqlite3.Connection, root: Root, excludes: str | None) -> Root:
    """Remember which names to skip in this root (text made by ExcludeRules.to_text)."""
    db.execute("UPDATE root SET excludes = ? WHERE id = ?", (excludes, root.id))
    db.commit()
    if excludes != root.excludes:
        log.info("root.excludes_changed", root=root.name, excludes=excludes or "defaults")
    return replace(root, excludes=excludes)


def set_root_schedule(db: sqlite3.Connection, root: Root, schedule: str | None) -> Root:
    """Remember how often to scan a root: one of the SCHEDULES in scan/schedule.py, or None for never."""
    if schedule is not None and root.is_imported:
        raise HashtrailError(f"{root.name} only comes from imported lists, so there is no folder to scan.")
    db.execute("UPDATE root SET schedule = ? WHERE id = ?", (schedule, root.id))
    db.commit()
    if schedule != root.schedule:
        log.info("root.schedule_changed", root=root.name, schedule=schedule or "off")
    return replace(root, schedule=schedule)


def forget_root(db: sqlite3.Connection, root: Root) -> Path | None:
    """Remove a root from the catalog. No file on disk is touched.

    History is never deleted for good: before, a copy of the whole catalog is saved. If that isn't possible, it
    is an error, and nothing is removed. Returns the copy, or None if the root has no history at all.
    """
    file_count = count_current_files(db, root.id)
    scan_count = db.execute("SELECT COUNT(*) FROM scan WHERE root_id = ?", (root.id,)).fetchone()[0]
    copy = save_copy(db, f"before removing {root.name}") if scan_count else None
    db.execute("DELETE FROM file_version WHERE folder_id IN (SELECT id FROM folder WHERE root_id = ?)", (root.id,))
    for table in ("folder", "unreadable", "scan"):
        db.execute(f"DELETE FROM {table} WHERE root_id = ?", (root.id,))
    db.execute("DELETE FROM root WHERE id = ?", (root.id,))
    # Contents that no other root has ever had aren't needed anymore.
    db.execute("DELETE FROM content WHERE NOT EXISTS (SELECT 1 FROM file_version WHERE content_id = content.id)")
    db.commit()
    log.info(
        "root.removed",
        root=root.name,
        folder=root.address,
        files=file_count,
        scans=scan_count,
        history=str(copy) if copy else None,
    )
    return copy


def _root_from_row(row: sqlite3.Row) -> Root:
    return Root(
        id=row["id"],
        name=row["name"],
        path=Path(row["path"]),
        host=row["host"],
        excludes=row["excludes"],
        schedule=row["schedule"],
        note=row["note"],
        is_backup=bool(row["is_backup"]),
    )
