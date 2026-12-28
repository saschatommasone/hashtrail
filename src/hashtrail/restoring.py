"""Going back to a backup of the catalog (see backups.py).

That replaces everything in the catalog. So:

- First, the backup is copied and checked. If it is damaged, nothing happens.
- Then, the catalog as it is now is saved, as one more backup, or, if that isn't possible, as a copy next to it. If it is
  damaged, its files are copied as they are. So it is always possible to go back once more, and no history is lost.
- Only then, its content is replaced, in one step. Whoever is reading the catalog right now, e.g. another window, isn't
  disturbed. A scan that is running is: then nothing happens at all.
- The log isn't replaced: it says more than the one in the backup. Only if there is none anymore, that one takes its place.
- Numbers of scans that were given since the backup aren't used again: the log still refers to them.

It also works if the catalog is damaged, or isn't there anymore.
"""

import os
import shutil
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import structlog

from hashtrail.backups import Backup, address_to_read, back_up, find_backups, list_backups, problems_of
from hashtrail.catalog.database import copy_into, open_catalog, save_copy
from hashtrail.catalog.lock import lock_for_file
from hashtrail.catalog.schema import SCHEMA_VERSION
from hashtrail.errors import HashtrailError
from hashtrail.scan.targets import local_path
from hashtrail.settings import log_file_for
from hashtrail.units import format_size

log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class Restored:
    """What came of it."""

    backup: Backup
    saved_as: Path | None  # where the catalog is now that was replaced; None if there was none


def restore(catalog: Path, backup: Backup) -> Restored:
    """Let the catalog be again as it was when the backup was made. If that isn't possible, it is an error, and nothing changes."""
    log_file = log_file_for(catalog)
    checked_copy = catalog.with_name(f"hashtrail-{uuid.uuid4().hex}.unfinished")
    try:
        catalog.parent.mkdir(parents=True, exist_ok=True)  # on a new computer
        with lock_for_file(catalog):
            _copy_and_check(backup, checked_copy)
            if _is_missing_or_empty(log_file) and backup.log.exists():  # now, because the next event begins a new one
                shutil.copyfile(backup.log, log_file)
            highest_scan_id = _highest_scan_id_ever(catalog, checked_copy)
            saved_as = _save_current(catalog)
            _replace_content(catalog, checked_copy)
            with closing(open_catalog(catalog, must_exist=True)) as db:  # upgrades it, if it is from an older version
                db.execute("UPDATE used_scan_ids SET highest = MAX(highest, ?)", (highest_scan_id,))
                db.commit()
    except (OSError, sqlite3.Error) as error:
        reason = getattr(error, "strerror", None) or str(error)
        raise HashtrailError(f"It wasn't possible to go back to the backup: {reason}.") from error
    finally:
        for file in (checked_copy, checked_copy.with_name(f"{checked_copy.name}-journal")):
            file.unlink(missing_ok=True)
    log.info("backup.restored", backup=str(backup.folder), catalog_before=str(saved_as) if saved_as else None)
    return Restored(backup, saved_as)


def _is_missing_or_empty(log_file: Path) -> bool:
    """The command line opens the log before it does anything else. So one that was deleted is there again, but empty."""
    return not log_file.exists() or not log_file.stat().st_size


def find_backup(catalog: Path, name: str) -> Backup:
    """The backup in the folder with this name (or path), or the newest one for "last".

    A path can lead to any backup, also to one that this catalog knows nothing about: after the disk with the catalog has
    broken, or on a new computer, nothing is left that says where the backups are. If it leads to a folder with several
    backups, the newest one is meant.
    """
    if os.sep in name:
        place = local_path(name)
        found = [backup for backup in list_backups(place.parent, catalog.name) if backup.folder.name == place.name]
        found = found or list_backups(place, catalog.name)
        if not found:
            raise HashtrailError(f"There is no backup of a catalog with the name {catalog.name} in {place}. Is its disk connected?")
        return found[0]
    backups = find_backups(catalog)
    if not backups:
        raise HashtrailError(
            "There are no backups of this catalog, or their disk isn't connected.",
            "If you know where they are: hashtrail backup --restore /Volumes/DISK/hashtrail.backups",
        )
    if name == "last":
        return backups[0]
    for backup in backups:
        if name == backup.folder.name:
            return backup
    raise HashtrailError(f"There is no backup {name!r}. The newest one is {backups[0].folder.name}.", "To list them: hashtrail backup")


def _copy_and_check(backup: Backup, copy: Path) -> None:
    latest_changes = backup.catalog.with_name(f"{backup.catalog.name}-wal")
    if not latest_changes.exists() or not latest_changes.stat().st_size:
        _copy_from(backup.catalog, address_to_read(backup.catalog), copy)
        return
    # Somebody has opened the backup and scanned with it, and it wasn't closed properly, or is still open. SQLite only takes
    # these changes into account if it may write there. So both files are copied first: the backup stays as it is.
    opened = copy.with_name(f"hashtrail-{uuid.uuid4().hex}.unfinished")
    try:
        _refuse_full_disk(copy.parent, backup.catalog.stat().st_size + latest_changes.stat().st_size)
        shutil.copyfile(latest_changes, opened.with_name(f"{opened.name}-wal"))
        shutil.copyfile(backup.catalog, opened)
        _copy_from(opened, f"file:{quote(os.fsencode(opened))}", copy)
    finally:
        for ending in ("", "-wal", "-shm"):
            opened.with_name(opened.name + ending).unlink(missing_ok=True)


def _refuse_full_disk(folder: Path, size: int) -> None:
    needed = 3 * size  # for this copy, for saving the current catalog, and for replacing it
    if shutil.disk_usage(folder).free < needed:
        raise HashtrailError(f"There isn't enough space in {folder}. It needs {format_size(needed)}.")


def _copy_from(catalog: Path, address: str, copy: Path) -> None:
    """Copy a catalog that SQLite opens at this address, and look whether it is intact."""
    _refuse_full_disk(copy.parent, catalog.stat().st_size)
    with closing(sqlite3.connect(address, uri=True)) as source, closing(sqlite3.connect(copy)) as target:
        try:
            copy_into(source, target)
            problem = problems_of(target)
            tables = {row[0] for row in target.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        except sqlite3.DatabaseError as error:
            problem, tables = str(error), set()
        if problem or "file_version" not in tables:
            raise HashtrailError(f"This backup is damaged ({problem or 'it is empty'}), so nothing was changed. Please choose another one.")
        if target.execute("PRAGMA user_version").fetchone()[0] > SCHEMA_VERSION:
            raise HashtrailError("This backup was made by a newer version of hashtrail. Please update hashtrail first.")


def _highest_scan_id_ever(catalog: Path, copy: Path) -> int:
    """The highest number that any scan has had. If the catalog can't say it anymore, its backups know most of them."""
    in_use = address_to_read(catalog).removesuffix("&immutable=1")  # somebody can be writing to it
    numbers = [_highest_scan_id(address_to_read(copy)), _highest_scan_id(in_use) if catalog.exists() else None]
    if numbers[1] is None:
        numbers += [_highest_scan_id(address_to_read(backup.catalog)) for backup in find_backups(catalog)]
    return max(number or 0 for number in numbers)


def _highest_scan_id(address: str) -> int | None:
    """None if this catalog can't be read."""
    try:
        with closing(sqlite3.connect(address, uri=True)) as db:
            has_counter = db.execute("SELECT 1 FROM sqlite_master WHERE name = 'used_scan_ids'").fetchone()
            counted = db.execute("SELECT highest FROM used_scan_ids").fetchone()[0] if has_counter else 0
            return max(counted, db.execute("SELECT COALESCE(MAX(id), 0) FROM scan").fetchone()[0])
    except sqlite3.Error:
        return None


def _save_current(catalog: Path) -> Path | None:
    """Save the catalog as it is now. Returns where, or None if there is nothing to save."""
    if not catalog.exists():
        return None
    try:
        with closing(open_catalog(catalog)) as db:
            if not problems_of(db):
                if db.execute("SELECT NOT EXISTS (SELECT 1 FROM scan)").fetchone()[0]:
                    return None
                try:
                    return back_up(db).folder
                except HashtrailError as error:  # e.g. because the disk for the backups isn't connected
                    log.info("backup.failed", reason=error.message)
                    return save_copy(db, "before going back to a backup")
    except (HashtrailError, sqlite3.Error) as error:
        log.info("catalog.failed", error=str(error))
    return _save_damaged_files(catalog)


def _save_damaged_files(catalog: Path) -> Path:
    """Copy the files as they are. Maybe somebody can still rescue something from them."""
    copy = catalog.with_name(f"{catalog.stem}-{datetime.now():%Y-%m-%d-%H%M%S}-damaged.db")
    for ending in ("", "-wal"):  # the latest changes can be in the second one
        file = catalog.with_name(catalog.name + ending)
        if file.exists():
            shutil.copyfile(file, copy.with_name(copy.name + ending))
    return copy


def _replace_content(catalog: Path, copy: Path) -> None:
    try:
        with closing(sqlite3.connect(copy)) as source, closing(sqlite3.connect(catalog, timeout=30)) as target:
            source.backup(target)  # SQLite's own way: all of it at once, also if somebody is reading
            if not problems_of(target):
                return
    except sqlite3.DatabaseError as error:
        # Anything else, e.g. a full disk, says nothing about the catalog. Other programs can have it open. If its file was
        # replaced, they would go on writing to the old one, and that would be lost.
        if (getattr(error, "sqlite_errorcode", None) or 0) & 0xFF not in (sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_CORRUPT):
            raise
        log.info("catalog.failed", error=str(error))
    # So damaged that SQLite doesn't take it for one of its files. Then nobody else is using it either.
    for ending in ("-wal", "-shm"):
        catalog.with_name(catalog.name + ending).unlink(missing_ok=True)
    copy.replace(catalog)
