"""Opening the catalog (an SQLite database file): creating it, upgrading older ones, and saving copies of it."""

import functools
import itertools
import os
import re
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Concatenate, ParamSpec, TypeVar

import structlog

from hashtrail.catalog.schema import MIGRATIONS, SCHEMA, SCHEMA_VERSION
from hashtrail.errors import HashtrailError
from hashtrail.paths import catalog_name

log = structlog.get_logger(__name__)

P = ParamSpec("P")
Answer = TypeVar("Answer")

# How long to wait while another program (e.g. the GUI during a scan) writes to the catalog.
SECONDS_TO_WAIT_FOR_OTHERS = 30

# The name of a copy says why it was made. Most disks allow 255 bytes for a name, and there are other parts in it.
LONGEST_OCCASION = 150


class NoCatalogYet(HashtrailError):
    """There is no catalog at the given place, and it wasn't supposed to be created."""

    def __init__(self, path: Path):
        super().__init__(
            f"There is no catalog at {path}.", "Scan a folder to create it, e.g.: hashtrail scan ~/Pictures"
        )


def open_catalog(path: Path, must_exist: bool = False) -> sqlite3.Connection:
    """Open the catalog at `path`. It is created if needed, unless it `must_exist`.

    Rows can be read like dicts (row["name"]), and changes are saved with `commit()`.
    Keep the catalog on a local disk: SQLite's file locking is unreliable on network shares.
    A connection may only be used by the thread that opened it.
    """
    if must_exist and not path.exists():
        raise NoCatalogYet(path)
    try:
        if not must_exist:
            path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(path, timeout=SECONDS_TO_WAIT_FOR_OTHERS)
    except (OSError, sqlite3.OperationalError) as error:
        reason = getattr(error, "strerror", None) or str(error)
        raise HashtrailError(f"The catalog {path} can't be opened: {reason}.") from error
    try:
        _refuse_foreign_file(db, path)  # before anything is written to it
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        _use_write_ahead_log(db)
        # Safe together with WAL, and makes the frequent commits during a scan much faster.
        db.execute("PRAGMA synchronous = NORMAL")
        _create_or_upgrade(db, path)
    except BaseException:
        db.close()
        raise
    return db


def about_one_moment(ask: Callable[Concatenate[sqlite3.Connection, P], Answer]) -> Callable[Concatenate[sqlite3.Connection, P], Answer]:
    """For a function that asks the catalog several questions: all of them are about the moment when it begins.

    Otherwise, a scan that is running, e.g. in the background, could store something in between. If it has found out that a file
    was moved, the file would be in the list of its old folder, and then also in the list of the new one: like a copy.

    During a transaction, SQLite shows everything as it was at the beginning, and nobody has to wait because of that. That needs
    its write-ahead log, which doesn't work on some network disks. There, a scan could fail if an answer takes long, so there is no
    transaction.
    """

    @functools.wraps(ask)
    def ask_in_transaction(db: sqlite3.Connection, *arguments: P.args, **options: P.kwargs) -> Answer:
        with one_moment(db):
            return ask(db, *arguments, **options)

    return ask_in_transaction


@contextmanager
def one_moment(db: sqlite3.Connection) -> Iterator[None]:
    """The same for several answers that belong together, e.g. "everything has a backup", and why that may be wrong.

    If a scan got to its end in between, the first one would be from before that, and the doubt that it isn't complete would be gone.
    """
    if db.in_transaction or db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":  # it is a part of a bigger question, or not possible
        yield
        return
    db.execute("BEGIN")
    try:
        yield
    finally:
        db.rollback()  # it has only read


def catalog_file(db: sqlite3.Connection) -> Path:
    """The file an open catalog is stored in."""
    return Path(db.execute("PRAGMA database_list").fetchone()[2])


def save_copy(db: sqlite3.Connection, occasion: str) -> Path:
    """Save the whole catalog as it is now, in a new file next to it. Returns that file.

    The copy is a catalog like any other: it can be opened, and has the whole history. The `occasion`, e.g.
    "before removing photos", becomes a part of its name.
    """
    catalog = catalog_file(db)
    # In a file name, not every character of a root's name is possible, nor any length.
    readable_occasion = re.sub(r"[^\w.]+", "-", occasion).encode()[:LONGEST_OCCASION].decode(errors="ignore").strip("-")
    name = f"{catalog.stem}-{datetime.now():%Y-%m-%d-%H%M%S}-{readable_occasion}"
    names = itertools.chain([f"{name}.db"], (f"{name}-{number}.db" for number in itertools.count(2)))
    # Half a copy must not look like a whole one, nor get mixed up with one that another program is saving.
    unfinished = catalog.with_name(f"hashtrail-{uuid.uuid4().hex}.unfinished")
    try:
        target = sqlite3.connect(unfinished)
        try:
            copy_into(db, target)
        finally:
            target.close()
        copy = _give_free_name(unfinished, map(catalog.with_name, names))
    except BaseException as error:  # also Ctrl-C
        for file in (unfinished, unfinished.with_name(f"{unfinished.name}-journal")):  # SQLite's helper stays on a full disk
            file.unlink(missing_ok=True)
        if isinstance(error, (OSError, sqlite3.Error)):
            reason = getattr(error, "strerror", None) or str(error)
            raise HashtrailError(f"A copy of the catalog could not be saved in {catalog.parent}: {reason}.") from error
        raise
    log.info("catalog.copied", copy=str(copy))
    return copy


def copy_into(db: sqlite3.Connection, copy: sqlite3.Connection) -> None:
    """Write the whole catalog as it is now into another, empty database.

    That works at any time, also while another program is scanning. The copy is a single file then.
    """
    db.backup(copy)
    copy.execute("PRAGMA journal_mode = DELETE")  # else, it would need SQLite's helper files next to it


def _give_free_name(file: Path, names: Iterable[Path]) -> Path:
    """Rename a file to the first of these (endless) names that is free. No other file is ever replaced.

    Not even one that another program makes at the same moment. Looking first, and then renaming, would do that.
    """
    for name in names:
        try:
            os.link(file, name)
        except FileExistsError:
            continue
        except OSError:  # this disk doesn't know hard links, e.g. FAT
            if name.exists():
                continue
            file.rename(name)
        else:
            file.unlink()
        return name


def _refuse_foreign_file(db: sqlite3.Connection, path: Path) -> None:
    """Only touch new files and hashtrail's own catalogs, never another program's database."""
    try:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    except sqlite3.OperationalError as error:  # e.g. no permission to read it
        raise HashtrailError(f"The catalog {path} can't be opened: {error}.") from error
    except sqlite3.DatabaseError as error:
        if error.sqlite_errorcode & 0xFF == sqlite3.SQLITE_CORRUPT:  # a database, but damaged. Then it helps to go back to a backup
            raise
        raise HashtrailError(f"{path} is not a hashtrail catalog.") from None
    if tables and "file_version" not in tables:
        raise HashtrailError(f"{path} is a database of another program, not a hashtrail catalog.")


def _use_write_ahead_log(db: sqlite3.Connection) -> None:
    """Write-ahead logging: reading the catalog (e.g. in the GUI) doesn't block a running scan.

    A catalog keeps this setting, so only a new one really changes here. Unlike everywhere else,
    SQLite then fails at once if another program is using the catalog, so the waiting is done here.
    """
    give_up_at = time.monotonic() + SECONDS_TO_WAIT_FOR_OTHERS
    while True:
        try:
            db.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as error:
            is_busy = error.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY  # the last byte is the kind of error
            if not is_busy or time.monotonic() > give_up_at:
                raise
            time.sleep(0.01)


def _create_or_upgrade(db: sqlite3.Connection, path: Path) -> None:
    version = _format_version(db)
    if version > SCHEMA_VERSION:
        raise HashtrailError(
            f"{path} uses catalog format {version}, but this version of hashtrail only "
            f"knows formats up to {SCHEMA_VERSION}. Please update hashtrail."
        )
    if version == 0:  # a new, empty catalog
        _apply(db, SCHEMA, SCHEMA_VERSION)
        return
    if version == SCHEMA_VERSION:
        return
    save_copy(db, f"before the upgrade to format {SCHEMA_VERSION}")  # the history must survive, whatever happens
    db.create_function("nfc", 1, catalog_name, deterministic=True)
    for next_version in range(version + 1, SCHEMA_VERSION + 1):
        _apply(db, MIGRATIONS[next_version], next_version)
        log.info("catalog.upgraded", catalog=str(path), format=next_version)


def _apply(db: sqlite3.Connection, script: str, new_version: int) -> None:
    """Run an SQL script and set the format version: either all of it happens, or nothing."""
    try:
        db.executescript(f"BEGIN IMMEDIATE; {script} ; PRAGMA user_version = {new_version}; COMMIT;")
    except sqlite3.Error:
        db.rollback()
        if _format_version(db) < new_version:  # else another program did it at the same moment
            raise


def _format_version(db: sqlite3.Connection) -> int:
    return db.execute("PRAGMA user_version").fetchone()[0]
