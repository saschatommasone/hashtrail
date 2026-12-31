"""Comparing two folders, file by file: what is only in one of them, what is different, and what is in another place?

similar_folders.py finds pairs of folders that have much in common, and says how much. This says what the differences are.
Files are compared by their places in the two folders, and by their contents. A file with the same content in another place
was moved or renamed, so it isn't missing.

Both folders can be anywhere, also on disks that aren't connected: this is what the last scans have found.

People delete one of two folders that are the same. So if both could be one folder, reached in two ways, that is said.
"""

import heapq
import math
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field

from hashtrail.analysis.blind_spots import doubt_about_age, doubts_about_places, skipped_patterns
from hashtrail.analysis.locations import Location
from hashtrail.analysis.pairing import Pairs, pair_up
from hashtrail.catalog.database import about_one_moment
from hashtrail.catalog.lookalikes import (
    FILES_TO_LOOK_AT,
    MIN_SHARED_FRACTION,
    find_lookalike_roots,
    is_on_another_disk,
    were_moved,
)
from hashtrail.catalog.roots import Root
from hashtrail.catalog.sql import within_folder
from hashtrail.catalog.unreadable import list_unreadable
from hashtrail.errors import HashtrailError
from hashtrail.paths import is_within, join, path_inside, put_into
from hashtrail.scan.results import ScanCancelled
from hashtrail.steps import StopCheck
from hashtrail.units import format_size, plural

ROWS_BETWEEN_STOP_CHECKS = 10_000

# The kinds of differences, in the order in which they are listed.
ONLY_IN_A = "only in A"
ONLY_IN_B = "only in B"
DIFFERENT = "different"  # in the same place, but with another content
MOVED = "in another place"  # the same content is in both, but not in the same place
KINDS = (ONLY_IN_A, ONLY_IN_B, DIFFERENT, MOVED)


@dataclass(frozen=True)
class Difference:
    """A file that isn't the same in both folders."""

    kind: str  # one of KINDS
    path_a: str | None  # where it is in A, relative to that folder; None if it isn't there
    path_b: str | None
    size_a: int | None  # None if it isn't there, or if the size is unknown (imported manifests)
    size_b: int | None
    # Only for files that are different: ONLY_IN_A if B has the content of the file in A nowhere, and the other way round.
    also: tuple[str, ...] = ()

    @property
    def path(self) -> str:
        return self.path_a if self.path_a is not None else self.path_b or ""

    def belongs_to(self, kind: str) -> bool:
        """Whether the list of this kind has to show it.

        Two photos with the same name are different, and each of them is only in one folder. If the list "only in A" didn't show
        them, it could be empty, as if A had nothing of its own and could go.
        """
        return kind == self.kind or kind in self.also


@dataclass(frozen=True)
class Comparison:
    """How two folders differ."""

    folder_a: Location
    folder_b: Location
    differences: list[Difference]  # sorted by kind and path
    same_count: int  # files that have the same content in the same place
    # Contents (not empty ones) that the other folder has nowhere: that is what counts before one of them is deleted.
    contents_only_in_a: int
    contents_only_in_b: int
    doubts: list[str]
    # For the picture of the folders (structure.py): everything in A and in B, and which files belong together.
    files_a: dict[str, "File"] = field(default_factory=dict, repr=False, compare=False)
    files_b: dict[str, "File"] = field(default_factory=dict, repr=False, compare=False)
    pairs: Pairs = field(default_factory=Pairs, repr=False, compare=False)

    def count(self, kind: str) -> int:
        """How many files the list of this kind has."""
        return sum(difference.belongs_to(kind) for difference in self.differences)

    @property
    def are_same(self) -> bool:
        """True if there is the same in the same places."""
        return not self.differences

    @property
    def verdict(self) -> str:
        """The answer in one sentence."""
        if self.are_same:
            return f"A and B are the same: {plural(self.same_count, 'file')}, all in the same places."
        if not self.contents_only_in_a and not self.contents_only_in_b:
            return "A and B have the same contents, but not everything is in the same place."
        if not self.contents_only_in_a:
            return f"All of A is also in B. B has {plural(self.contents_only_in_b, 'content')} more."
        if not self.contents_only_in_b:
            return f"All of B is also in A. A has {plural(self.contents_only_in_a, 'content')} more."
        return (
            f"Both have something that the other one doesn't have: A {plural(self.contents_only_in_a, 'content')}, "
            f"B {plural(self.contents_only_in_b, 'content')}."
        )

    def describe(self) -> str:
        """The numbers behind it, in one sentence."""
        counts = Counter(difference.kind for difference in self.differences)
        sizes = {ONLY_IN_A: "size_a", ONLY_IN_B: "size_b"}
        parts = [f"{self.same_count:,} the same"]
        for kind in KINDS:
            if counts[kind]:
                size = 0
                if kind in sizes:
                    size = sum(getattr(difference, sizes[kind]) or 0 for difference in self.differences if difference.kind == kind)
                parts.append(f"{counts[kind]:,} {kind}{f' ({format_size(size)})' if size else ''}")
        text = f"Files: {', '.join(parts)}."
        elsewhere = Counter(kind for difference in self.differences for kind in difference.also)
        if elsewhere:
            where = " and ".join(f"{elsewhere[kind]:,} in {name}" for kind, name in ((ONLY_IN_A, "A"), (ONLY_IN_B, "B")) if elsewhere[kind])
            one = elsewhere.total() == 1
            text += (
                f" Of those that are different, {where} {'has' if one else 'have'} a content that the other folder has nowhere, so "
                f"{'it is' if one else 'they are'} listed as “only in …”, too."
            )
        return text


def some_of_each_kind(differences: Sequence[Difference], limit: int) -> list[Difference]:
    """At most `limit` of them, in the same order. No kind is left out just because there are too many of another one."""
    counts = Counter(difference.kind for difference in differences)
    room, left = {}, limit
    for number, (kind, count) in enumerate(sorted(counts.items(), key=lambda item: item[1])):  # what one doesn't need is for the others
        room[kind] = min(count, math.ceil(left / (len(counts) - number)))
        left -= room[kind]
    some = []
    for difference in differences:
        if room[difference.kind] > 0:
            room[difference.kind] -= 1
            some.append(difference)
    return some


@about_one_moment
def compare_folders(
    db: sqlite3.Connection,
    root_a: Root,
    path_a: str,
    root_b: Root,
    path_b: str,
    should_stop: StopCheck = lambda: False,
) -> Comparison:
    """Compare what the catalog knows about two folders. If `should_stop` returns True, ScanCancelled is raised."""
    folder_a, folder_b = Location(root_a.name, root_a.path, path_a), Location(root_b.name, root_b.path, path_b)
    if root_a.id == root_b.id and (is_within(path_a, path_b) or is_within(path_b, path_a)):
        raise HashtrailError(f"{folder_a.label} and {folder_b.label} can't be compared, because one of them is in the other one.")
    in_a, in_b = _files_in(db, root_a, path_a, should_stop), _files_in(db, root_b, path_b, should_stop)
    for folder, files in ((folder_a, in_a), (folder_b, in_b)):
        if not files:
            raise HashtrailError(f"The catalog has no files in {folder.label}. Is it spelled right, a folder, and was it scanned?")

    same = {path for path in in_a.keys() & in_b.keys() if in_a[path].content_id == in_b[path].content_id}
    places_a, places_b = _places_of_contents(in_a), _places_of_contents(in_b)
    # Files that are only in one of the folders in this place. Those with the same content belong together.
    contents_a, contents_b = ({path: file.content_id for path, file in files.items()} for files in (in_a, in_b))
    empty = {file.content_id for files in (in_a, in_b) for file in files.values() if file.size == 0}
    pairs = pair_up(contents_a, contents_b, meaningless=empty)

    differences = _different_files(in_a.keys() & in_b.keys() - same, in_a, in_b, places_a, places_b) + _files_in_other_places(in_a, in_b, pairs)
    differences.sort(key=lambda difference: (KINDS.index(difference.kind), difference.path, difference.path_b or ""))

    def count_missing(places: dict[int, list[str]], files: dict[str, File], elsewhere: dict[int, list[str]]) -> int:
        return sum(content not in elsewhere and files[paths[0]].size != 0 for content, paths in places.items())

    return Comparison(
        folder_a,
        folder_b,
        differences,
        len(same),
        count_missing(places_a, in_a, places_b),
        count_missing(places_b, in_b, places_a),
        _doubts_about_two_folders(db, (root_a, path_a), (root_b, path_b), in_a, in_b, same)
        + _doubts(db, (root_a, path_a, folder_a), (root_b, path_b, folder_b)),
        in_a,
        in_b,
        pairs,
    )


@dataclass(frozen=True, slots=True)
class File:
    """What the catalog knows about a file in one of the two folders."""

    content_id: int
    size: int | None
    inode: int | None
    links: int | None  # number of names (hard links) on the disk
    mtime_ns: int | None  # None: only known from an imported list


def _different_files(
    paths: Iterable[str], in_a: dict[str, File], in_b: dict[str, File], places_a: Collection[int], places_b: Collection[int]
) -> list[Difference]:
    """The files that are in the same place in both folders, but with different contents. `places_a` and `places_b` have all contents."""
    differences = []
    for path in paths:
        one, other = in_a[path], in_b[path]
        # Nobody misses an empty file: the answer doesn't count it either (see count_missing).
        only_there = ((ONLY_IN_A, one, places_b), (ONLY_IN_B, other, places_a))
        also = tuple(kind for kind, file, elsewhere in only_there if file.size != 0 and file.content_id not in elsewhere)
        differences.append(Difference(DIFFERENT, path, path, one.size, other.size, also))
    return differences


def _files_in_other_places(in_a: dict[str, File], in_b: dict[str, File], pairs: Pairs) -> list[Difference]:
    """The files whose place is empty in the other folder. If their content is somewhere else there, `pairs` knows where."""
    differences = []
    twins_a, twins_b = dict(pairs.twins), {other for _, other in pairs.twins}
    for path in in_a.keys() - in_b.keys():
        other = twins_a.get(path) or pairs.others_a.get(path)
        kind = ONLY_IN_A if other is None else MOVED
        differences.append(Difference(kind, path, other, in_a[path].size, None if other is None else in_b[other].size))
    for path in in_b.keys() - in_a.keys() - twins_b:
        other = pairs.others_b.get(path)
        kind = ONLY_IN_B if other is None else MOVED
        differences.append(Difference(kind, other, path, None if other is None else in_a[other].size, in_b[path].size))
    return differences


def _files_in(db: sqlite3.Connection, root: Root, folder: str, should_stop: StopCheck) -> dict[str, File]:
    """{path relative to the folder: file} for all current files in it and below it."""
    rows = db.execute(
        f"""
        SELECT f.path AS folder, v.name, v.content_id, c.size, v.inode, v.links, v.mtime_ns
        FROM file_version AS v
        JOIN folder  AS f ON f.id = v.folder_id
        JOIN content AS c ON c.id = v.content_id
        WHERE f.root_id = :root_id AND v.removed_in_scan_id IS NULL AND {within_folder("f.path")}
        """,
        {"root_id": root.id, "folder": folder},
    )
    files = {}
    for number, row in enumerate(rows):
        if number % ROWS_BETWEEN_STOP_CHECKS == 0 and should_stop():
            raise ScanCancelled("The comparison was cancelled.")
        files[path_inside(folder, join(row["folder"], row["name"])) or ""] = File(
            row["content_id"], row["size"], row["inode"], row["links"], row["mtime_ns"]
        )
    return files


def _places_of_contents(files: dict[str, File]) -> dict[int, list[str]]:
    places = defaultdict(list)
    for path, file in files.items():
        places[file.content_id].append(path)
    return dict(places)


def _doubts_about_two_folders(
    db: sqlite3.Connection,
    folder_a: tuple[Root, str],
    folder_b: tuple[Root, str],
    in_a: dict[str, File],
    in_b: dict[str, File],
    same: set[str],
) -> list[str]:
    """Why these may not be two folders on two disks, each with its own files. That matters most of all, so it comes first."""
    doubts, (root_a, _), (root_b, _) = [], folder_a, folder_b
    if root_a.id != root_b.id and (
        root_b.name in find_lookalike_roots(db, root_a) or _are_same_files(folder_a, folder_b, in_a, in_b, same)
    ):
        doubts.append(
            "A and B are probably one and the same folder, reached in two ways, and not copies of each other. If you delete one "
            "of them, both are gone!"
        )
    if root_a.id == root_b.id:
        files_in_b = {(file.inode, file.content_id) for file in in_b.values() if file.inode is not None}
        count = sum(file.links == 1 and (file.inode, file.content_id) in files_in_b for file in in_a.values())
        if count:
            same_files = plural(
                count, "file in A is the same one on the disk as in B, not a copy", "files in A are the same ones on the disk as in B, not copies"
            )
            doubts.append(
                f"{same_files}. "
                f"Probably, {'it was' if count == 1 else 'they were'} moved after one of the two folders was scanned. Scan {root_a.name} again."
            )
    for name, files in (("A", in_a), ("B", in_b)):
        only_listed = sum(file.mtime_ns is None for file in files.values())
        if only_listed:
            doubts.append(
                f"{plural(only_listed, 'file')} in {name} {'is' if only_listed == 1 else 'are'} only known from an imported list. "
                "Nobody knows whether that is still true."
            )
    return doubts


def _are_same_files(
    folder_a: tuple[Root, str], folder_b: tuple[Root, str], in_a: dict[str, File], in_b: dict[str, File], same: set[str]
) -> bool:
    """True if nearly all files that both have are the same on the disk. The rest of the two roots can be different.

    Not if they were moved from one to the other: that is another doubt.
    """
    (root_a, path_a), (root_b, path_b) = folder_a, folder_b

    def is_one_file(path: str) -> bool:
        one, other = in_a[path], in_b[path]
        if None in (one.inode, other.inode, one.mtime_ns, other.mtime_ns):
            return False
        return one.inode == other.inode and one.mtime_ns // 1000 == other.mtime_ns // 1000  # as in lookalikes.py

    filled = [path for path in same if in_a[path].size != 0]
    shared = list(filter(is_one_file, filled))
    if not shared or len(shared) < MIN_SHARED_FRACTION * len(filled) or is_on_another_disk(root_a, root_b):
        return False
    some = heapq.nsmallest(FILES_TO_LOOK_AT, shared)  # always the same ones
    return not were_moved(root_a, root_b, [(put_into(path_a, path), put_into(path_b, path)) for path in some])


def _doubts(db: sqlite3.Connection, *folders: tuple[Root, str, Location]) -> list[str]:
    """Why something can be different by now."""
    doubts = doubts_about_places(db, list(dict.fromkeys(root.name for root, _, _ in folders)))
    for root, path, place in folders:
        if age := doubt_about_age(db, root, path):
            doubts.append(age)
        unreadable = list_unreadable(db, root.id, path)
        if unreadable:
            doubts.append(
                f"{plural(len(unreadable), 'file or folder', 'files or folders')} in {place.label} could not be read, so what is "
                f"in there is unknown, e.g. {unreadable[0].path} ({unreadable[0].reason})."
            )
        patterns = skipped_patterns(db, root, path)
        if patterns:
            doubts.append(f"Scans of {root.name} skip {', '.join(patterns)}, so nobody knows whether there are such files in {place.label}.")
    return doubts
