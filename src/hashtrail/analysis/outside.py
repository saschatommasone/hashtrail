"""Reading a folder that isn't in the catalog, e.g. on a memory card, to compare it with the catalog. Nothing of that is stored.

Before a card is emptied, somebody wants to know whether all that is on it was copied. To add every card as a root would be
a nuisance: they all have the same name, and are empty right after that. So its files are read once, and coverage.py checks them
like those of a root.

A file can only have a copy if the catalog knows a content of the same size. So the others don't have to be read. Only an imported list
doesn't say how big its files are: if the user wants to know whether everything is in such a list, all files have to be read.
"""

import sqlite3
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass, field, replace
from pathlib import Path

from hashtrail.analysis.locations import PlaceOutside
from hashtrail.catalog.files import CatalogFile
from hashtrail.catalog.roots import Root, current_host, require_root, suggest_root_name
from hashtrail.catalog.unreadable import NOT_FOUND, SAME_NAME_REASON, UnreadablePath
from hashtrail.errors import HashtrailError
from hashtrail.paths import join
from hashtrail.remote.helper import find_gone
from hashtrail.scan.excludes import ExcludeRules, own_files
from hashtrail.scan.hashing import HashOutcome, LocalHasher
from hashtrail.scan.listing import ObservedFile
from hashtrail.scan.results import ScanCancelled
from hashtrail.scan.walker import walk_folders
from hashtrail.steps import StopCheck

UNKNOWN_CONTENT = -1  # instead of a content's id
JOBS = 4  # files read at the same time
FILES_WAITING = 64
WAIT_SECONDS = 0.2

_ListedFile = tuple[str, ObservedFile]  # (path of its folder, the file)


@dataclass(frozen=True)
class ReadingProgress:
    """How far reading the files of the folder is."""

    bytes_read: int
    bytes_to_read: int


@dataclass
class OutsideFolder:
    """What is in a folder that isn't in the catalog."""

    root: Root  # not in the catalog: it only stands for the folder
    # Folder path -> name -> file. The hash is b"" if it wasn't read. Ids of contents aren't in here: the catalog can change after that.
    files: dict[str, dict[str, CatalogFile]] = field(default_factory=dict)
    unreadable: list[UnreadablePath] = field(default_factory=list)

    def place(self, path: str = "") -> PlaceOutside:
        return PlaceOutside(self.root.name, self.root.path, path)

    def files_with_contents(self, db: sqlite3.Connection) -> dict[str, dict[str, CatalogFile]]:
        """The files, with the ids that their contents have in the catalog right now."""

        def with_content(file: CatalogFile) -> CatalogFile:
            row = db.execute("SELECT id FROM content WHERE sha256 = ?", (file.sha256,)).fetchone() if file.sha256 else None
            return replace(file, content_id=row[0] if row else UNKNOWN_CONTENT)

        return {folder: {name: with_content(file) for name, file in files.items()} for folder, files in self.files.items()}


def read_outside_folder(
    db: sqlite3.Connection,
    folder: Path,
    known: OutsideFolder | None = None,
    on_progress: Callable[[ReadingProgress], None] = lambda progress: None,
    should_stop: StopCheck = lambda: False,
    copy_roots: Sequence[str] = (),
) -> OutsideFolder:
    """List the files of a folder, and read those that could have a copy in the catalog.

    `known` is what was found in it a moment ago: files that look the same since then aren't read once more.
    `copy_roots`: as for `check_outside_folder`. What is only in an imported list only counts if the user has named it.
    """
    if not folder.is_dir():
        raise HashtrailError(f"{folder} is not a folder. Is its disk connected?")
    outside = OutsideFolder(Root(0, suggest_root_name(folder, ()), folder, current_host()))
    before = known.files if known is not None and known.root.path == folder else {}
    to_read = _list_files(db, outside, before, copy_roots, should_stop)
    _read_files(outside, to_read, on_progress, should_stop)
    if not outside.unreadable and not any(outside.files.values()):
        raise HashtrailError(f"There are no files in {folder}.")
    return outside


def _list_files(
    db: sqlite3.Connection,
    outside: OutsideFolder,
    before: Mapping[str, Mapping[str, CatalogFile]],
    copy_roots: Sequence[str],
    should_stop: StopCheck,
) -> list[_ListedFile]:
    """Note in `outside` what is in the folder. Returns the files that have to be read. `before` is what was found there a moment ago."""
    folder = outside.root.path
    # Also of what was discarded on purpose: then it needs no copy, see catalog/discards.py.
    sizes = {row[0] for row in db.execute("SELECT size FROM content UNION SELECT size FROM discarded_content")}
    reads_all = any(_has_unknown_sizes(db, require_root(db, name)) for name in copy_roots)
    to_read = []
    for listing in walk_folders(folder, "", ExcludeRules(), skip_files=own_files(db), before_deleting=True):
        if should_stop():
            raise ScanCancelled("The check was cancelled.")
        if listing.error is not None:
            if listing.path == "":
                raise HashtrailError(f"{folder} can't be read: {listing.error}.")
            outside.unreadable.append(UnreadablePath(listing.path, listing.error))
            continue
        outside.unreadable += [UnreadablePath(join(listing.path, name), reason) for name, reason in listing.unreadable.items()]
        files = outside.files.setdefault(listing.path, {})
        for observed in listing.files:
            if observed.name in files:
                outside.unreadable.append(UnreadablePath(join(listing.path, observed.name), SAME_NAME_REASON))
                continue
            old = before.get(listing.path, {}).get(observed.name)
            is_same = old is not None and (old.inode, old.size, old.mtime_ns) == observed.identity
            sha256 = old.sha256 if is_same else b""
            files[observed.name] = _file(observed, sha256)
            if not sha256 and observed.size and (reads_all or observed.size in sizes):
                to_read.append((listing.path, observed))
    return to_read


def _read_files(
    outside: OutsideFolder, to_read: Sequence[_ListedFile], on_progress: Callable[[ReadingProgress], None], should_stop: StopCheck
) -> None:
    """Read these files, and note their hashes in `outside`."""
    bytes_to_read = sum(observed.size for _, observed in to_read)
    hasher = LocalHasher(JOBS)

    def report() -> None:
        on_progress(ReadingProgress(hasher.bytes_read, bytes_to_read))

    try:
        not_there: list[_ListedFile] = []
        for path, observed, outcome in _read(hasher, to_read, report, should_stop):
            if outcome.vanished:
                not_there.append((path, observed))
            else:
                _note_outcome(outside, path, observed, outcome)
        # Were they deleted? Some network disks also list files that they can't open: see SnapshotRecorder.read_what_is_still_listed.
        gone = set(find_gone(str(outside.root.path), [join(path, observed.name) for path, observed in not_there]))
        still_listed: list[_ListedFile] = []
        for path, observed in not_there:
            if join(path, observed.name) in gone:
                del outside.files[path][observed.name]
            else:
                still_listed.append((path, observed))
        for path, observed, outcome in _read(hasher, still_listed, report, should_stop):
            _note_outcome(outside, path, observed, outcome)
    finally:
        hasher.close()


def _note_outcome(outside: OutsideFolder, path: str, observed: ObservedFile, outcome: HashOutcome) -> None:
    """Note the hash of a file, or why there is none."""
    if outcome.sha256 is not None and (outcome.size, outcome.mtime_ns) == observed.size_and_time:
        outside.files[path][observed.name] = _file(observed, outcome.sha256)
        return
    del outside.files[path][observed.name]
    reason = NOT_FOUND if outcome.vanished else outcome.error or "changed while it was read"
    outside.unreadable.append(UnreadablePath(join(path, observed.name), reason))


def _has_unknown_sizes(db: sqlite3.Connection, root: Root) -> bool:
    query = """
        SELECT EXISTS (
            SELECT 1
            FROM folder AS f
            JOIN file_version AS v ON v.folder_id = f.id AND v.removed_in_scan_id IS NULL
            JOIN content AS c ON c.id = v.content_id
            WHERE f.root_id = ? AND c.size IS NULL
        )
    """
    return bool(db.execute(query, (root.id,)).fetchone()[0])


def _read(
    hasher: LocalHasher, files: Iterable[_ListedFile], report: Callable[[], None], should_stop: StopCheck
) -> Iterator[tuple[str, ObservedFile, HashOutcome]]:
    """Read these files, a few at the same time."""
    to_read, waiting = deque(files), deque[tuple[str, ObservedFile, Future[HashOutcome]]]()
    while to_read or waiting:
        while to_read and len(waiting) < FILES_WAITING:
            path, file = to_read.popleft()
            waiting.append((path, file, hasher.submit(file)))
        path, file, future = waiting[0]
        try:
            outcome = future.result(timeout=WAIT_SECONDS)
        except TimeoutError:
            pass
        else:
            waiting.popleft()
            yield path, file, outcome
        report()
        if should_stop():
            raise ScanCancelled("The check was cancelled.")


def _file(observed: ObservedFile, sha256: bytes) -> CatalogFile:
    return CatalogFile(0, observed.name, UNKNOWN_CONTENT, sha256, observed.size, observed.mtime_ns, observed.inode, observed.links)
