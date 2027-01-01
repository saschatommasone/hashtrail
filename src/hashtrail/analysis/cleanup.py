"""Which files of a folder could go, because the same content stays somewhere else?

coverage.py answers that for a whole folder: it can be deleted, or it can't. Often it can't, because of a few files. Then
somebody would have to go through all the others one by one. This makes a list of them: every file that could go, together
with a copy that stays.

hashtrail doesn't delete them. It writes a script (see cleanup_script.py) that the user can read, change and run. As that
removes files, the list is even more careful than coverage.py:

- The user says which folder is cleaned up. Files in other places are never in the list.
- The copy that stays isn't in the list itself, so the last copy of a content can't be in it. Not even if it is reached in another
  way, through a link.
- Both files are looked at right now, and must be as the last scan has seen them. So both have to be on disks that are
  connected to this computer. What is only known from a scan or from a list doesn't count.
- Two names of the same file on the disk (hard links) are left alone, and so are two ways to the same file.
- Some files are needed exactly where they are, also if there is a copy: those in packages such as apps and photo
  libraries, hidden ones, and those that belong to the system (see `why_needed_there`). They are left alone. They don't
  count as the copy that stays either, because a program can delete them at any time. The same goes for recycle bins.
- An empty file wastes no space, and may be there on purpose.
"""

import os
import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from itertools import groupby
from pathlib import Path, PurePath

from hashtrail.analysis.disk_check import Copy, DiskCheck
from hashtrail.analysis.locations import FileInfo, Location
from hashtrail.analysis.synced_folders import SyncedFolders, is_link_to_document
from hashtrail.catalog.database import about_one_moment
from hashtrail.catalog.files import current_file_count_by_folder
from hashtrail.catalog.lookalikes import find_lookalike_roots
from hashtrail.catalog.roots import Root, is_connected, list_roots
from hashtrail.catalog.sql import within_folder
from hashtrail.catalog.unreadable import unreadable_version_ids
from hashtrail.errors import HashtrailError
from hashtrail.paths import is_within, join
from hashtrail.scan.excludes import ExcludeRules, can_be_gone_tomorrow, is_in_time_machine
from hashtrail.scan.results import ScanCancelled
from hashtrail.settings import is_backup_folder_name
from hashtrail.shell_scripts import fits_into_script
from hashtrail.steps import StopCheck
from hashtrail.units import format_size, plural

# Folders that a Mac shows as a single file, because everything in them belongs together.
PACKAGES = frozenset(
    """
    .app .appex .bundle .framework .plugin .kext .xpc .prefpane .component .vst .vst3 .clap .aaxplugin .qlgenerator .saver
    .workflow .scptd .lproj .nib .photoslibrary .photolibrary .migratedphotolibrary .aplibrary .musiclibrary .tvlibrary
    .imovielibrary .imovieproject .rcproject .theater .fcpbundle .fcarch .dvdmedia .eyetv .lrdata .lrcat-data .lrlibrary
    .cocatalog .cosession .band .logicx .concert .pages .numbers .key .rtfd .textbundle .graffle .mindnode .scriv .dtbase2 .oo3
    .ofocus .epub .ibooks .mbox .abbu .icbu .xcodeproj .xcworkspace .xcarchive .xcassets .xcresult .playground .dsym .docc
    .sparsebundle .backupbundle .backupdb .pkg .mpkg .download .utm .pvm .vmwarevm
    """.split()
)
# Folders that programs fill by themselves. If single files are missing there, they don't work anymore.
PROGRAM_FOLDERS = frozenset(
    {"node_modules", "site-packages", "dist-packages", "Pods", "DerivedData", "iPhoto Library", "Photo Booth Library"}
)
SYSTEM_FOLDERS = tuple(
    map(Path, ("/System", "/Library", "/Applications", "/usr", "/bin", "/sbin", "/etc", "/private/etc", "/opt/homebrew", "/boot", "/lib"))
)
# In here, programs keep their own files. But the files in iCloud Drive and other clouds are there, too.
USER_LIBRARY = Path.home() / "Library"
CLOUD_FOLDERS = tuple(USER_LIBRARY / name for name in ("Mobile Documents", "CloudStorage"))

_USUAL_CLUTTER = ExcludeRules()  # thumbnails and the like: only in the catalog if the user has switched that off


@dataclass(frozen=True)
class SuperfluousFile:
    """A file that could go, and the copy that stays."""

    file: Location
    stays: Location
    size: int
    file_on_disk: Path  # where they are, with the names as they are written on the disk
    stays_on_disk: Path


@dataclass(frozen=True)
class CleanupPlan:
    """What could go from a folder, and what couldn't."""

    folder: Location
    file_count: int  # files in the folder, without those in the folders to keep
    files: tuple[SuperfluousFile, ...]  # sorted by their places
    left_alone: tuple[FileInfo, ...] = ()  # there is a copy, but something speaks against it: the note says what
    only_inside_count: int = 0  # they have copies, but only in the folder itself, and the user hasn't asked for that
    staying_count: int = 0  # the one of several copies in the folder that stays, if the user has asked for that
    not_connected: tuple[str, ...] = ()  # roots whose copies don't count, because nobody can look at them right now
    backups: tuple[str, ...] = ()  # roots whose copies don't count, because they are backups, and the user hasn't named them
    is_backup: bool = False  # the folder itself is in a backup

    @property
    def total_bytes(self) -> int:
        return sum(file.size for file in self.files)

    @property
    def verdict(self) -> str:
        """The answer in one sentence."""
        if not self.files:
            return f"There is nothing to clean up in {self.folder.label}."
        return (
            f"{len(self.files):,} of the {plural(self.file_count, 'file')} in {self.folder.label} could go "
            f"({format_size(self.total_bytes)}). A copy of each stays, and was seen on the disk just now."
        )

    @property
    def remarks(self) -> list[str]:
        """What isn't in the list, and why: a sentence or two each."""
        remarks = []
        if self.left_alone:
            first = self.left_alone[0]
            remarks.append(
                f"{plural(len(self.left_alone), 'file is', 'files are')} left alone, although there is a copy, e.g. "
                f"{first.location.label}: {first.note}."
            )
        if self.only_inside_count:
            remarks.append(
                f"{plural(self.only_inside_count, 'file has', 'files have')} copies, but only in this folder itself. You can "
                "clean them up, too: then one of them stays."
            )
        if self.not_connected:
            remarks.append(f"Copies in {', '.join(self.not_connected)} don't count, because they can't be looked at right now.")
        if self.backups:
            remarks.append(
                f"Copies in {', '.join(self.backups)} don't count: a backup is meant to be the second copy, not the only one. If you want "
                "them to count, name that root as the place where the copies are."
            )
        if self.is_backup and self.files:
            remarks.append(f"{self.folder.root_name} is a backup, so these copies are wanted. Do you really want to remove them?")
        rest = self.file_count - len(self.files) - len(self.left_alone) - self.only_inside_count - self.staying_count
        if rest:
            remarks.append(
                f"{plural(rest, 'file has', 'files have')} no copy where one is needed, or {'is' if rest == 1 else 'are'} too small."
            )
        return remarks

    def without(self, unwanted: Iterable[SuperfluousFile]) -> "CleanupPlan":
        """The same without some files, because the user wants to keep them. Nothing else depends on them."""
        unwanted = set(unwanted)
        return replace(
            self,
            files=tuple(file for file in self.files if file not in unwanted),
            left_alone=(*self.left_alone, *(FileInfo(file.file, file.size, "you want to keep it") for file in unwanted)),
        )


@about_one_moment
def plan_cleanup(
    db: sqlite3.Connection,
    root: Root,
    folder: str,
    keep: Sequence[tuple[Root, str]] = (),
    also_inside: bool = False,
    min_size: int = 1,
    should_stop: StopCheck = lambda: False,
) -> CleanupPlan:
    """Find the files in `folder` (or below it) that could go.

    keep         only if there is a copy in one of these folders, given as (root, path). Nothing in them is ever in the list. If
                 folders lie in each other, the innermost one decides about a file. Without any: a copy anywhere else is enough
    also_inside  if a content has several copies in the folder, but none elsewhere: all but one of them could go. The one
                 with the shortest path stays
    min_size     leave smaller files alone
    should_stop  asked regularly; if it returns True, ScanCancelled is raised
    """
    place = Location(root.name, root.path, folder)
    refuse_what_cannot_be_looked_at(place, root)
    for keep_root, path in keep:
        refuse_what_cannot_be_looked_at(Location(keep_root.name, keep_root.path, path), keep_root)
        if (keep_root.id, path) == (root.id, folder):
            raise HashtrailError(f"{place.label} can't be cleaned up and stay as it is at the same time.")
    finder = _Finder(db, root, folder, keep)
    file_count = finder.count_files_to_clean()
    if file_count == 0:
        raise HashtrailError(f"The catalog has no files in {place.label}. Is it spelled right, a folder, and was it scanned?")

    found: list[SuperfluousFile] = []
    left_alone: list[FileInfo] = []
    only_inside_count = staying_count = 0
    for files in finder.files_with_same_content(min_size):
        if should_stop():
            raise ScanCancelled("The search was cancelled.")
        others = [file for file in files if finder.may_stay(file)]
        without_copy = []
        for file in filter(finder.is_to_clean, files):
            stays, why_not = finder.find_copy(file, others)
            if stays is not None:
                found.append(finder.superfluous(file, stays))
            else:
                without_copy.append((file, why_not))
        if also_inside and len(without_copy) > 1:
            usable = [file for file, _ in without_copy if not finder.problem_with(file)]
            stays_here = min(usable, key=_shortest_path_first, default=None)
            if stays_here is not None:
                staying_count += 1
                others = [stays_here]
                without_copy = [(file, finder.find_copy(file, others)) for file, _ in without_copy if file is not stays_here]
                found += [finder.superfluous(file, stays) for file, (stays, _) in without_copy if stays is not None]
                without_copy = [(file, why_not) for file, (stays, why_not) in without_copy if stays is None]
        if others or (also_inside and len(without_copy) > 1):
            left_alone += [FileInfo(file.location, file.size, why_not) for file, why_not in without_copy]
        elif len(without_copy) > 1:
            only_inside_count += len(without_copy)
    found, in_the_list_itself = finder.sort_out_copies_that_go(found)
    left_alone += in_the_list_itself
    return CleanupPlan(
        place,
        file_count,
        tuple(sorted(found, key=lambda file: file.file.path)),
        tuple(sorted(left_alone, key=lambda file: file.location.path)),
        only_inside_count,
        staying_count,
        tuple(finder.not_connected),
        tuple(finder.backups),
        root.is_backup,
    )


def refuse_what_cannot_be_looked_at(place: Location, root: Root) -> None:
    """Raise an error if the files of a folder aren't on a disk that is connected to this computer."""
    if root.is_imported:
        raise HashtrailError(f"{place.label} is only known from imported lists, so nobody knows whether these files still exist.")
    if root.is_remote:
        raise HashtrailError(f"{place.label} is on another machine. That is only possible for folders on disks of this computer.")
    if not is_connected(root):
        raise HashtrailError(f"{place.label} can't be looked at right now. Is its disk connected?")


def _shortest_path_first(file: Copy) -> tuple[int, str]:
    return len(file.location.path), file.location.path


def why_needed_there(place: Location) -> str:
    """Why a file is needed exactly where it is, also if there is a copy of it. "" if nothing speaks for that."""
    disk_path = place.disk_path
    folder = disk_path.parent.as_posix()
    if can_be_gone_tomorrow(folder):
        return "it is in a recycle bin, a snapshot or a cache"
    if is_in_time_machine(folder):
        return "it is in a backup of Time Machine"
    if is_link_to_document(place):
        return "it is only a link to a document that is online, and that would be gone, too"
    if any(name.startswith(".") for name in place.path.split("/")):
        return "it is hidden, so a program may need it there"
    if _USUAL_CLUTTER.matches_any_part(place.path):
        return "the system has made it by itself, e.g. as a thumbnail"
    *folders, _ = parts = disk_path.parts
    package = next((name for name in folders if PurePath(name).suffix.lower() in PACKAGES), None)
    if package is not None:
        return f"it is a part of {package}"
    if any(map(is_backup_folder_name, folders)):  # of another computer, or a former catalog: scans skip those of this one
        return "it belongs to a backup of a catalog of hashtrail"
    program_folder = next((name for name in folders if name in PROGRAM_FOLDERS), None)
    if program_folder is not None:
        return f"it is in a folder {program_folder}, which belongs to a program"

    def is_in(folder: Path) -> bool:  # like is_relative_to, but that takes much longer, and this is asked for very many folders
        return parts[: len(folder.parts)] == folder.parts

    if (is_in(USER_LIBRARY) and not any(map(is_in, CLOUD_FOLDERS))) or any(map(is_in, SYSTEM_FOLDERS)):
        return "it belongs to the system or to a program"
    return ""


@dataclass
class _Finder:
    """Knows the files with the same contents, and which of them can be relied on."""

    db: sqlite3.Connection
    root: Root
    folder: str
    keep: Sequence[tuple[Root, str]]
    not_connected: list[str] = field(default_factory=list)  # roots with copies that can't be looked at right now
    backups: list[str] = field(default_factory=list)  # roots with copies that don't count, because they are backups

    def __post_init__(self) -> None:
        self._disk, self._synced_folders = DiskCheck(self.db, checked_folder=None), SyncedFolders(self.db)
        self._roots = {root.id: root for root in list_roots(self.db)}
        self._connected = {root.id for root in self._roots.values() if is_connected(root)}
        self._lookalikes = set(find_lookalike_roots(self.db, self.root))
        self._unreadable_ids = unreadable_version_ids(self.db)
        self._looked_at: dict[int, tuple[str, os.stat_result | None]] = {}  # version id -> see `_look_at`; only of the files with the same content

    def count_files_to_clean(self) -> int:
        """All files that the user wants to clean up, also those without any copy."""
        counts = current_file_count_by_folder(self.db, self.root.id)
        cleaned_up = (self.root.id, self.folder)
        return sum(count for folder, count in counts.items() if self._innermost_folder_around(self.root.id, folder) == cleaned_up)

    def files_with_same_content(self, min_size: int) -> Iterator[list[Copy]]:
        """For every content in the folder that several files have: all of these files, wherever they are.

        Not for empty ones, and not if the size is unknown, as in imported lists.
        """
        rows = self.db.execute(
            f"""
            WITH content_in_folder AS (
                SELECT DISTINCT v.content_id
                FROM file_version AS v
                JOIN folder  AS f ON f.id = v.folder_id
                JOIN content AS c ON c.id = v.content_id
                WHERE f.root_id = :root_id AND {within_folder("f.path")} AND v.removed_in_scan_id IS NULL
                  AND c.size > 0 AND c.size >= :min_size
            )
            SELECT v.id, v.content_id, f.root_id, f.path AS folder, v.name, c.size, v.mtime_ns, v.inode, found.started_at AS found_at
            FROM content_in_folder
            JOIN file_version AS v     ON v.content_id = content_in_folder.content_id AND v.removed_in_scan_id IS NULL
            JOIN folder       AS f     ON f.id = v.folder_id
            JOIN content      AS c     ON c.id = v.content_id
            JOIN scan         AS found ON found.id = v.added_in_scan_id
            WHERE EXISTS (
                SELECT 1 FROM file_version AS other
                WHERE other.content_id = v.content_id AND other.id != v.id AND other.removed_in_scan_id IS NULL
            )
            ORDER BY v.content_id, v.id  -- so that the copy that was there first is preferred
            """,
            {"root_id": self.root.id, "folder": self.folder, "min_size": min_size},
        )
        for _, group in groupby(rows, key=lambda row: row["content_id"]):
            self._looked_at.clear()
            yield [self._file_from(row) for row in group]

    def _file_from(self, row: sqlite3.Row) -> Copy:
        root = self._roots[row["root_id"]]
        place = Location(root.name, root.path, join(row["folder"], row["name"]), only_in_manifest=row["mtime_ns"] is None)
        return Copy(row["id"], root, place, row["size"], row["mtime_ns"], row["inode"], row["found_at"])

    def is_to_clean(self, file: Copy) -> bool:
        """True if the file is in the folder that is cleaned up, and not in a folder to keep that lies in there."""
        return self._innermost_folder_around(file.root.id, file.location.path) == (self.root.id, self.folder)

    def may_stay(self, file: Copy) -> bool:
        """True if the file is where a copy has to be, so that the others can go."""
        around = self._innermost_folder_around(file.root.id, file.location.path)
        if around is None and not self.keep and file.root.is_backup and file.root.id != self.root.id:
            if file.root.name not in self.backups:
                self.backups.append(file.root.name)
            return False
        return around != (self.root.id, self.folder) and (around is not None or not self.keep)

    def _innermost_folder_around(self, root_id: int, path: str) -> tuple[int, str] | None:
        """Which of the folders that the user has named a file or folder is in, as (root id, path)."""
        named = [(self.root.id, self.folder), *((root.id, folder) for root, folder in self.keep)]
        around = [place for place in named if place[0] == root_id and is_within(path, place[1])]
        return max(around, key=lambda place: len(place[1]), default=None)

    def find_copy(self, file: Copy, others: Sequence[Copy]) -> tuple[Copy | None, str]:
        """One of `others` that can stay instead of the file. If there is none: None, and why."""
        why_not, details = self._look_at(file)
        if why_not:
            return None, why_not
        for other in others:
            problem, other_details = self._look_at(other)
            if problem:
                why_not = f"the copy {other.location.label} doesn't count: {problem}"
            elif other.root.name in self._lookalikes:
                why_not = f"{other.root.name} looks like the same folder, reached in another way"
            elif self._disk.could_be_one_file(file.location, details, other.location, other_details):
                why_not = f"it is the same file as {other.location.label}, not a copy"
            elif cloud := self._synced_folders.cloud_of_both(file.location, other.location):
                why_not = f"the copy {other.location.label} is in the same place of {cloud}, so it may be deleted there, too"
            else:
                return other, ""
        return None, why_not

    def problem_with(self, file: Copy) -> str:
        """Why nothing should be done with a file, or because of it. "" if all is well with it."""
        return self._look_at(file)[0]

    def _look_at(self, file: Copy) -> tuple[str, os.stat_result | None]:
        """The same, and what the disk says about the file, if it was asked. Each file is only looked at once: on a network disk, that takes a while."""
        if file.version_id not in self._looked_at:
            self._looked_at[file.version_id] = self._find_problem(file)
        return self._looked_at[file.version_id]

    def _find_problem(self, file: Copy) -> tuple[str, os.stat_result | None]:
        """See `_look_at`. The questions that need no disk come first."""
        if file.location.only_in_manifest:
            return "it is only listed in an imported manifest", None
        if file.root.id not in self._connected:
            if file.root.name not in self.not_connected:
                self.not_connected.append(file.root.name)
            return "it can't be looked at right now", None
        if file.version_id in self._unreadable_ids:
            return "the last scan could not read it", None
        if not fits_into_script(file.location.disk_path):
            return "there is a line break or the like in its name", None
        needed_there = why_needed_there(file.location)
        if needed_there:
            return needed_there, None
        problem, details = self._disk.look_at(file)
        if problem:
            problem = "it is only in the cloud" if problem == DiskCheck.ONLY_IN_CLOUD else "it is gone or has changed since the last scan"
        return problem, details

    def sort_out_copies_that_go(self, found: Sequence[SuperfluousFile]) -> tuple[list[SuperfluousFile], list[FileInfo]]:
        """Returns the files whose copy really stays, and the others, with the reason.

        If a folder was moved, a link is often left in its old place. So a copy can lie in the folder that is cleaned up, although it
        seems to be somewhere else, and be in the list itself.
        """
        going = {self._disk.without_links(file.file_on_disk) for file in found}
        goes_too = {file for file in found if self._disk.without_links(file.stays_on_disk) in going}
        reason = "the copy {} is in this folder itself, reached in another way"
        return (
            [file for file in found if file not in goes_too],
            [FileInfo(file.file, file.size, reason.format(file.stays.label)) for file in found if file in goes_too],
        )

    def superfluous(self, file: Copy, stays: Copy) -> SuperfluousFile:
        return SuperfluousFile(
            file.location, stays.location, file.size, self._disk.place_of(file.location), self._disk.place_of(stays.location)
        )
