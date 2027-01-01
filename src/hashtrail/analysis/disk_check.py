"""Looking at the disks right now: for the backup check (coverage.py), for the places of a file (file_history.py), and
for cleaning up (cleanup.py).

The catalog says what the last scan has found. Before anybody deletes something, the files and their
copies are looked at once more: are they still there, and still the same files?
"""

import os
import sqlite3
import stat
import sys
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from hashtrail.analysis.asked_ahead import AskedAhead, Question
from hashtrail.analysis.locations import Location
from hashtrail.catalog.roots import Root
from hashtrail.catalog.sql import to_sqlite_integer
from hashtrail.mounted_disks import are_different_disks
from hashtrail.paths import catalog_name, join
from hashtrail.remote.helper import InodeNumbers
from hashtrail.scan.known_files import FEW_FILES
from hashtrail.scan.walker import SF_DATALESS
from hashtrail.steps import StopCheck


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
    scan_id: int = 0  # the scan that has found it there first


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
        """See `keeps_numbers`. Looks at some files that haven't changed since the last scan."""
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

    def __init__(self, db: sqlite3.Connection, checked_folder: Path | None, should_stop: StopCheck = lambda: False):
        """`checked_folder` is where the folder is that the backup check is about: a file in there is no copy.

        None if there is no such folder, or if it can't be looked at.
        """
        self.ahead = AskedAhead(should_stop)  # whoever looks at many files can ask for them ahead: see `ask_about`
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
        place, details = self.ahead.answer(self._see_copy, copy)
        return self._problem_with(copy, place, details), details

    def ask_about(self, file: Location, copy: Copy) -> list[Question]:
        """Somebody will look at this copy of the file in a moment. For slow disks: many of these questions are asked at the same time."""
        questions = [self.ahead.ask(self._see_copy, copy)]
        if self._checked_folder is not None:  # else, the file isn't on this computer
            questions.append(self.ahead.ask(self._see, file))
        return questions

    def is_not_really_empty(self, location: Location) -> bool:
        """True if a file seems to be empty, but isn't: see `has_only_resource_fork`."""
        return self.ahead.answer(self._has_only_resource_fork, location)

    def ask_whether_empty(self, location: Location) -> list[Question]:
        """Somebody will want to know that in a moment."""
        return [self.ahead.ask(self._has_only_resource_fork, location)]

    def _has_only_resource_fork(self, location: Location) -> bool:
        return has_only_resource_fork(self.place_of(location))

    def _see(self, location: Location) -> tuple[Path, os.stat_result | None]:
        """Where a file is on the disk, and what the disk says about it."""
        place = self.place_of(location)
        return place, details_of(place)

    def _see_copy(self, copy: Copy) -> tuple[Path, os.stat_result | None]:
        """The same for a copy. Also finds out about its folder what `_problem_with` wants to know."""
        place, details = self._see(copy.location)
        if details is not None:
            folder = self._folder_of(copy, place)
            if self._real_folder(folder) == folder:
                self._is_in_checked_folder(folder)
        return place, details

    def _folder_of(self, copy: Copy, place: Path) -> Path:
        """Where the folder of a copy should be, if none of the folders between it and its root is a symbolic link."""
        return self._real_folder(copy.root.path) / place.parent.relative_to(copy.root.path)

    def _problem_with(self, copy: Copy, place: Path, details: os.stat_result | None) -> str:
        """Why this copy can't be relied on, as far as its disk tells. "" if it can."""
        folder = self._folder_of(copy, place)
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

    def is_same_file_elsewhere(self, checked_file: Location, copy: Location, other: os.stat_result | None) -> bool:
        """True if these are probably the same file, because the same share is mounted in two places. `other` is what the disk says about the copy.

        Then the system gives the two places different numbers (st_dev), but the file has the same one.
        """
        if self._checked_folder is None:  # e.g. on another machine: a file with this path here is another one
            return False
        _, one = self.ahead.answer(self._see, checked_file)
        if one is None or other is None or one.st_dev == other.st_dev or one.st_ino != other.st_ino:
            return False
        return not self.are_on_different_disks(checked_file, copy)

    def could_be_one_file(self, one: Location, details: os.stat_result | None, other: Location, other_details: os.stat_result | None) -> bool:
        """True if two places are the same file on the disk, or if that can't be ruled out. The details are what the disk says about them.

        It can have two names there (hard links). Or it is reached in two ways, see `is_same_file_elsewhere`.
        """
        if details is None or other_details is None:
            return True  # one of them isn't there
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
