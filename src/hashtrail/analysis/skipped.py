"""What do scans skip, and how much is that? For everybody whose NAS counts more files than hashtrail.

A scan leaves out thumbnails, recycle bins and the like (see scan/excludes.py), and symbolic links. It counts them, but doesn't look into skipped
folders: it would have to list every thumbnail of a NAS each time. So how many files are in there, only `look_at_skipped` can tell, right now on
the disk, if somebody wants to know.
"""

import json
import os
import sqlite3
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hashtrail.analysis.asked_ahead import AskedAhead
from hashtrail.analysis.cleanup import refuse_what_cannot_be_looked_at
from hashtrail.analysis.locations import Location
from hashtrail.catalog.database import about_one_moment
from hashtrail.catalog.roots import Root
from hashtrail.catalog.scans import COMPLETE
from hashtrail.paths import catalog_name, join, location
from hashtrail.scan.excludes import ExcludeRules, own_files
from hashtrail.scan.listing import NO_REAL_FILES
from hashtrail.scan.results import ScanCancelled, count_skipped
from hashtrail.scan.targets import path_as_on_disk
from hashtrail.scan.walker import walk_folders
from hashtrail.steps import StopCheck, tell
from hashtrail.timestamps import format_local
from hashtrail.units import format_size, plural


# They have every file many times, once for each day or hour. To count that would take forever, and say nothing.
SNAPSHOTS = ("@Recently-Snapshot", "#snapshot", ".zfs")


@dataclass
class SkippedName:
    """What was skipped for one reason."""

    name: str  # the pattern, e.g. "@eaDir", or another reason (see scan/listing.py)
    folders: int = 0
    files: int = 0
    files_inside: int | None = None  # in these folders, and in all below them. None: nobody has looked
    bytes: int | None = None  # of all these files
    places: list[str] = field(default_factory=list)  # where they are (ROOT:PATH), if somebody has looked


@dataclass(frozen=True)
class SkippedReport:
    """What scans of a folder leave out, and what else they know there."""

    label: str  # the root, or the folder in it that was scanned
    names: tuple[SkippedName, ...]  # the most first
    known_files: int  # how many files the catalog has there
    unreadable: int  # how many files and folders couldn't be read, so they aren't among them
    scanned_at: str | None  # when the scan was that has counted it. None: somebody has looked at the disk right now
    was_counted: bool = True  # False: the last scan is from an older version, which didn't count that
    cannot_be_opened: int = 0  # skipped folders in which nobody can look

    @property
    def was_looked_at(self) -> bool:
        return self.scanned_at is None

    @property
    def files_altogether(self) -> int:
        """Real files. Nobody else counts a symbolic link as one."""
        return sum(name.files + (name.files_inside or 0) for name in self.names if name.name != NO_REAL_FILES)

    @property
    def verdict(self) -> str:
        if not self.was_counted:
            return f"Nobody has counted yet what scans of {self.label} skip."
        folders, files = count_skipped({name.name: (name.folders, name.files) for name in self.names})
        if not folders and not files:
            return f"Nothing is skipped in {self.label}."
        parts = [plural(count, word) for count, word in ((folders, "folder"), (files, "file")) if count]
        if not self.was_looked_at:
            return f"The last scan of {self.label} has skipped {' and '.join(parts)} on purpose."
        size = format_size(sum(name.bytes or 0 for name in self.names))
        return (
            f"In {self.label}, {plural(self.files_altogether, 'file')} ({size}) {'is' if self.files_altogether == 1 else 'are'} skipped on "
            "purpose."
        )

    @property
    def remarks(self) -> list[str]:
        """What the numbers mean, and how sure they are."""
        if not self.was_counted:
            return ["The last scan was made by an older version. The next one will count it. Or have a look at the disk right now."]
        remarks = []
        if self.was_looked_at:
            total = self.known_files + self.files_altogether
            remarks.append(
                f"The catalog has {plural(self.known_files, 'file')} of {self.label}. Together, that makes {total:,}: about as many as "
                "should be there. "
                "If a NAS counts far more, there may be files that it doesn't show to this computer."
            )
        else:
            remarks.append(
                f"That was {format_local(self.scanned_at)}. Scans don't look into skipped folders, so nobody knows how many files are in "
                "there."
            )
        if self.unreadable:
            remarks.append(
                f"{plural(self.unreadable, 'file or folder', 'files or folders')} could not be read by the last scan. That was not on "
                "purpose: see “Files that could not be read…” (hashtrail roots --unreadable)."
            )
        if self.cannot_be_opened:
            remarks.append(f"{plural(self.cannot_be_opened, 'skipped folder')} can't be opened, so there may be more files in there.")
        snapshots = [name.name for name in self.names if name.name in SNAPSHOTS and name.folders]
        if snapshots and self.was_looked_at:
            remarks.append(f"Not counted: what is in {', '.join(snapshots)}. Snapshots have every file many times.")
        return remarks


@about_one_moment
def skipped_by_last_scan(db: sqlite3.Connection, root: Root) -> SkippedReport:
    """What the last scan of the whole root has skipped. If there was none, the last one of a part of it."""
    row = db.execute(
        """
        SELECT subtree, started_at, stats FROM scan
        WHERE root_id = ? AND status = ? AND kind != 'import'
        ORDER BY subtree != '', id DESC LIMIT 1
        """,
        (root.id, COMPLETE),
    ).fetchone()
    subtree, scanned_at, stats = (row["subtree"], row["started_at"], json.loads(row["stats"] or "{}")) if row else ("", "", {})
    names = [SkippedName(name, folders, files) for name, (folders, files) in stats.get("skipped", {}).items()]
    return _report(db, root, subtree, names, scanned_at=scanned_at, was_counted="skipped" in stats)


def look_at_skipped(db: sqlite3.Connection, root: Root, should_stop: StopCheck = lambda: False) -> SkippedReport:
    """What a scan of the root would skip right now, and what is in the skipped folders. Only possible on this computer."""
    refuse_what_cannot_be_looked_at(Location(root.name, root.path, ""), root)
    names: dict[str, SkippedName] = {}
    folders: list[tuple[SkippedName, str]] = []  # (why, where on the disk)
    for listing in walk_folders(path_as_on_disk(root.path), "", ExcludeRules.from_text(root.excludes), skip_files=own_files(db)):
        if should_stop():
            raise ScanCancelled("It was cancelled.")
        tell(f"Looking for what is skipped in {root.name}: {sum(name.folders + name.files for name in names.values()):,} so far", is_same_step=True)
        for left_out in listing.skipped:
            reason = left_out.reason
            is_snapshot = reason in SNAPSHOTS
            name = names.setdefault(reason, SkippedName(reason, files_inside=None if is_snapshot else 0, bytes=None if is_snapshot else 0))
            name.places.append(location(root.name, join(listing.path, catalog_name(left_out.name))) + ("/" if left_out.is_folder else ""))
            if not left_out.is_folder:
                name.files += 1
                name.bytes = (name.bytes or 0) + left_out.size
                continue
            name.folders += 1
            if not is_snapshot:
                folders.append((name, left_out.disk_path))
    cannot_be_opened = 0
    for number, (name, (files, size, problems)) in enumerate(_look_into(folders, should_stop), start=1):
        tell("Counting what is in the skipped folders", number, len(folders), unit="folders")
        name.files_inside += files
        name.bytes += size
        cannot_be_opened += problems
    return _report(db, root, "", list(names.values()), scanned_at=None, cannot_be_opened=cannot_be_opened)


def _report(db: sqlite3.Connection, root: Root, subtree: str, names: list[SkippedName], **details: Any) -> SkippedReport:
    """What was skipped, together with what the catalog knows about the same folder. `details`: the other fields of the report."""
    in_part = "(:folder = '' OR f.path = :folder OR substr(f.path, 1, length(:folder) + 1) = :folder || '/')"
    known = db.execute(
        "SELECT COUNT(*) FROM file_version AS v JOIN folder AS f ON f.id = v.folder_id WHERE f.root_id = :root_id AND "
        f"v.removed_in_scan_id IS NULL AND {in_part}",
        {"root_id": root.id, "folder": subtree},
    ).fetchone()[0]
    unreadable = db.execute("SELECT COUNT(*) FROM unreadable WHERE root_id = ?", (root.id,)).fetchone()[0]
    names.sort(key=lambda name: (-(name.folders + name.files + (name.files_inside or 0)), name.name))
    return SkippedReport(location(root.name, subtree) if subtree else root.name, tuple(names), known, unreadable, **details)


def _look_into(folders: list[tuple[SkippedName, str]], should_stop: StopCheck) -> Iterator[tuple[SkippedName, tuple[int, int, int]]]:
    """How many files are in each of these folders, their size, and how many folders can't be opened.

    Several folders at the same time, because of slow disks.
    """
    ahead, is_over = AskedAhead(should_stop), threading.Event()

    def count(folder: str) -> tuple[int, int, int]:
        return _count_files(folder, is_over.is_set)

    try:
        for name, folder in ahead.one_by_one(folders, lambda item: [ahead.ask(count, item[1])]):
            if should_stop():
                raise ScanCancelled("It was cancelled.")
            yield name, ahead.answer(count, folder)
    finally:
        is_over.set()
        ahead.close()


def _count_files(folder: str, should_stop: StopCheck) -> tuple[int, int, int]:
    files = size = problems = 0
    to_visit = [Path(folder)]
    while to_visit and not should_stop():
        try:
            with os.scandir(to_visit.pop()) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        to_visit.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        files += 1
                        size += entry.stat(follow_symlinks=False).st_size
        except OSError:
            problems += 1
    return files, size, problems
