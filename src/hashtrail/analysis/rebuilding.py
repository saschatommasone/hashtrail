"""Rebuilding a folder as it was after an earlier scan, from copies of its files that are still somewhere.

The catalog knows what was in a folder after every scan, and where the same contents are now. So a folder that was deleted, or
that was on a disk that is broken, can often be put together again: from a backup, from several disks, from files that were only
moved. What exists nowhere anymore is listed.

hashtrail copies nothing. It writes a script (see rebuild_script.py). That checks the hash of every file it has made.
"""

import shutil
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from hashtrail.analysis.blind_spots import skipped_patterns
from hashtrail.analysis.copying import FreeNames
from hashtrail.analysis.disk_check import Copy, DiskCheck
from hashtrail.analysis.file_history import IN_MANIFEST, LAST_SEEN, THERE, PlacesNow
from hashtrail.analysis.locations import Location
from hashtrail.catalog.database import about_one_moment
from hashtrail.catalog.roots import Root, list_roots
from hashtrail.catalog.sql import within_folder
from hashtrail.errors import HashtrailError
from hashtrail.paths import join, path_inside
from hashtrail.scan.results import ScanCancelled
from hashtrail.scan.targets import path_as_on_disk, root_containing
from hashtrail.shell_scripts import fits_into_script
from hashtrail.steps import StopCheck
from hashtrail.timestamps import format_local
from hashtrail.units import format_size, plural


@dataclass(frozen=True)
class FolderState:
    """What was in a folder after a scan that has changed something in it."""

    scan_id: int
    started_at: str
    files: int
    bytes: int


@dataclass(frozen=True)
class FileToRebuild:
    """A file that was in the folder, and a copy of it that is there right now."""

    path: str  # in the folder
    size: int | None
    mtime_ns: int | None  # the date that it had
    sha256: bytes
    copy: Location
    copy_on_disk: Path
    new_file: Path


@dataclass(frozen=True)
class MissingFile:
    """A file that was in the folder, and can't be brought back right now."""

    path: str
    size: int | None
    why: str


@dataclass(frozen=True)
class RebuildPlan:
    """Which files a folder gets back, where from, and which ones it doesn't."""

    folder: Location
    state: FolderState
    target: Path
    target_root: str  # "" if it isn't in the catalog
    files: tuple[FileToRebuild, ...]
    there_count: int  # files that are in the target folder already
    missing: tuple[MissingFile, ...]
    remarks: tuple[str, ...]
    empty_count: int = 0  # empty files without a copy. Nothing is lost with them, so they are only mentioned

    @property
    def total_bytes(self) -> int:
        return sum(file.size or 0 for file in self.files)

    @property
    def verdict(self) -> str:
        """The answer in one sentence."""
        when = f"{self.folder.label}, as it was on {format_local(self.state.started_at)}"
        found, wanted = len(self.files) + self.there_count, self.state.files - self.empty_count
        if not wanted:
            return f"There were only empty files in {when}."
        if not self.missing:
            what = f"All {wanted:,} files" if wanted > 1 else "The only file"
            if not self.files:
                return f"{what} of {when}: {'they are all' if wanted > 1 else 'it is'} in {self.target} already."
            return f"{what} of {when}, can be brought back ({format_size(self.total_bytes)} to copy)."
        if not found:
            return f"Nothing of {when}, can be brought back right now."
        return f"{found:,} of the {wanted:,} files of {when}, can be brought back ({format_size(self.total_bytes)} to copy)."


@about_one_moment
def folder_states(db: sqlite3.Connection, root: Root, folder: str) -> list[FolderState]:
    """The states of a folder after each scan that has changed something in it, the newest first."""
    rows = db.execute(
        f"""
        SELECT v.added_in_scan_id AS added, v.removed_in_scan_id AS removed, c.size
        FROM file_version AS v JOIN folder AS f ON f.id = v.folder_id JOIN content AS c ON c.id = v.content_id
        WHERE f.root_id = :root_id AND {within_folder("f.path")}
        """,
        {"root_id": root.id, "folder": folder},
    )
    files, size = Counter[int](), Counter[int]()
    for row in rows:
        for scan_id, sign in ((row["added"], 1), (row["removed"], -1)):
            if scan_id is not None:
                files[scan_id] += sign
                size[scan_id] += sign * (row["size"] or 0)
    if not files:
        place = Location(root.name, root.path, folder)
        raise HashtrailError(f"The catalog has never seen files in {place.label}. Is it spelled right, and a folder?")
    started = dict(db.execute("SELECT id, started_at FROM scan WHERE root_id = ?", (root.id,)))
    states, file_count, byte_count = [], 0, 0
    for scan_id in sorted(files):
        file_count += files[scan_id]
        byte_count += size[scan_id]
        states.append(FolderState(scan_id, started[scan_id], file_count, byte_count))
    return states[::-1]


def fullest(states: Sequence[FolderState]) -> FolderState:
    """The state with the most files, of several the newest one: mostly, that is what somebody wants back."""
    return max(states, key=lambda state: (state.files, state.scan_id))


def state_after(states: Sequence[FolderState], scan_id: int) -> FolderState:
    """The state of a folder after any scan of its root: the scan itself may have changed nothing in this folder."""
    earlier = [state for state in states if state.scan_id <= scan_id]
    if not earlier or not earlier[0].files:
        raise HashtrailError("There were no files in this folder at that time.")
    return earlier[0]


@about_one_moment
def plan_rebuilding(
    db: sqlite3.Connection,
    root: Root,
    folder: str,
    target: Path,
    after_scan: int | None = None,
    should_stop: StopCheck = lambda: False,
) -> RebuildPlan:
    """Find a copy of each file that was in `folder` after a scan (by default: when it had the most files), and its place in `target`."""
    place = Location(root.name, root.path, folder)
    states = folder_states(db, root, folder)
    state = fullest(states) if after_scan is None else state_after(states, after_scan)
    target = path_as_on_disk(target)
    if not target.is_dir():
        raise HashtrailError(f"{target} is not a folder. Is its disk connected?")
    if not fits_into_script(target):
        raise HashtrailError(f"There is a line break or the like in the name of {str(target)!r}. Please choose another folder.")

    wanted = db.execute(
        f"""
        SELECT f.path AS folder, v.name, v.content_id, v.mtime_ns, c.size, c.sha256
        FROM file_version AS v JOIN folder AS f ON f.id = v.folder_id JOIN content AS c ON c.id = v.content_id
        WHERE f.root_id = :root_id AND {within_folder("f.path")}
          AND v.added_in_scan_id <= :scan_id AND (v.removed_in_scan_id IS NULL OR v.removed_in_scan_id > :scan_id)
        ORDER BY f.path, v.name
        """,
        {"root_id": root.id, "folder": folder, "scan_id": state.scan_id},
    ).fetchall()
    sources = _Sources(db, {row["content_id"] for row in wanted}, should_stop)
    names = FreeNames(target, root.name, place.disk_path, should_stop)
    files: list[FileToRebuild] = []
    missing: list[MissingFile] = []
    there_count, renamed, empty_count = 0, 0, 0
    for row in wanted:
        if should_stop():
            raise ScanCancelled("The search was cancelled.")
        path = path_inside(folder, join(row["folder"], row["name"])) or ""
        source = sources.find(row["content_id"], target / path)
        if source is None and row["size"] == 0:
            empty_count += 1
            continue
        if source is None:
            missing.append(MissingFile(path, row["size"], sources.why_not(row["content_id"])))
            continue
        copy, copy_on_disk = source
        new_file = None if copy_on_disk == target / path else names.find_free_one(copy_on_disk, Path(path))
        if new_file is None:
            there_count += 1
        elif not fits_into_script(new_file):
            missing.append(MissingFile(path, row["size"], f"there is a line break or the like in its name. Copy it yourself: {copy.label}"))
        else:
            renamed += new_file != target / path
            files.append(FileToRebuild(path, row["size"], row["mtime_ns"], row["sha256"], copy, copy_on_disk, new_file))

    target_root = root_containing(list_roots(db), target, host=None)
    remarks = sources.advice([row["content_id"] for row in wanted if row["size"] != 0])
    if empty_count:
        remarks.append(f"{plural(empty_count, 'empty file is', 'empty files are')} left out.")
    skipped = skipped_patterns(db, root, folder)
    if skipped:
        remarks.append(f"Scans of {root.name} skip {', '.join(skipped)}: if there were such files, hashtrail doesn't know them.")
    if there_count and files:
        remarks.append(f"{plural(there_count, 'file is', 'files are')} in {target} already.")
    if renamed:
        remarks.append(f"{plural(renamed, 'file gets', 'files get')} another name or folder, because there is something else in {target}.")
    target_name = target_root.name if target_root else ""
    plan = RebuildPlan(place, state, target, target_name, tuple(files), there_count, tuple(missing), tuple(remarks), empty_count)
    free = shutil.disk_usage(target).free
    if free < plan.total_bytes:
        raise HashtrailError(f"There isn't enough space in {target}: {format_size(plan.total_bytes)} are needed, and {format_size(free)} are free.")
    return plan


class _Sources:
    """Where contents are right now. Each place is looked at on the disk, if it is connected."""

    def __init__(self, db: sqlite3.Connection, content_ids: set[int], should_stop: StopCheck):
        self._disk, self._should_stop = DiskCheck(db, checked_folder=None), should_stop
        self._places = PlacesNow(db)
        self._copies: dict[int, list[Copy]] = defaultdict(list)
        self._states: dict[int, Counter[tuple[str, str]]] = {}  # content -> (state, root): how often. Only of those without a source
        rows = db.execute(
            """
            SELECT v.id, v.content_id, f.root_id, f.path AS folder, v.name, v.mtime_ns, v.inode, c.size, s.started_at
            FROM file_version AS v JOIN folder AS f ON f.id = v.folder_id JOIN content AS c ON c.id = v.content_id
            JOIN scan AS s ON s.id = v.added_in_scan_id
            WHERE v.removed_in_scan_id IS NULL
            ORDER BY v.id
            """
        )
        for row in rows:
            if row["content_id"] in content_ids:
                root = self._places.roots[row["root_id"]]
                where = Location(root.name, root.path, join(row["folder"], row["name"]), row["mtime_ns"] is None)
                copy = Copy(row["id"], root, where, row["size"], row["mtime_ns"], row["inode"], row["started_at"])
                self._copies[row["content_id"]].append(copy)

    def find(self, content_id: int, wanted: Path) -> tuple[Location, Path] | None:
        """A copy that is there right now. If there is one in the wanted place already, that one."""
        copies = sorted(self._copies.get(content_id, []), key=lambda copy: self._disk.place_of(copy.location) != wanted)
        states = Counter[tuple[str, str]]()
        for copy in copies:
            if self._should_stop():
                raise ScanCancelled("The search was cancelled.")
            state = self._places.state_of(copy)
            place = self._disk.place_of(copy.location)
            if state == THERE and fits_into_script(place):
                return copy.location, place
            states[state, copy.root.name] += 1
        self._states[content_id] = states
        return None

    def why_not(self, content_id: int) -> str:
        """Why there is no copy that can be used."""
        states = self._states[content_id]
        if not states:
            return "it exists nowhere anymore"
        if roots := sorted({root for state, root in states if state == LAST_SEEN}):
            return f"there is a copy in {', '.join(roots)}, which can't be looked at right now"
        if roots := sorted({root for state, root in states if state == IN_MANIFEST}):
            return f"only an imported list knows a copy, in {', '.join(roots)}"
        return "its copies can't be used: " + ", ".join(sorted({f"{state} ({root})" for state, root in states}))

    def advice(self, content_ids: Sequence[int]) -> list[str]:
        """Which disks to connect, and what is gone for good."""
        waiting = Counter[str]()
        gone = 0
        for content_id in content_ids:
            states = self._states.get(content_id)
            if states is None:
                continue
            roots = {root for state, root in states if state == LAST_SEEN}
            waiting.update(roots)
            gone += not states
        remarks = []
        for name, count in waiting.most_common():
            root = next(root for root in self._places.roots.values() if root.name == name)
            how = "It is on another machine: copy them from there yourself" if root.is_remote else "Connect its disk, and look again"
            remarks.append(f"{plural(count, 'more file is', 'more files are')} in {root.name_with_note}, according to its last scan. {how}.")
        if gone:
            remarks.append(f"{plural(gone, 'file exists', 'files exist')} nowhere anymore.")
        return remarks
