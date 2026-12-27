"""Making sure that only one scan (or import, or change of a root) at a time writes to a catalog.

Two scans at once, e.g. one in the GUI and one in the terminal, would record the same
changes twice. The lock is a file next to the catalog, "catalog.db.lock". The operating
system releases it when the program ends, even if it crashes, so it can't get stuck.
Reading the catalog needs no lock.
"""

import sqlite3
import time
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path

import structlog

from hashtrail.catalog.database import catalog_file
from hashtrail.errors import HashtrailError

try:
    import fcntl
except ImportError:  # not available on Windows: scans there aren't protected from each other
    fcntl = None

log = structlog.get_logger(__name__)

SECONDS_TO_WAIT = 0.3  # somebody may only be looking whether the catalog is locked


class CatalogBusy(HashtrailError):
    """Something else is changing the catalog right now."""

    def __init__(self):
        super().__init__("Another scan or import is using this catalog. Please try again when it's done.")


def lock_file_for(catalog_path: Path) -> Path:
    return catalog_path.with_name(catalog_path.name + ".lock")


def catalog_lock(db: sqlite3.Connection) -> AbstractContextManager[None]:
    """Be the only one who changes the catalog during the `with` block, or raise CatalogBusy.

    Can't be nested: only take the lock in functions that are called from outside.
    """
    return lock_for_file(catalog_file(db))


@contextmanager
def lock_for_file(catalog_path: Path) -> Iterator[None]:
    """The same for a catalog that isn't open, e.g. because it is damaged."""
    if fcntl is None:
        yield
        return
    with open(lock_file_for(catalog_path), "w") as lock_file:
        give_up_at = time.monotonic() + SECONDS_TO_WAIT
        while True:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > give_up_at:
                    raise CatalogBusy from None
                time.sleep(0.02)
            except OSError as error:  # some network disks don't support locks
                log.warning("catalog.not_locked", reason=error.strerror)
                break
        yield  # closing the file releases the lock


def is_locked(db: sqlite3.Connection) -> bool:
    """True if somebody is changing the catalog right now: this program, or another one."""
    try:
        with catalog_lock(db):
            return False
    except CatalogBusy:
        return True
