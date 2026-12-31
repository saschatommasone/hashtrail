"""Files that were touched after hashtrail has read them, although their size and date are the same: are they still the same files?

A few programs change a file and give it back its old date, above all for the container of an encrypted disk (VeraCrypt does that by
default). No scan notices it, so what was a copy a year ago still seems to be one. But every disk notes when anything about a file was
changed. Such files are read once more before anybody hears that a folder can be deleted.

Mostly, somebody has only opened, renamed or tagged them. So this must not take long, and must not raise doubts all the time: a film that
was watched, or a hundred photos that were sorted into folders, are no reason. The size tells: that of a container, and of the image of a
disk, can always be divided by 512. By chance, only one in 512 of the other files is like that.
"""

import sqlite3
import time
from datetime import datetime
from pathlib import Path

from hashtrail.analysis.locations import Location
from hashtrail.catalog.scans import CompleteScan, complete_scans, last_scan_of, last_scans_of_parts
from hashtrail.catalog.unreadable import NOT_FOUND
from hashtrail.scan.hashing import read_and_hash
from hashtrail.scan.results import ScanCancelled
from hashtrail.steps import StopCheck
from hashtrail.timestamps import to_nanoseconds
from hashtrail.units import format_size, plural

# What is read once more: so much of possible containers, and as much of other files. That takes some seconds, or a minute on a network disk.
MOST_BYTES = 5 * 10**8
SECTOR = 512

CHANGED_WITH_OLD_DATE = "it has another content now, although its size and date are the same"
TOO_BIG = "it is too big to read it once more"


def can_be_a_container(size: int) -> bool:
    return size > 0 and size % SECTOR == 0


class TouchedFiles:
    """Finds such files, and reads them once more. One object for each answer, because of the limit."""

    def __init__(self, db: sqlite3.Connection, should_stop: StopCheck = lambda: False):
        self._db, self._should_stop = db, should_stop
        self._bytes_left = {True: MOST_BYTES, False: MOST_BYTES}  # can it be a container? -> how much of these files may still be read
        self._now = time.time_ns() + 60 * 10**9
        self._started: dict[int, str] = {}  # scan -> when it began
        self._verifies: dict[int, list[CompleteScan]] = {}  # root -> its verifies
        self.not_read: dict[str, tuple[int, int, str]] = {}  # root -> how many files were too big to read them, their size, and an example

    def is_touched(
        self, root_id: int, folder: str, version_id: int, scan_id: int, size: int, touched_ns: int, was_not_readable: bool = False
    ) -> bool:
        """Was this file touched after hashtrail has read it the last time?

        `folder`: where it is in the root. `scan_id`: the scan that has found it there. `touched_ns`: what the disk says, 0 if it doesn't know.
        `was_not_readable`: the last scan couldn't read it. So the last verify hasn't read it either, although it has got to its end.
        """
        if not 0 < touched_ns < self._now:  # if the clock of a disk is wrong, it says nothing
            return False
        if root_id not in self._verifies:
            self._started |= dict(self._db.execute("SELECT id, started_at FROM scan WHERE root_id = ?", (root_id,)).fetchall())
            self._verifies[root_id] = last_scans_of_parts([scan for scan in complete_scans(self._db, root_id) if scan.is_verify])
        last_verify = last_scan_of(folder, self._verifies[root_id])
        if last_verify and not was_not_readable and not _is_later(touched_ns, last_verify.started_at):
            return False
        if _is_later(touched_ns, self._started[scan_id]):
            return True
        # A file that was moved or renamed is recognised by its number, and not read again. So it can have been read long before `scan_id`.
        return can_be_a_container(size) and _is_later(touched_ns, self._started[self._first_scan_of(version_id, scan_id)])

    def _first_scan_of(self, version_id: int, scan_id: int) -> int:
        """The scan that has found the same file first, maybe under another name."""
        # The "+" is for SQLite: search by the number, because some contents exist ten thousand times.
        row = self._db.execute(
            """
            SELECT MIN(former.added_in_scan_id)
            FROM file_version AS v
            JOIN folder AS f ON f.id = v.folder_id
            JOIN file_version AS former
              ON former.inode = v.inode AND +former.content_id = v.content_id AND former.mtime_ns = v.mtime_ns
            JOIN folder AS former_folder ON former_folder.id = former.folder_id AND former_folder.root_id = f.root_id
            WHERE v.id = ?
            """,
            (version_id,),
        ).fetchone()
        return row[0] or scan_id  # some disks have no numbers

    def problem_with(self, place: Path, size: int, sha256: bytes, location: Location) -> str:
        """Read a file. "" if it still has this hash.

        If that would take too long, and it can be a container: TOO_BIG, and it is noted in `not_read`. Other files are trusted then.
        """
        is_doubtful = can_be_a_container(size)
        if size > self._bytes_left[is_doubtful]:
            if not is_doubtful:
                return ""
            count, total, example = self.not_read.get(location.root_name, (0, 0, location.label))
            self.not_read[location.root_name] = count + 1, total + size, example
            return TOO_BIG
        self._bytes_left[is_doubtful] -= size

        def stop_if_wanted(byte_count: int) -> None:
            if self._should_stop():
                raise ScanCancelled("The check was cancelled.")

        outcome = read_and_hash(place, stop_if_wanted)
        if outcome.sha256 is None:
            return outcome.error or NOT_FOUND
        return "" if outcome.sha256 == sha256 else CHANGED_WITH_OLD_DATE

    def describe(self) -> list[str]:
        """One sentence for each root with files that nobody has read again."""
        return [
            f"{plural(count, 'file')} ({format_size(size)}) of {root_name} {'was' if count == 1 else 'were'} touched after hashtrail had read "
            f"{'it' if count == 1 else 'them'}, although the date is the same, e.g. {example}. Maybe somebody has only opened, renamed or tagged "
            f"{'it' if count == 1 else 'them'}. But if {'this is the container' if count == 1 else 'these are containers'} of an encrypted "
            "disk, the content can be "
            f"another one now: some programs keep the old date. To be sure, verify {root_name}, then check again."
            for root_name, (count, size, example) in self.not_read.items()
        ]


def _is_later(touched_ns: int, scan_started: str) -> bool:
    """The catalog has the times of its scans in whole seconds."""
    return touched_ns > to_nanoseconds(datetime.fromisoformat(scan_started)) + 10**9
