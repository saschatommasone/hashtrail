"""Finding roots that look like the same folder, reached in two ways.

For example, a NAS share can be scanned as a mounted network disk and again over SSH.
That matters, because each file would then count as its own backup. hashtrail can't be sure
that these are the same files, but there are signs for it:

- Nearly all files have the same inode, content and modification time. A disk that was
  cloned block by block looks the same, and so do two roots on one disk if the files were moved
  from one to the other. That can only be told apart as long as both are connected to this computer.
- One root is reached over SSH, the other one is on a network disk, and nearly all files are
  in the same places. Many NAS don't tell a Mac the real inode numbers of their files.
- The folder of one root is now a symbolic link that leads into the other one. That happens if a
  folder is moved, and a link is left in its old place. This is certain, not only a sign.

Empty files don't matter here: some disks (exFAT) have no fixed inode number for them.
"""

import os
import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path

from hashtrail.catalog.database import about_one_moment
from hashtrail.catalog.files import count_current_files
from hashtrail.catalog.roots import Root, is_connected, list_roots, require_root
from hashtrail.mounted_disks import are_different_disks, is_on_network_disk
from hashtrail.paths import join

MIN_SHARED_FRACTION = 0.9  # of the smaller root's files
FILES_TO_LOOK_AT = 50  # on the disk, to see whether they were moved

# Disks and networks round modification times in different ways, FAT even to two seconds.
MAX_TIME_DIFFERENCE_NS = 2 * 10**9


@about_one_moment
def find_lookalike_roots(db: sqlite3.Connection, root: Root) -> list[str]:
    """Names of other roots that seem to contain the same files as `root`, not copies of them."""
    same_inodes = []
    for other in [require_root(db, name) for name in _roots_with_same_inodes(db, root)]:
        if not is_on_another_disk(other, root) and not were_moved(root, other, _some_shared_files(db, root, other)):
            same_inodes.append(other.name)
    same_places = _roots_with_same_places(db, root, find_possible_shares(db, root))
    return sorted({*same_inodes, *same_places, *_roots_behind_a_link(db, root)})


@about_one_moment
def find_lookalike_pairs(db: sqlite3.Connection, root_names: Sequence[str] = ()) -> list[tuple[str, str]]:
    """The names of all roots that seem to contain the same files, two by two. If `root_names` are given: only among those.

    That is the same as asking `find_lookalike_roots` for every root. But there are hardly ever any, and then this is much faster.
    """
    roots = {root.name: root for root in list_roots(db) if not root_names or root.name in root_names}
    pairs = set()
    for root in roots.values() if len(roots) > 1 else ():
        if _can_be_the_smaller_one(db, root) or find_possible_shares(db, root) or _roots_behind_a_link(db, root):
            pairs |= {tuple(sorted((root.name, other))) for other in find_lookalike_roots(db, root) if other in roots}
    return sorted(pairs)


def is_on_another_disk(one: Root, other: Root) -> bool:
    """True if the folders of two roots are certainly on different disks, so that their files can't be the same."""
    return is_connected(one) and is_connected(other) and are_different_disks(one.path, other.path)


def were_moved(one: Root, other: Root, files: Iterable[tuple[str, str]]) -> bool:
    """True if files that two roots have in common were moved from one to the other: right now, none of them is in both.

    `files` are some of them, as (path in the one, path in the other). False if nobody can tell.
    """
    if not is_connected(one) or not is_connected(other):
        return False
    found = {(os.path.lexists(one.path / path), os.path.lexists(other.path / other_path)) for path, other_path in files}
    return (True, True) not in found and not found <= {(False, False)}


def find_possible_shares(db: sqlite3.Connection, root: Root) -> list[Root]:
    """Other roots that could be the same share as `root`: one of the two is reached over SSH, the other as a network disk."""

    def is_network_disk(some_root: Root) -> bool:
        return is_connected(some_root) and is_on_network_disk(some_root.path)

    roots = list_roots(db)
    if root.is_remote:
        return [other for other in roots if is_network_disk(other)]
    remote_roots = [other for other in roots if other.is_remote]
    return remote_roots if remote_roots and is_network_disk(root) else []


def _roots_behind_a_link(db: sqlite3.Connection, root: Root) -> list[str]:
    """The names of other roots that this one really lies in, or that lie in it. No root lies in another one when it is made."""
    if not is_connected(root):
        return []
    others = [other for other in list_roots(db) if other.id != root.id and is_connected(other)]
    place, places = Path(os.path.realpath(root.path)), {other.name: Path(os.path.realpath(other.path)) for other in others}
    return [name for name, other in places.items() if other.is_relative_to(place) or place.is_relative_to(other)]


def is_same_place(path: str, other_path: str) -> bool:
    """True if two files in different roots are in the same place, also if one root is a subfolder of the other one."""
    return path == other_path or path.endswith("/" + other_path) or other_path.endswith("/" + path)


def _roots_with_same_places(db: sqlite3.Connection, root: Root, candidates: list[Root]) -> list[str]:
    """The names of those `candidates` that hold nearly all files of `root` in the same places (or the other way round)."""
    if not candidates:
        return []
    names = {other.id: other.name for other in candidates}
    my_files = {(path, content): (version_id, time) for version_id, content, time, path in _files_with_times(db, root.id)}
    shared: dict[int, tuple[set[int], set[int]]] = {other_id: (set(), set()) for other_id in names}  # files of `root`, files there

    def note(other_id: int, one: tuple[int, int] | None, other: tuple[int, int] | None) -> None:
        if one is not None and other is not None and abs(one[1] - other[1]) <= MAX_TIME_DIFFERENCE_NS:
            shared[other_id][0].add(one[0])
            shared[other_id][1].add(other[0])

    # As in `is_same_place`: one path is the end of the other one. To compare each file with all others that have its content would take
    # hours, if some contents exist ten thousand times. But a path only has a few ends, and each can be looked up.
    for other_id in names:
        files_there = {(path, content): (version_id, time) for version_id, content, time, path in _files_with_times(db, other_id)}
        for (path, content), file in files_there.items():
            for end in _ends_of(path):
                note(other_id, my_files.get((end, content)), file)
        for (path, content), file in my_files.items():
            for end in _ends_of(path):
                note(other_id, file, files_there.get((end, content)))
    file_count = _count_files(db, root.id)
    return [
        names[other_id]
        for other_id, (mine, others) in shared.items()
        if mine and _are_nearly_all(len(mine), len(others), file_count, _count_files(db, other_id))
    ]


def _files_with_times(db: sqlite3.Connection, root_id: int) -> Iterator[tuple[int, int, int, str]]:
    """(id, content, modification time, path) of all current files of a root that aren't empty, and that a scan has seen."""
    rows = db.execute(
        """
        SELECT v.id, v.content_id, v.mtime_ns, f.path, v.name
        FROM folder       AS f
        JOIN file_version AS v ON v.folder_id = f.id AND v.removed_in_scan_id IS NULL AND v.mtime_ns IS NOT NULL
        JOIN content      AS c ON c.id = v.content_id AND c.size IS NOT 0
        WHERE f.root_id = ?
        """,
        (root_id,),
    )
    return ((version_id, content, time, join(folder, name)) for version_id, content, time, folder, name in rows)


def _ends_of(path: str) -> Iterator[str]:
    """ "a/b/c.txt": also "b/c.txt" and "c.txt"."""
    while path:
        yield path
        path = path.partition("/")[2]


def _are_nearly_all(shared: int, shared_there: int, files: int, files_there: int) -> bool:
    """True if two roots have nearly all files of the smaller one in common.

    One file can have many names in one of them (hard links), or be in many subfolders. That doesn't make it more files of the other one. So
    both sides are counted, and the smaller number is right. Then it also doesn't matter which one of the two roots is asked about.
    """
    return min(shared, shared_there) >= MIN_SHARED_FRACTION * min(files, files_there)


def _can_be_the_smaller_one(db: sqlite3.Connection, root: Root) -> bool:
    """False if too many files of the root have no other one with the same inode number and content.

    Then no root that is as big or bigger looks like it. That is mostly clear after a small part of its files.
    """
    count = count_current_files(db, root.id)
    may_be_missing = count - MIN_SHARED_FRACTION * count + 1  # not exactly: the other functions decide
    rows = db.execute(
        """
        SELECT EXISTS (
            SELECT 1 FROM file_version AS other
            WHERE other.inode = mine.inode AND other.id != mine.id AND +other.content_id = mine.content_id
              AND other.removed_in_scan_id IS NULL
        )
        FROM folder       AS f
        JOIN file_version AS mine ON mine.folder_id = f.id AND mine.removed_in_scan_id IS NULL
        JOIN content      AS c    ON c.id = mine.content_id AND c.size IS NOT 0
        WHERE f.root_id = ?
        """,
        (root.id,),
    )
    missing = 0
    for (has_other_one,) in rows:
        missing += not has_other_one
        if missing > may_be_missing:
            return False
    return True


def _count_files(db: sqlite3.Connection, root_id: int) -> int:
    """Number of current files of a root that aren't empty."""
    return db.execute(
        """
        SELECT COUNT(*) FROM folder AS f
        JOIN file_version AS v ON v.folder_id = f.id AND v.removed_in_scan_id IS NULL
        JOIN content      AS c ON c.id = v.content_id AND c.size IS NOT 0
        WHERE f.root_id = ?
        """,
        (root_id,),
    ).fetchone()[0]


def _roots_with_same_inodes(db: sqlite3.Connection, root: Root) -> list[str]:
    """The names of other roots in which nearly all files have the same numbers, contents and dates as in `root`."""
    # Network disks round modification times, so they are compared in microseconds.
    rows = db.execute(
        """
        SELECT other_root.id, other_root.name AS name, COUNT(DISTINCT mine.id) AS shared, COUNT(DISTINCT other.id) AS shared_there
        FROM folder       AS my_folder
        JOIN file_version AS mine         ON mine.folder_id = my_folder.id AND mine.removed_in_scan_id IS NULL
        JOIN content      AS c            ON c.id = mine.content_id AND c.size IS NOT 0
        JOIN file_version AS other        ON other.inode = mine.inode AND other.removed_in_scan_id IS NULL
        JOIN folder       AS other_folder ON other_folder.id = other.folder_id
        JOIN root         AS other_root   ON other_root.id = other_folder.root_id
        WHERE my_folder.root_id = :root_id AND other_root.id != :root_id
          AND +other.content_id = mine.content_id  -- the "+" is for SQLite: search by the number, because some contents exist ten thousand times
          AND other.mtime_ns / 1000 = mine.mtime_ns / 1000
        GROUP BY other_root.id
        """,
        {"root_id": root.id},
    ).fetchall()
    my_files = _count_files(db, root.id) if rows else 0
    return [
        row["name"]
        for row in rows
        if _are_nearly_all(row["shared"], row["shared_there"], my_files, _count_files(db, row["id"]))
    ]


def _some_shared_files(db: sqlite3.Connection, root: Root, other: Root) -> list[tuple[str, str]]:
    """Files with the same inode, content and modification time in two roots, as (path in the root, path in the other one)."""
    rows = db.execute(
        """
        SELECT my_folder.path AS folder, mine.name, other_folder.path AS other_folder, other.name AS other_name
        FROM folder       AS my_folder
        JOIN file_version AS mine         ON mine.folder_id = my_folder.id AND mine.removed_in_scan_id IS NULL
        JOIN content      AS c            ON c.id = mine.content_id AND c.size IS NOT 0
        JOIN file_version AS other        ON other.inode = mine.inode AND other.removed_in_scan_id IS NULL
        JOIN folder       AS other_folder ON other_folder.id = other.folder_id
        WHERE my_folder.root_id = :root_id AND other_folder.root_id = :other_id
          AND +other.content_id = mine.content_id AND other.mtime_ns / 1000 = mine.mtime_ns / 1000  -- "+": as above
        LIMIT :limit
        """,
        {"root_id": root.id, "other_id": other.id, "limit": FILES_TO_LOOK_AT},
    )
    return [(join(row["folder"], row["name"]), join(row["other_folder"], row["other_name"])) for row in rows]
