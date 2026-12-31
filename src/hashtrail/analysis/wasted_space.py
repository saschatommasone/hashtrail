"""Which folders waste the most space? That is where cleaning up is worth the most.

duplicates.py answers that for single files. Here, all duplicates in a folder and in its subfolders are added up: what could
go from there, because a copy stays somewhere else. If all copies of a content are in the folder itself, one of them has to
stay. (So if two folders are copies of each other, both are in the list. But only one of them can go.)

Every folder contains the waste of its subfolders. A list of all would mostly say the same thing again and again: "usb", "usb/old",
"usb/old/Photos". So only the most telling ones are listed (see `most_telling_folders`), and none of them lies in another one.
"""

import sqlite3
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from itertools import groupby
from operator import itemgetter

from hashtrail.analysis.locations import Location
from hashtrail.catalog.database import about_one_moment
from hashtrail.catalog.roots import first_roots_on_same_disks, list_roots
from hashtrail.paths import split
from hashtrail.scan.results import ScanCancelled
from hashtrail.steps import StopCheck

NEARLY_ALL = 0.95  # if so much of a folder could go, it is shown itself, and not its subfolders
MOST_OF_IT = 0.8  # if big subfolders hold so much of the waste, they are shown, and not the folder
BIG_SUBFOLDER = 0.1  # holds at least so much of the waste

CONTENTS_BETWEEN_STOP_CHECKS = 5_000


@dataclass(eq=False)  # each one is only equal to itself: comparing them with all of their subfolders would take long
class FolderWaste:
    """What could go from a folder and its subfolders."""

    location: Location
    wasted_bytes: int = 0
    wasted_files: int = 0
    total_bytes: int = 0  # of all files in the folder, also of those that exist only once
    subfolders: list["FolderWaste"] = field(default_factory=list, repr=False)  # directly in it

    @property
    def share(self) -> float:
        """Which part of the folder could go: 1.0 is all of it."""
        return self.wasted_bytes / self.total_bytes if self.total_bytes else 0.0


def find_wasteful_folders(
    db: sqlite3.Connection,
    *,
    root_names: Sequence[str] = (),
    min_size: int = 1,
    across_roots: bool = False,
    limit: int | None = 50,
    should_stop: StopCheck = lambda: False,
) -> list[FolderWaste]:
    """The most telling folders, those that waste the most space first. The options are the same as for `find_duplicates`.

    `should_stop` is asked regularly; if it returns True, ScanCancelled is raised.
    """
    top_folders = measure_waste(db, root_names=root_names, min_size=min_size, across_roots=across_roots, should_stop=should_stop)
    folders = [found for top in top_folders for found in most_telling_folders(top)]
    folders.sort(key=lambda folder: (-folder.wasted_bytes, folder.location.label))
    return folders[:limit] if limit is not None else folders


def most_telling_folders(folder: FolderWaste) -> list[FolderWaste]:
    """Where the waste of a folder is: in a few of its subfolders (or in theirs), or all over it."""
    if not folder.wasted_bytes:
        return []
    big_ones = [below for below in folder.subfolders if below.wasted_bytes >= BIG_SUBFOLDER * folder.wasted_bytes]
    covered = sum(below.wasted_bytes for below in big_ones)
    if folder.share >= NEARLY_ALL or covered < MOST_OF_IT * folder.wasted_bytes:
        return [folder]
    return [found for below in big_ones for found in most_telling_folders(below)]


@about_one_moment
def measure_waste(
    db: sqlite3.Connection,
    *,
    root_names: Sequence[str] = (),
    min_size: int = 1,
    across_roots: bool = False,
    should_stop: StopCheck = lambda: False,
) -> list[FolderWaste]:
    """The top folders of all roots, each with all of its subfolders below it. (See `find_wasteful_folders`.)"""
    roots = {root.id: root for root in list_roots(db) if not root_names or root.name in root_names}
    folders: dict[tuple[int, str], FolderWaste] = {}
    around: dict[int, tuple[FolderWaste, ...]] = {}  # folder id -> the folder itself, and all folders above it
    first_roots, disks = first_roots_on_same_disks(db), {}  # folder id -> a root that stands for its disk

    def get(root_id: int, path: str) -> FolderWaste:
        if (root_id, path) not in folders:
            folder = folders[root_id, path] = FolderWaste(Location(roots[root_id].name, roots[root_id].path, path))
            if path:
                get(root_id, split(path)[0]).subfolders.append(folder)
        return folders[root_id, path]

    for folder_id, root_id, path in db.execute("SELECT id, root_id, path FROM folder"):
        if root_id in roots:
            chain = [get(root_id, path)]
            while path:
                path = split(path)[0]
                chain.append(get(root_id, path))
            around[folder_id] = tuple(chain)
            disks[folder_id] = first_roots[root_id]
    for folder_id, size in db.execute(
        """
        SELECT v.folder_id, SUM(c.size) FROM file_version AS v JOIN content AS c ON c.id = v.content_id
        WHERE v.removed_in_scan_id IS NULL AND v.mtime_ns IS NOT NULL GROUP BY v.folder_id
        """
    ):
        for folder in around.get(folder_id, ()):
            folder.total_bytes += size or 0

    cursor = db.cursor()
    cursor.row_factory = None  # for a million files, plain tuples make a difference
    cursor.execute(
        """
        SELECT v.content_id, c.size, v.folder_id, v.id, v.inode
        FROM file_version AS v JOIN content AS c ON c.id = v.content_id
        WHERE v.removed_in_scan_id IS NULL AND v.mtime_ns IS NOT NULL  -- not those that are only in an imported list
          AND c.size > 0 AND c.size >= ?
        ORDER BY v.content_id
        """,
        (min_size,),
    )
    for number, (_, rows) in enumerate(groupby(cursor, key=itemgetter(0))):
        if number % CONTENTS_BETWEEN_STOP_CHECKS == 0 and should_stop():
            raise ScanCancelled("The search was cancelled.")
        files = [row for row in rows if row[2] in around]
        if len(files) > 1:
            _add_waste(files, around, disks, across_roots)
    return [folders[key] for key in folders if key[1] == ""]


def _add_waste(
    files: Sequence[tuple], around: dict[int, tuple[FolderWaste, ...]], disks: dict[int, int], across_roots: bool
) -> None:
    """Add what could go because of one content. `files` are all files that have it."""
    size = files[0][1]
    # Several names of one file (hard links, see duplicates.py) take no extra space. It is only gone if all of them are.
    names_of_copy: dict[object, list[tuple[FolderWaste, ...]]] = defaultdict(list)
    for _, _, folder_id, version_id, inode in files:
        names_of_copy[version_id if inode is None else (disks[folder_id], inode)].append(around[folder_id])
    if len(names_of_copy) < 2:
        return
    if across_roots and len({id(folders[-1]) for names in names_of_copy.values() for folders in names}) < 2:  # the last one is the root's
        return
    copies_in: dict[int, int] = defaultdict(int)  # number of copies that are completely in a folder
    found: dict[int, FolderWaste] = {}
    for names in names_of_copy.values():
        for folder in names[0]:
            if all(folder in others for others in names[1:]):
                copies_in[id(folder)] += 1
                found[id(folder)] = folder
    for key, count in copies_in.items():
        could_go = min(count, len(names_of_copy) - 1)  # one copy has to stay, here or somewhere else
        found[key].wasted_bytes += could_go * size
        found[key].wasted_files += could_go
