"""Looking at the disks right now: for the backup check (coverage.py), for the places of a file (file_history.py), and
for cleaning up (cleanup.py).

The catalog says what the last scan has found. Before anybody deletes something, the files and their
copies are looked at once more: are they still there, and still the same files?
"""

import os
import sqlite3
import stat
import sys
import time
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from hashtrail.analysis.locations import Location
from hashtrail.catalog.roots import Root
from hashtrail.catalog.scans import CompleteScan, complete_scans, last_scan_of
from hashtrail.catalog.sql import to_sqlite_integer
from hashtrail.catalog.unreadable import NOT_FOUND
from hashtrail.mounted_disks import are_different_disks
from hashtrail.paths import catalog_name, join
from hashtrail.remote.helper import InodeNumbers
from hashtrail.scan.hashing import read_and_hash
from hashtrail.scan.known_files import FEW_FILES
from hashtrail.scan.results import ScanCancelled
from hashtrail.scan.walker import SF_DATALESS
from hashtrail.timestamps import to_nanoseconds
from hashtrail.units import format_size, plural

CHANGED_WITH_OLD_DATE = "it has another content now, although its size and date are the same"
TOO_BIG = "it is too big to read it once more"


@dataclass(frozen=True)
class Copy:
    """A file with a certain content, as the last scan has seen it."""

    version_id: int
    root: Root
    location: Location
    size: int | None
    mtime_ns: int | None  # None: only known from an imported manifest
    inode: int | None
    found_at: str  # when a scan has found it there
    scan_id: int = 0  # which one


class InodeCheck:
    """Was a file replaced by another one since the last scan, although size and modification time are the same?

    Then it has another inode number. But that says nothing if the disk gives its files other numbers each
    time it is mounted, as some network disks do. A few other files on the disk show whether that is the case.
    """

    SAMPLE_SIZE = 50  # files to compare
    MAX_FILES_TO_TRY = 1000  # many of them can be on other disks, or gone

    def __init__(self, db: sqlite3.Connection):
        self._db = db
        self._numbers: dict[int, InodeNumbers] = {}  # root id -> how scans of the root count
        self._is_reliable: dict[tuple[int, str], bool] = {}  # (root id, disk) -> does the disk keep its numbers?

    def was_replaced(self, root: Root, place: Path, details: os.stat_result, inode: int | None) -> bool:
        """True if the file at `place` (`details` is what the disk says) isn't the one that had this inode."""
        if inode is None or details.st_size == 0:  # an empty file can have any number, and holds nothing
            return False
        number, disk = self._number_and_disk(root, place, details)
        return number != inode and self.keeps_numbers(root, disk)

    def keeps_numbers(self, root: Root, disk: str) -> bool:
        """False if most files on a disk have another number than at the last scan. (A few files are no proof.)

        `disk` is where it is mounted, relative to the root's folder ("": the disk of that folder).
        """
        if (root.id, disk) not in self._is_reliable:
            self._is_reliable[root.id, disk] = self._look_at_sample(root, disk)
        return self._is_reliable[root.id, disk]

    def _look_at_sample(self, root: Root, disk: str) -> bool:
        # Multiplying with a big odd number mixes the order, so that the files come from everywhere.
        rows = self._db.execute(
            """
            SELECT f.path AS folder, v.name, c.size, v.mtime_ns, v.inode
            FROM file_version AS v
            JOIN folder  AS f ON f.id = v.folder_id
            JOIN content AS c ON c.id = v.content_id
            WHERE f.root_id = ? AND v.removed_in_scan_id IS NULL AND v.inode IS NOT NULL AND c.size > 0
            ORDER BY v.id * 2654435761 % 4294967296
            LIMIT ?
            """,
            (root.id, self.MAX_FILES_TO_TRY),
        )
        same_count = other_count = 0
        for row in rows:
            place = root.path / join(row["folder"], row["name"])
            details = details_of(place)
            if details is None or (details.st_size, to_sqlite_integer(details.st_mtime_ns)) != (row["size"], row["mtime_ns"]):
                continue
            number, disk_of_file = self._number_and_disk(root, place, details)
            if disk_of_file == disk:
                same_count += number == row["inode"]
                other_count += number != row["inode"]
            if same_count + other_count == self.SAMPLE_SIZE:
                break
        return other_count <= max(FEW_FILES, same_count)

    def _number_and_disk(self, root: Root, place: Path, details: os.stat_result) -> tuple[int, str]:
        """The number that a scan of the root would record for a file right now, and the disk that it is on."""
        if root.id not in self._numbers:
            self._numbers[root.id] = InodeNumbers(root_folder=str(root.path))
        numbers, folder = self._numbers[root.id], str(place.parent)
        return to_sqlite_integer(numbers.unique(details, folder)), numbers.place_of_disk(details, folder)


class DiskCheck:
    """Looks at files on the connected disks right now."""

    GONE_OR_CHANGED = "the copy is gone or has changed since the last scan"
    ONLY_IN_CLOUD = "the copy is only in the cloud, not on this Mac"

    def __init__(self, db: sqlite3.Connection, checked_folder: Path | None):
        """`checked_folder` is where the folder is that the backup check is about: a file in there is no copy.

        None if there is no such folder, or if it can't be looked at.
        """
        self._inodes = InodeCheck(db)
        self._checked_folder = identity_of(checked_folder) if checked_folder is not None else None
        # What was found out about folders, to look at each only once:
        self._real_folders: dict[Path, Path] = {}
        self._lies_in_checked_folder: dict[Path, bool] = {}
        self._names: dict[Path, dict[str, str]] = {}  # folder -> {name in the catalog: name on the disk}

    def problem_with(self, copy: Copy) -> str:
        """Why a copy can't be relied on. Empty if it can."""
        return self.look_at(copy)[0]

    def look_at(self, copy: Copy) -> tuple[str, os.stat_result | None]:
        """The same, and what the disk says about the copy. (On a network disk, asking twice would take twice as long.)"""
        details = details_of(self.place_of(copy.location))
        return self._problem_with(copy, details), details

    def _problem_with(self, copy: Copy, details: os.stat_result | None) -> str:
        place = self.place_of(copy.location)
        root_folder = self._real_folder(copy.root.path)
        folder = root_folder / place.parent.relative_to(copy.root.path)
        if self._real_folder(folder) != folder:
            return self.GONE_OR_CHANGED  # a folder above it was replaced with a symbolic link
        if details is None or not stat.S_ISREG(details.st_mode):  # a symbolic link may lead right into the checked folder
            return self.GONE_OR_CHANGED
        if getattr(details, "st_flags", 0) & SF_DATALESS:
            return self.ONLY_IN_CLOUD
        # Without a modification time, it is only listed in a manifest, which the user asked for by name.
        if copy.mtime_ns is not None and (
            (details.st_size, to_sqlite_integer(details.st_mtime_ns)) != (copy.size, copy.mtime_ns)
        ):
            return self.GONE_OR_CHANGED
        if self._is_in_checked_folder(folder):
            return "the same file, reached in another way, not a copy"
        if self._inodes.was_replaced(copy.root, place, details, copy.inode):
            return self.GONE_OR_CHANGED
        return ""

    def are_hard_links(self, checked_file: Location, copy: Location) -> bool:
        """True if these are two names of one file on the same disk.

        That could still be the same name twice, but not if `problem_with` accepts the copy: then it lies
        outside of the checked folder.
        """
        one, other = details_of(self.place_of(checked_file)), details_of(self.place_of(copy))
        if one is None or other is None:
            return False
        return (one.st_dev, one.st_ino) == (other.st_dev, other.st_ino) and one.st_nlink > 1

    def are_on_different_disks(self, checked_file: Location, copy: Location) -> bool:
        """True if these are certainly two files, because they are on different disks."""
        return are_different_disks(self.place_of(checked_file), self.place_of(copy))

    def is_same_file_elsewhere(self, checked_file: Location, copy: Location) -> bool:
        """True if these are probably the same file, because the same share is mounted in two places.

        Then the system gives the two places different numbers (st_dev), but the file has the same one.
        """
        if self._checked_folder is None:  # e.g. on another machine: a file with this path here is another one
            return False
        one, other = details_of(self.place_of(checked_file)), details_of(self.place_of(copy))
        if one is None or other is None or one.st_dev == other.st_dev or one.st_ino != other.st_ino:
            return False
        return not self.are_on_different_disks(checked_file, copy)

    def could_be_one_file(self, one: Location, other: Location) -> bool:
        """True if two places are the same file on the disk, or if that can't be ruled out.

        It can have two names there (hard links). Or it is reached in two ways, see `is_same_file_elsewhere`.
        """
        details, other_details = details_of(self.place_of(one)), details_of(self.place_of(other))
        if details is None or other_details is None:
            return True  # one of them has just disappeared
        if details.st_ino != other_details.st_ino:
            return False
        return details.st_dev == other_details.st_dev or not self.are_on_different_disks(one, other)

    def find_same_places(self, locations: Iterable[Location]) -> set[Location]:
        """If several of these places lead to one and the same file: all but one of them, preferably those behind a link.

        A share can also be mounted in two places. Then the system gives these different numbers (st_dev), but the file has the same
        one. Two names of a file (hard links) are two places: if one of them is deleted, the content stays.
        """
        same = set()
        seen: dict[int, list[tuple[Path, int]]] = defaultdict(list)  # inode number -> (where it really is, number of the disk)
        for location in sorted(locations, key=self._is_behind_link):
            place = self.without_links(self.place_of(location))
            details = details_of(place)
            if details is None:
                continue
            if any(
                place == other or (details.st_dev != other_disk and not are_different_disks(place, other))
                for other, other_disk in seen[details.st_ino]
            ):
                same.add(location)
            else:
                seen[details.st_ino].append((place, details.st_dev))
        return same

    def _is_behind_link(self, location: Location) -> bool:
        place = self.place_of(location)
        return self.without_links(place) != place

    def place_of(self, location: Location) -> Path:
        """Where a file is on the disk.

        On Linux, its name can be written differently there than in the catalog (see paths.catalog_name).
        """
        place = location.disk_path
        may_be_written_differently = not location.path.isascii() or "\\" in location.path
        if not may_be_written_differently or os.path.lexists(place):
            return place
        place = location.root_folder
        for name in location.path.split("/"):
            place /= self._names_in(place).get(name, name)
        return place

    def without_links(self, place: Path) -> Path:
        """Where a file really is, if a folder above it is a symbolic link."""
        return self._real_folder(place.parent) / place.name

    def _names_in(self, folder: Path) -> dict[str, str]:
        if folder not in self._names:
            try:
                names = os.listdir(folder)
            except OSError:
                names = []
            # Reversed: if two names are the same in the catalog, it has recorded the first one.
            self._names[folder] = {catalog_name(name): name for name in sorted(names, reverse=True)}
        return self._names[folder]

    def _real_folder(self, folder: Path) -> Path:
        """The folder without symbolic links."""
        if folder not in self._real_folders:
            self._real_folders[folder] = Path(os.path.realpath(folder))
        return self._real_folders[folder]

    def _is_in_checked_folder(self, folder: Path) -> bool:
        """True if `folder` is the checked folder, or lies in it, however it is reached."""
        if self._checked_folder is None:
            return False
        if folder not in self._lies_in_checked_folder:
            self._lies_in_checked_folder[folder] = identity_of(folder) == self._checked_folder or (
                folder != folder.parent and self._is_in_checked_folder(folder.parent)
            )
        return self._lies_in_checked_folder[folder]


class TouchedFiles:
    """Files that were touched after hashtrail has read them, although their size and date are the same: are they still the same files?

    Every disk notes when anything about a file was changed. Mostly, somebody has only opened, renamed or tagged it. But a few programs
    change a file and give it back its old date, above all for the container of an encrypted disk. No scan notices that, and what
    was a copy isn't one anymore. So such files are read once more, as long as that doesn't take too long.
    """

    MOST_BYTES = 10**9  # in all: some seconds, or a minute on a network disk

    def __init__(self, should_stop: Callable[[], bool] = lambda: False):
        self._should_stop, self._bytes_left = should_stop, self.MOST_BYTES
        self._now = time.time_ns() + 60 * 10**9
        self.not_read: dict[str, tuple[int, int, str]] = {}  # root -> how many files were too big to read them, their size, and an example

    def is_touched(self, touched_ns: int, last_read: str) -> bool:
        """`last_read` is when the scan began that has read the file, in whole seconds. If the clock of a disk is wrong, it says nothing."""
        return to_nanoseconds(datetime.fromisoformat(last_read)) + 10**9 < touched_ns < self._now

    def problem_with(self, place: Path, size: int, sha256: bytes, location: Location) -> str:
        """Read a file. "" if it still has this hash. TOO_BIG if that would take too long: then it is noted in `not_read`."""
        if size > self._bytes_left:
            count, total, example = self.not_read.get(location.root_name, (0, 0, location.label))
            self.not_read[location.root_name] = count + 1, total + size, example
            return TOO_BIG
        self._bytes_left -= size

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
            f"{'it' if count == 1 else 'them'}, although the date is the same, e.g. {example}. Maybe somebody has only renamed, opened or tagged "
            f"{'it' if count == 1 else 'them'}. But a few programs change a file and keep its date, e.g. the container of an encrypted disk. To be "
            f"sure, verify {root_name}, then check again."
            for root_name, (count, size, example) in self.not_read.items()
        ]


class LastReads:
    """When hashtrail has read a file the last time, as far as that is certain."""

    def __init__(self, db: sqlite3.Connection):
        self._db = db
        self._started: dict[int, str] = {}  # scan -> when it began
        self._verifies: dict[int, list[CompleteScan]] = {}  # root -> its verifies

    def of(self, root_id: int, folder: str, scan_id: int) -> str:
        """`scan_id` is the scan that has found the file (in `folder`). A verify after that has read it once more."""
        if root_id not in self._verifies:
            self._started |= dict(self._db.execute("SELECT id, started_at FROM scan WHERE root_id = ?", (root_id,)).fetchall())
            self._verifies[root_id] = [scan for scan in complete_scans(self._db, root_id) if scan.is_verify]
        last_verify = last_scan_of(folder, self._verifies[root_id])
        return max(self._started[scan_id], last_verify.started_at if last_verify else "")


def has_only_resource_fork(place: Path) -> bool:
    """True if a file seems to be empty, but isn't. In old files of a Mac, such as fonts and clippings, everything can be in the resource fork.

    hashtrail doesn't read that part. (Folders with an icon of their own have a file "Icon\\r" like that. Nobody misses it.)
    """
    if sys.platform != "darwin" or place.name == "Icon\r":
        return False
    try:
        return os.stat(f"{place}/..namedfork/rsrc").st_size > 0
    except OSError:
        return False


def details_of(place: Path) -> os.stat_result | None:
    """What the disk says about a file or symbolic link. None if it doesn't exist."""
    try:
        return os.lstat(place)
    except OSError:
        return None


def identity_of(place: Path) -> tuple[int, int] | None:
    """What makes a file or folder itself, whatever path leads to it. None if it doesn't exist."""
    try:
        details = os.stat(place)
    except OSError:
        return None
    return details.st_dev, details.st_ino
