"""Backups of the catalog and the log. hashtrail makes them by itself, once a day, if something was scanned or imported.

Each one is a folder with both files, named after the moment when it was made:

    hashtrail.backups/2026-12-27-153000/catalog.db
                                        hashtrail.log.jsonl

So it is like the folder of the catalog itself: "Open other catalog…" shows it, and to go back to it, its files take the
place of the current ones. The backups are next to the catalog until the user chooses another folder, best on another disk.

What can be relied on:

- A backup only gets its name when it is complete, and the copy of the catalog has turned out to be intact. On another disk,
  it is read once more after it was written.
- hashtrail never writes to folders that it scans. (Only its own folder, the one of the catalog, can lie in one. Scans skip
  what is hashtrail's there, see `own_files` in scan/excludes.py.)
- History and logs are never lost: an old backup is only deleted if a newer one has everything that is in it, see
  `_has_everything`. In any doubt, it stays.
- If a backup isn't possible, no scan fails because of that. The window and the command line say what is wrong.
"""

import errno
import hashlib
import itertools
import json
import os
import re
import shutil
import sqlite3
import time
import uuid
from collections.abc import Sequence
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import structlog

from hashtrail.catalog.database import catalog_file, copy_into
from hashtrail.catalog.discards import state_of_discards
from hashtrail.errors import HashtrailError
from hashtrail.mounted_disks import disk_behind
from hashtrail.remote.helper import folder_is_gone
from hashtrail.scan.targets import find_root_containing, path_as_on_disk
from hashtrail.settings import (
    BACKUP_FOLDER_NAME,
    LOG_FILE_NAME,
    backup_folders_next_to,
    backup_status_file_for,
    is_backup_folder_name,
    log_file_for,
)
from hashtrail.silent_disks import ask_disk
from hashtrail.timestamps import format_local, utc_now
from hashtrail.units import format_size, plural

log = structlog.get_logger(__name__)

# How many backups are kept, even if a newer one has everything that is in them. They help if something goes wrong that
# nobody notices at once.
KEEP_NEWEST = 5
KEEP_MONTHS = 3  # the last one of each of so many months

BLOCK_SIZE = 1024 * 1024
STALE_AFTER_SECONDS = 24 * 3600  # what an unfinished backup is then: hashtrail was killed while it made it

_NAME = re.compile(r"(?P<moment>\d{4}-\d\d-\d\d-\d{6})(-(?P<number>\d+))?")
_MOMENT_FORMAT = "%Y-%m-%d-%H%M%S"
_UNFINISHED_NAME = re.compile(r"hashtrail-[0-9a-f]{32}\.unfinished")
_UNFINISHED_FILE = re.compile(rf"{_UNFINISHED_NAME.pattern}(-journal|-wal|-shm)?")  # SQLite's helpers can stay on their own
_CLUTTER = re.compile(r"\.DS_Store|\._.*")  # what a Mac leaves in folders that somebody has looked at, and on foreign disks

# What must not get lost: the first row of an `other` catalog that isn't in this one. The names and folders of roots can be
# changed, so they don't matter here, nor do the details of a file such as its inode number.
_IS_THERE = {
    "scan": """
        here.id = there.id AND here.started_at = there.started_at AND here.kind = there.kind AND here.source = there.source
        AND (there.finished_at IS NULL OR (here.finished_at = there.finished_at AND here.stats IS there.stats))
    """,
    "content": "here.id = there.id AND here.sha256 = there.sha256",
    "folder": "here.id = there.id AND here.root_id = there.root_id",
    "file_version": """
        here.id = there.id AND here.folder_id = there.folder_id AND here.name = there.name AND here.content_id = there.content_id
        AND here.added_in_scan_id = there.added_in_scan_id
        AND (there.removed_in_scan_id IS NULL OR here.removed_in_scan_id = there.removed_in_scan_id)
    """,
    "discard": """
        here.id = there.id AND here.discarded_at = there.discarded_at AND here.what = there.what
        AND (there.taken_back_at IS NULL OR here.taken_back_at = there.taken_back_at)
    """,
    "discarded_content": "here.discard_id = there.discard_id AND here.sha256 = there.sha256",
}
_NEW_SINCE_FORMAT_8 = {"discard", "discarded_content"}  # an older backup doesn't have these tables


# --- what is remembered --------------------------------------------------------------------


@dataclass(frozen=True)
class BackupStatus:
    """What the user has chosen, and how the last backup went. It is in a small file next to the catalog."""

    is_on: bool = True
    folder: str | None = None  # the folder with the backups, if the user has chosen one. None: next to the catalog
    made_at: str = ""  # when the last backup was made; "" if there was none yet
    content: str = ""  # what was in it (see `_describe_content`), to see whether there is anything new
    problem: str = ""  # why the last try failed; "" if it didn't


def read_status(catalog: Path) -> BackupStatus:
    try:
        status = BackupStatus(**json.loads(backup_status_file_for(catalog).read_text(encoding="utf-8")))
        format_local(status.made_at)
    except (OSError, ValueError, TypeError):  # it isn't there, is damaged, or is from another version
        return BackupStatus()
    return status


def _change_status(catalog: Path, **changes: Any) -> None:
    """Remember something. The rest stays as it is right now: another program can have changed it in the meantime."""
    file = backup_status_file_for(catalog)
    unfinished = file.with_name(f"{file.name}.unfinished")
    unfinished.write_text(json.dumps(asdict(replace(read_status(catalog), **changes))), encoding="utf-8")
    unfinished.replace(file)  # so nobody ever reads half of it


def switch(catalog: Path, is_on: bool) -> None:
    """Make backups from now on, or don't. Those that exist stay where they are."""
    try:
        _change_status(catalog, is_on=is_on, problem="")
    except OSError as error:
        raise HashtrailError(f"That can't be remembered next to the catalog: {error.strerror}.") from error
    log.info("backup.switched_on" if is_on else "backup.switched_off")


# --- making a backup -----------------------------------------------------------------------


@dataclass(frozen=True)
class Backup:
    """A folder with a copy of the catalog and of the log, as they were at one moment."""

    folder: Path
    made_at: datetime  # in local time, as in the name of the folder
    number: int  # there can be several of the same second
    catalog: Path

    @property
    def log(self) -> Path:
        """It isn't there if there was no log."""
        return self.folder / LOG_FILE_NAME

    @property
    def size(self) -> int:
        return sum(file.stat().st_size for file in (self.catalog, self.log) if file.exists())


def back_up_if_due(db: sqlite3.Connection) -> str:
    """Make a backup if there is anything new since the last one, or if somebody has deleted it. But not twice on one day.

    To be called after a scan or an import. That went well, so a backup that isn't possible is no error here: the reason is
    returned, in a sentence. "" if there is no problem.
    """
    catalog = catalog_file(db)
    status = read_status(catalog)
    try:
        if _is_due(db, status, date.today()):
            back_up(db)
    except (HashtrailError, sqlite3.Error) as error:
        problem = _explained(error).message
        if problem != status.problem:  # not every hour again, e.g. as long as a disk isn't connected
            log.info("backup.failed", reason=problem)
            _try_to_remember(catalog, problem=problem)
        return problem
    return ""


def back_up(db: sqlite3.Connection) -> Backup:
    """Make a backup now. If that isn't possible, it is an error, and nothing is left behind."""
    catalog = catalog_file(db)
    try:
        folder = _folder_to_use(db, read_status(catalog))
        backup, content = _save(db, folder)
    except (OSError, sqlite3.Error) as error:
        raise _explained(error) from error
    _try_to_remember(catalog, made_at=utc_now(), content=content, problem="")
    try:
        deleted = _delete_superfluous(folder, catalog)
    except (OSError, sqlite3.Error) as error:  # e.g. the disk was unplugged right now. But the new backup is complete
        log.warning("backup.not_deleted", folder=str(folder), reason=_reason_of(error))
        deleted = 0
    log.info("backup.finished", folder=str(backup.folder), older_ones_deleted=deleted)
    return backup


def choose_folder(db: sqlite3.Connection, chosen: Path) -> Backup:
    """Keep the backups in this folder from now on, in a subfolder of their own. The backups so far stay where they are.

    The first one is made right away. If that isn't possible, it is an error, and nothing changes.
    """
    catalog = catalog_file(db)
    chosen = path_as_on_disk(chosen)
    if not chosen.is_dir():
        raise HashtrailError(f"{chosen} is not a folder. Is its disk connected?")
    if is_backup_folder_name(chosen.name):  # somebody has chosen the one that is in use already
        chosen = chosen.parent
    before = read_status(catalog)
    is_next_to_catalog = chosen == path_as_on_disk(catalog.parent)
    folder = _own_folder_in(db, chosen)
    is_new = not folder.exists()
    try:
        _refuse_scanned_folder(db, folder)
        folder.mkdir(exist_ok=True)
        _change_status(catalog, folder=None if is_next_to_catalog else str(folder), is_on=True)
        backup = back_up(db)
    except BaseException as error:
        _try_to_remember(catalog, **asdict(before))
        if is_new and folder.exists() and not os.listdir(folder):
            folder.rmdir()
        if isinstance(error, OSError):
            raise HashtrailError(f"There can't be any backups in {chosen}: {error.strerror}.") from error
        raise
    log.info("backup.folder_changed", folder=str(folder))
    return backup


def _is_due(db: sqlite3.Connection, status: BackupStatus, today: date) -> bool:
    if not status.is_on or db.execute("SELECT NOT EXISTS (SELECT 1 FROM scan)").fetchone()[0]:
        return False
    if status.made_at and datetime.fromisoformat(status.made_at).astimezone().date() == today:
        return False
    return _describe_content(db) != status.content or _is_last_one_gone(db, status)


def _is_last_one_gone(db: sqlite3.Connection, status: BackupStatus) -> bool:
    """Somebody can have deleted the backups. Then there is none, although nothing is new since the last one.

    False if nobody can tell, because their disk isn't connected.
    """
    if status.folder is not None and not ask_disk(os.path.isdir, status.folder, if_silent=False):
        return ask_disk(folder_is_gone, status.folder, if_silent=False)
    folder = Path(status.folder) if status.folder is not None else _own_folder_in(db, catalog_file(db).parent)
    backups = list_backups(folder, catalog_file(db).name)
    # Of a day, only one is left. So the last one can be some hours older than the moment that was noted.
    return not backups or backups[0].made_at.astimezone() < datetime.fromisoformat(status.made_at) - timedelta(days=2)


def _describe_content(db: sqlite3.Connection) -> str:
    """A short text that is another one after every scan and import, and if anything about a root or about what was discarded was changed."""
    scans = db.execute("SELECT COUNT(*), MAX(id), COUNT(finished_at), MAX(finished_at) FROM scan").fetchone()
    roots = db.execute("SELECT * FROM root ORDER BY id").fetchall()
    discards = list(state_of_discards(db))
    everything = json.dumps([list(scans), [list(root) for root in roots], *([discards] if any(discards) else [])])
    return hashlib.sha256(everything.encode()).hexdigest()[:16]


def _try_to_remember(catalog: Path, **changes: Any) -> None:
    """Like `_change_status`, but only the log hears of it if that isn't possible."""
    try:
        _change_status(catalog, **changes)
    except OSError as error:  # e.g. a full disk. Then there is a backup too many, or a problem is mentioned twice
        log.warning("backup.status_not_written", reason=error.strerror)


def _save(db: sqlite3.Connection, folder: Path) -> tuple[Backup, str]:
    """Make a new backup in the folder. Also returns what is in it (see `_describe_content`)."""
    catalog, log_file = catalog_file(db), log_file_for(catalog_file(db))
    unfinished = folder / f"hashtrail-{uuid.uuid4().hex}.unfinished"
    # SQLite needs locks to write a file, and they don't work on every network disk. Next to the catalog, they do.
    copy_here = catalog.with_name(unfinished.name)
    try:
        catalog_files = [catalog, catalog.with_name(f"{catalog.name}-wal")]
        _refuse_full_disk(catalog.parent, catalog_files)
        _refuse_full_disk(folder, [*catalog_files, log_file])
        unfinished.mkdir()
        with closing(sqlite3.connect(copy_here)) as copy:
            copy_into(db, copy)
            problems = problems_of(copy)
            if problems:
                raise HashtrailError(
                    f"The catalog is damaged ({problems}), so no backup was made of it. The older ones stay as they are: go "
                    "back to one of them."
                )
            content = _describe_content(copy)
        _move(copy_here, unfinished / catalog.name)
        _copy_log(log_file, unfinished / LOG_FILE_NAME)
        return _give_name(unfinished, catalog.name), content
    except BaseException as error:  # also Ctrl-C
        for file in (copy_here, copy_here.with_name(f"{copy_here.name}-journal")):
            file.unlink(missing_ok=True)
        _delete_folder(unfinished, catalog.name)
        if isinstance(error, (OSError, sqlite3.Error)):
            raise HashtrailError(f"The backup could not be saved in {folder}: {_reason_of(error)}.") from error
        raise


def _explained(error: HashtrailError | OSError | sqlite3.Error) -> HashtrailError:
    """Why there was no backup. What can be explained better is an error of hashtrail already."""
    if isinstance(error, HashtrailError):
        return error
    return HashtrailError(f"There was no backup, because of this problem: {_reason_of(error)}.")


def _reason_of(error: OSError | sqlite3.Error) -> str:
    return getattr(error, "strerror", None) or str(error)


def _refuse_full_disk(folder: Path, files: Sequence[Path]) -> None:
    """A backup must not be what fills a disk. So there has to be more space than it needs."""
    needed = sum(file.stat().st_size for file in files if file.exists())
    if shutil.disk_usage(folder).free < 2 * needed:
        raise HashtrailError(f"There isn't enough space for a backup in {folder}. It needs {format_size(needed)}.")


def _move(file: Path, target: Path) -> None:
    """Move a file, maybe to another disk. There, it is read again: some disks and cables are not as good as they seem."""
    try:
        file.rename(target)
        return
    except OSError as error:
        if error.errno != errno.EXDEV:  # "this is another disk"
            raise
    with open(file, "rb") as source, open(target, "wb") as copy:
        shutil.copyfileobj(source, copy, BLOCK_SIZE)
        copy.flush()
        os.fsync(copy.fileno())
    if target.stat().st_size != file.stat().st_size or not _begins_with(target, file):
        raise HashtrailError(f"The backup was damaged while it was written to {target.parent.parent}. Is this disk still all right?")
    file.unlink()


def problems_of(copy: sqlite3.Connection) -> str:
    """What is wrong with a catalog, in SQLite's words. "" if it is intact."""
    try:
        found = [row[0] for row in copy.execute("PRAGMA main.integrity_check(1)")]
    except sqlite3.DatabaseError as error:
        return str(error)
    return "" if found == ["ok"] else " ".join(found)


def _copy_log(log_file: Path, target: Path) -> None:
    """Copy the log up to the end of its last whole line: another program may be writing the next one right now."""
    if not log_file.exists():
        return
    end_of_last_line = copied = 0
    with open(log_file, "rb") as source, open(target, "wb") as copy:
        while block := source.read(BLOCK_SIZE):
            copy.write(block)
            if b"\n" in block:
                end_of_last_line = copied + block.rindex(b"\n") + 1
            copied += len(block)
        copy.truncate(end_of_last_line)
        copy.flush()
        os.fsync(copy.fileno())  # SQLite does the same for the catalog: the disk may be unplugged right after that


def _give_name(unfinished: Path, catalog_name: str) -> Backup:
    """Rename a complete backup. No other one is ever replaced, not even if another program makes it at the same moment."""
    moment = datetime.now().replace(microsecond=0)
    for number in itertools.count(1):
        folder = unfinished.with_name(f"{moment:{_MOMENT_FORMAT}}{f'-{number}' if number > 1 else ''}")
        if folder.exists():
            continue
        try:
            unfinished.rename(folder)
        except OSError:
            if folder.exists():
                continue
            raise
        return Backup(folder, moment, number, folder / catalog_name)
    raise AssertionError("unreachable")


# --- the folder with the backups -----------------------------------------------------------


def _folder_to_use(db: sqlite3.Connection, status: BackupStatus) -> Path:
    """The folder for the next backup. If it isn't there, or must not be used, that is an error that says why."""
    if status.folder is None:
        folder = _own_folder_in(db, catalog_file(db).parent)
        try:
            folder.mkdir(exist_ok=True)
        except OSError as error:
            raise HashtrailError(f"There can't be any backups in {folder.parent}: {error.strerror}.") from error
        return folder
    # This one is never created here. If its disk isn't connected, it would come into being in the empty place where the
    # disk is mounted, on another disk.
    folder = Path(status.folder)
    is_there = ask_disk(os.path.isdir, status.folder, if_silent=None)
    if is_there is None:
        raise HashtrailError(f"There was no backup, because the disk of {folder} doesn't answer.")
    if not is_there:
        raise HashtrailError(f"There was no backup, because {folder} isn't there. Is its disk connected?")
    _refuse_scanned_folder(db, folder)
    return folder


def _refuse_scanned_folder(db: sqlite3.Connection, folder: Path) -> None:
    """hashtrail never writes to a folder that it scans, whatever it is about. Its own folder is an exception."""
    if folder.parent == path_as_on_disk(catalog_file(db).parent):
        return
    root = find_root_containing(db, folder)
    if root is not None:
        raise HashtrailError(
            f"There can't be any backups in {folder.parent}, because it is a part of the root {root.name}: hashtrail never "
            "writes to folders that it scans. Please choose another one."
        )


def _own_folder_in(db: sqlite3.Connection, parent: Path) -> Path:
    """The folder in `parent` for the backups of this catalog: one that has some already, or a new one.

    There can be backups of another catalog, e.g. of another computer if this is a folder on a NAS, or of a former catalog.
    Nothing would be lost if they got mixed up, but nobody could tell anymore which one is which.
    """
    name = catalog_file(db).name
    for number in itertools.count(1):
        folder = parent / f"{BACKUP_FOLDER_NAME}{f'-{number}' if number > 1 else ''}"
        if not folder.exists():
            return folder
        backups = list_backups(folder, name)
        if backups and _have_scans_in_common(db, backups[0]):
            return folder
        if not backups and not any(_NAME.fullmatch(name) for name in os.listdir(folder)):
            return folder  # it is empty, or hashtrail was killed while it made the first one
    raise AssertionError("unreachable")


def _have_scans_in_common(db: sqlite3.Connection, backup: Backup) -> bool:
    """True if this is a backup of this catalog, or if the catalog was once restored from this backup."""
    query = "SELECT id, kind, source, started_at, finished_at, stats FROM scan"
    try:
        with closing(sqlite3.connect(address_to_read(backup.catalog), uri=True)) as copy:
            scans_there = set(copy.execute(query))
    except sqlite3.Error:  # it can't be read, so nobody knows whose it is
        return False
    return any(tuple(scan) in scans_there for scan in db.execute(query))


def find_backups(catalog: Path) -> list[Backup]:
    """The backups of a catalog, the newest first, without opening it: it can be damaged, or gone. Nothing if their disk isn't there."""
    chosen = read_status(catalog).folder
    if chosen is not None:
        is_there = ask_disk(os.path.isdir, chosen, if_silent=False)
        return list_backups(Path(chosen), catalog.name) if is_there else []
    # There can also be some of a former catalog. Without the current one, nobody knows whose they are, but the newest ones win.
    backups = [backup for folder in backup_folders_next_to(catalog) for backup in list_backups(folder, catalog.name)]
    return sorted(backups, key=lambda backup: (backup.made_at, backup.number), reverse=True)


def find_backups_if_lost(catalog: Path) -> list[Backup]:
    """If the catalog is gone, or nothing was ever scanned in it, but there are backups: these, the newest first. Else, nothing.

    Then, the history seems to be lost, and the user has to hear of the backups. An empty file, e.g. after the disk was full, is a
    new catalog for SQLite, and as soon as any part of hashtrail has opened it, for everybody else, too.
    """
    if catalog.exists() and catalog.stat().st_size > 0:
        try:
            with closing(sqlite3.connect(f"file:{quote(os.fsencode(catalog))}?mode=ro", uri=True)) as db:
                if db.execute("SELECT highest > 0 FROM used_scan_ids").fetchone()[0]:  # maybe all roots were removed since
                    return []
        except sqlite3.Error:  # it is damaged, or no catalog at all. That is explained when it is opened
            return []
    return find_backups(catalog)


def list_backups(folder: Path, catalog_name: str) -> list[Backup]:
    """The backups of a catalog with this name in a folder, the newest first. Nothing if the folder can't be read."""
    backups = []
    try:
        entries = [Path(entry.path) for entry in os.scandir(folder)]
    except OSError:
        return []
    for place in entries:
        match = _NAME.fullmatch(place.name)
        if match and (place / catalog_name).is_file():
            try:
                made_at = datetime.strptime(match["moment"], _MOMENT_FORMAT)
            except ValueError:  # such as the 31st of February: not from hashtrail
                continue
            backups.append(Backup(place, made_at, int(match["number"] or 1), place / catalog_name))
    return sorted(backups, key=lambda backup: (backup.made_at, backup.number), reverse=True)


# --- deleting old ones ---------------------------------------------------------------------


def _delete_superfluous(folder: Path, catalog: Path) -> int:
    """Delete old backups of this catalog, as far as nothing gets lost. Returns how many."""
    _delete_unfinished(folder, catalog)
    remaining = list_backups(folder, catalog.name)
    kept_anyway = _worth_keeping(remaining)
    deleted = 0
    for old in reversed(list(remaining)):  # the oldest first
        if old in kept_anyway:
            continue
        # Only what is still there counts. So whatever was in a deleted one is always in another one.
        others = [other for other in remaining if other is not old]
        has_it = next((other for other in others if _has_everything(other, old)), None)
        if has_it is not None and _delete_folder(old.folder, catalog.name):
            remaining.remove(old)
            deleted += 1
            log.info("backup.deleted", folder=str(old.folder), everything_is_in=str(has_it.folder))
    return deleted


def _worth_keeping(backups: Sequence[Backup]) -> list[Backup]:
    """The newest ones, and the last one of each of the last months. (`backups` has the newest first.)"""
    last_of_month: dict[tuple[int, int], Backup] = {}
    for backup in backups:
        last_of_month.setdefault((backup.made_at.year, backup.made_at.month), backup)
    return [*backups[:KEEP_NEWEST], *itertools.islice(last_of_month.values(), KEEP_MONTHS)]


def _has_everything(backup: Backup, other: Backup) -> bool:
    """True if nothing would be lost without `other`, because everything that is in it is in `backup`, too.

    - Every scan, every version of a file, every hash, and every mark of what was discarded. The history of a root that was
      removed from the catalog is only in backups from before that. And if somebody has begun a new catalog, or has gone back
      to an old one, both have something that the other one doesn't have.
    - The whole log. If it was deleted, a new one was begun.

    Besides, `backup` must be intact, and nothing else may be in the folder of `other`. If anything can't be read, the answer
    is no.
    """
    try:
        names = {name for name in os.listdir(other.folder) if not _CLUTTER.fullmatch(name)}
        if not names <= {other.catalog.name, LOG_FILE_NAME}:
            return False  # somebody uses it, or has put something there
        if other.log.exists() and not _begins_with(backup.log, other.log):
            return False
        with closing(sqlite3.connect(address_to_read(backup.catalog), uri=True)) as db:
            db.execute("ATTACH DATABASE ? AS other", (address_to_read(other.catalog),))
            in_other = {name for (name,) in db.execute("SELECT name FROM other.sqlite_master WHERE type = 'table'")}
            for table, is_there in _IS_THERE.items():
                if table in _NEW_SINCE_FORMAT_8 - in_other:
                    continue
                missing = db.execute(
                    f"""
                    SELECT 1 FROM other.{table} AS there
                    WHERE NOT EXISTS (SELECT 1 FROM main.{table} AS here WHERE {is_there})
                    LIMIT 1
                    """
                ).fetchone()
                if missing is not None:
                    return False
            return not problems_of(db)
    except (OSError, sqlite3.Error):
        return False


def address_to_read(catalog: Path) -> str:
    """For SQLite, to open a backup without changing anything, not even its folder."""
    return f"file:{quote(os.fsencode(catalog))}?mode=ro&immutable=1"


def _begins_with(file: Path, beginning: Path) -> bool:
    """True if `file` has everything that is in `beginning`, and maybe more after that."""
    with open(file, "rb") as whole, open(beginning, "rb") as part:
        while block := part.read(BLOCK_SIZE):
            if whole.read(len(block)) != block:
                return False
    return True


def _delete_unfinished(folder: Path, catalog: Path) -> None:
    """What stayed because hashtrail was killed while it made a backup, or another copy of the catalog, some time ago."""
    for place in {folder, catalog.parent}:
        for name in os.listdir(place):
            unfinished = place / name
            if not _UNFINISHED_FILE.fullmatch(name) or time.time() - unfinished.stat().st_mtime < STALE_AFTER_SECONDS:
                continue
            if unfinished.is_dir():
                _delete_folder(unfinished, catalog.name)
            else:
                unfinished.unlink(missing_ok=True)


def _delete_folder(folder: Path, catalog_name: str) -> bool:
    """Delete a backup, finished or not. Only hashtrail's own files: if there is anything else, that stays, and its folder."""
    if not folder.is_dir():
        return False
    try:
        if not _UNFINISHED_NAME.fullmatch(folder.name):  # half of it must not look like a backup
            folder = folder.rename(folder.with_name(f"hashtrail-{uuid.uuid4().hex}.unfinished"))
        for name in os.listdir(folder):
            if name in (catalog_name, f"{catalog_name}-journal", LOG_FILE_NAME) or _CLUTTER.fullmatch(name):
                (folder / name).unlink(missing_ok=True)  # (on some disks, a Mac deletes "._x" together with "x")
        folder.rmdir()
    except OSError as error:
        log.warning("backup.not_deleted", folder=str(folder), reason=error.strerror)
        return False
    return True


# --- for the user --------------------------------------------------------------------------


@dataclass(frozen=True)
class BackupOverview:
    """What there is to know about the backups of a catalog."""

    is_on: bool
    folder: Path
    backups: tuple[Backup, ...]  # the newest first; also those of a former catalog in the same place
    when: str  # one is made, in a sentence
    what: str  # there is, in a sentence
    problem: str  # what doesn't work; "" if all is well
    is_on_same_disk: bool  # as the catalog: if that breaks, both are gone


def look_at_backups(db: sqlite3.Connection) -> BackupOverview:
    """Look which backups there are. That can take a moment, if they are on a network disk."""
    catalog = catalog_file(db)
    status = read_status(catalog)
    if status.folder is not None:
        folder = Path(status.folder)
    else:
        try:
            folder = _own_folder_in(db, catalog.parent)
        except sqlite3.DatabaseError:  # the catalog is damaged. Then it is all the more important to see the backups
            found = find_backups(catalog)
            folder = found[0].folder.parent if found else catalog.with_name(BACKUP_FOLDER_NAME)
    is_there = ask_disk(os.path.isdir, str(folder), if_silent=False)
    # Next to the catalog, there can also be some of a former one, in a folder of their own. If it was lost, and a new one was
    # begun, these are the ones that the user is looking for.
    backups = tuple(find_backups(catalog)) if is_there or status.folder is None else ()
    when = (
        "hashtrail makes a backup of the catalog and the log once a day, if something was scanned or imported since the last one."
        if status.is_on
        else "hashtrail makes no backups of the catalog and the log by itself."
    )
    problem = status.problem
    if backups:
        size = format_size(sum(backup.size for backup in backups))
        last = f"{backups[0].made_at:%Y-%m-%d %H:%M}"
        what = f"There {'is' if len(backups) == 1 else 'are'} {plural(len(backups), 'backup')} ({size}), the last one from {last}."
    elif status.folder is not None and not is_there:
        last = f" The last one is from {format_local(status.made_at)}." if status.made_at else ""
        what = f"They can't be looked at right now.{last}"
        problem = problem or f"{folder} isn't there. Is its disk connected?"
    else:
        what = "There is none yet."
    # Looking at a disk that doesn't answer would never end. And without it, there can be an empty folder in its place.
    is_on_same_disk = (is_there or status.folder is None) and _is_on_same_disk(catalog, folder)
    return BackupOverview(status.is_on, folder, backups, when, what, problem, is_on_same_disk)


def describe_last_backup(catalog: Path) -> tuple[str, bool]:
    """In a few words, when the last backup was made, and whether something is wrong. Doesn't look at the backups themselves."""
    status = read_status(catalog)
    if not status.is_on:
        return "Backups are off", False
    day = format_local(status.made_at).split(" ")[0]
    return f"Last backup: {day}" if day else "No backup yet", bool(status.problem)


def _is_on_same_disk(catalog: Path, folder: Path) -> bool:
    """True if the backups are lost together with the catalog if a disk breaks. False if that can't be told.

    Two volumes can be on one disk, and two shares on one NAS. What is in iCloud Drive, or in the folder of another cloud, is also somewhere else.
    """
    home = Path.home() / "Library"
    if any(folder.is_relative_to(home / cloud) for cloud in ("Mobile Documents", "CloudStorage")):
        return False
    place = folder if folder.exists() else folder.parent
    if not place.exists() or not catalog.exists():
        return False
    return disk_behind(place, is_there=True).key == disk_behind(catalog, is_there=True).key
