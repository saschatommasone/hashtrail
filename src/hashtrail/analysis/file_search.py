"""Finding files by their name, size or date: in all roots, also if their disks aren't connected right now.

(file_history.py answers another question: where else is this one file?)

The catalog knows the name, size and modification time of every file, so nothing has to be read. That also means: this is
what the last scans have found. Whether a file is still there is only known when somebody looks at the disk.
"""

import heapq
import re
import sqlite3
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from fnmatch import translate

from hashtrail.analysis.locations import Location
from hashtrail.catalog.database import about_one_moment
from hashtrail.catalog.roots import Root, is_connected, is_gone, list_roots
from hashtrail.errors import HashtrailError
from hashtrail.paths import comparable, join
from hashtrail.scan.results import ScanCancelled
from hashtrail.timestamps import from_nanoseconds, to_nanoseconds
from hashtrail.units import format_size, plural

ROWS_BETWEEN_STOP_CHECKS = 10_000

# What is known about the place of a file. "" for one whose disk is connected: it is probably there.
NOT_CONNECTED = "not connected"
ON_OTHER_MACHINE = "on another machine"
ONLY_IN_LIST = "only in an imported list"
FOLDER_IS_GONE = "the folder of its root is gone"


@dataclass(frozen=True)
class FileQuery:
    """What to look for. What is left empty doesn't matter, but something has to be there.

    words  all of them must occur, in any order, in the name of the file or in the names of the folders above it. Upper and
           lower case don't matter. A word with * or ? stands for the whole name of the file, as in "*.jpg"
    """

    words: str = ""
    root_names: tuple[str, ...] = ()
    min_size: int | None = None
    max_size: int | None = None
    changed_from: datetime | None = None
    changed_until: datetime | None = None
    also_gone: bool = False  # also files that aren't there anymore, as they were at last

    @property
    def is_empty(self) -> bool:
        return not self.words.strip() and all(
            limit is None for limit in (self.min_size, self.max_size, self.changed_from, self.changed_until)
        )


@dataclass(frozen=True)
class FoundFile:
    """A file that matches."""

    location: Location
    size: int | None  # None if unknown (imported manifests)
    changed_at: str | None  # its modification time; None if unknown
    gone_since: str | None  # when a scan found out that it is gone; None as long as the catalog lists it
    state: str  # one of the constants above, or "" if there is nothing special
    note: str = ""  # what the user has written about the root, if its disk isn't connected: maybe where it is


@dataclass(frozen=True)
class SearchResult:
    """The best matches, and how many there are in all."""

    files: list[FoundFile]
    count: int
    total_bytes: int

    def describe(self) -> str:
        """In one sentence."""
        if not self.count:
            return "No file in the catalog matches."
        shown = f" The first {len(self.files):,} are shown." if len(self.files) < self.count else ""
        return f"{plural(self.count, 'file')} ({format_size(self.total_bytes)}).{shown}"


@about_one_moment
def find_files(
    db: sqlite3.Connection, query: FileQuery, limit: int | None = 1000, should_stop: Callable[[], bool] = lambda: False
) -> SearchResult:
    """Files that match the query. First those with all words in their own name, and among them the newest first.

    `should_stop` is asked regularly; if it returns True, ScanCancelled is raised.
    """
    if query.is_empty:
        raise HashtrailError("Say what to look for: a part of the name, a size or a date.")
    roots = {root.id: root for root in list_roots(db) if not query.root_names or root.name in query.root_names}
    states = {root.id: _state_of(root) for root in roots.values()}  # looks at the disks, but only once for each root
    count = total_bytes = 0

    def counted_matches() -> Iterator[tuple]:
        nonlocal count, total_bytes
        for match in _matches(db, query, roots.keys(), should_stop):
            count += 1
            total_bytes += match[5] or 0
            yield match

    best = heapq.nsmallest(limit, counted_matches()) if limit is not None else sorted(counted_matches())
    files = [
        FoundFile(
            Location(roots[root_id].name, roots[root_id].path, path, only_in_manifest=changed_ns is None),
            size,
            from_nanoseconds(changed_ns),
            gone_since,
            "" if gone_since else states[root_id],
            (roots[root_id].note or "") if states[root_id] == NOT_CONNECTED and not gone_since else "",
        )
        for _, _, path, root_id, _, size, changed_ns, gone_since in best
    ]
    return SearchResult(files, count, total_bytes)


def _state_of(root: Root) -> str:
    if root.is_imported:
        return ONLY_IN_LIST
    if root.is_remote:
        return ON_OTHER_MACHINE
    if is_connected(root):
        return ""
    return FOLDER_IS_GONE if is_gone(root) else NOT_CONNECTED


def _matches(
    db: sqlite3.Connection, query: FileQuery, root_ids: Collection[int], should_stop: Callable[[], bool]
) -> Iterator[tuple]:
    """Every match, as (is it only the folder that matches?, -time, path, root id, version id, size, time, gone since).

    Sorted like that, the best matches come first. Looking at the names here, and not in SQL, is as fast, and knows upper
    and lower case in every language.
    """
    words = _Words(query.words)
    folders = {
        folder_id: (root_id, path, words.missing_in_folder(path))
        for folder_id, root_id, path in db.execute("SELECT id, root_id, path FROM folder")
        if root_id in root_ids
    }
    cursor = db.cursor()
    cursor.row_factory = None  # for a million files, plain tuples make a difference
    cursor.execute(*_candidates(query))
    for number, (version_id, folder_id, name, size, changed_ns, gone_since) in enumerate(cursor):
        if number % ROWS_BETWEEN_STOP_CHECKS == 0 and should_stop():
            raise ScanCancelled("The search was cancelled.")
        folder = folders.get(folder_id)
        if folder is None:
            continue
        root_id, folder_path, missing_words = folder
        name_to_compare = comparable(name) if words else ""
        if words.are_in(name_to_compare, missing_words, folder_path):
            is_only_folder = not words.are_in(name_to_compare)
            yield is_only_folder, -(changed_ns or 0), join(folder_path, name), root_id, version_id, size, changed_ns, gone_since


def _candidates(query: FileQuery) -> tuple[str, dict]:
    """SQL (and its parameters) for all files whose size and date match."""
    conditions = []
    if query.also_gone:
        # Of a file that is gone: only its last version. (Earlier versions of files that are there are in their history.)
        conditions.append(
            "(v.removed_in_scan_id IS NULL OR v.id = (SELECT MAX(last.id) FROM file_version AS last"
            " WHERE last.folder_id = v.folder_id AND last.name = v.name))"
        )
    else:
        conditions.append("v.removed_in_scan_id IS NULL")
    limits = {
        "c.size >= :min_size": query.min_size,
        "c.size <= :max_size": query.max_size,
        "v.mtime_ns >= :changed_from": query.changed_from and to_nanoseconds(query.changed_from),
        "v.mtime_ns <= :changed_until": query.changed_until and to_nanoseconds(query.changed_until),
    }
    conditions += [condition for condition, limit in limits.items() if limit is not None]
    sql = f"""
        SELECT v.id, v.folder_id, v.name, c.size, v.mtime_ns, gone.started_at
        FROM file_version AS v
        JOIN content   AS c    ON c.id = v.content_id
        LEFT JOIN scan AS gone ON gone.id = v.removed_in_scan_id
        WHERE {" AND ".join(conditions)}
    """
    return sql, {condition.rpartition(":")[2]: limit for condition, limit in limits.items() if limit is not None}


class _Words:
    """The words of a query. A word is a part of a name, or, with * or ?, a pattern for all of it."""

    def __init__(self, text: str):
        words = comparable(text).split()
        self._parts = tuple(word for word in words if not re.search(r"[*?]", word))
        self._patterns = tuple(re.compile(translate(word.replace("[", "[[]"))) for word in words if re.search(r"[*?]", word))

    def __bool__(self) -> bool:
        return bool(self._parts or self._patterns)

    def missing_in_folder(self, path: str) -> tuple[str, ...]:
        """Those that have to be in the name of the file, because they aren't in the path of its folder."""
        path = comparable(path)
        return tuple(word for word in self._parts if word not in path)

    def are_in(self, name: str, parts: Sequence[str] | None = None, folder: str = "") -> bool:
        """True if the name has these parts (else: all of them), and if it matches all patterns.

        A part such as "norway/img" can begin in the path of the folder.
        """
        for part in self._parts if parts is None else parts:
            if part not in name and ("/" not in part or part not in f"{comparable(folder)}/{name}"):
                return False
        return all(pattern.match(name) for pattern in self._patterns)
