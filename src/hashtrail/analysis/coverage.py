"""Can a folder be deleted without losing anything?

That is the case if every file in it also exists somewhere outside of it. People delete
folders because of this answer, so it is careful:

- Only files that a scan has seen on a disk count as copies. Imported manifests don't:
  they say what existed once. Neither do files that are probably the same file, reached in
  another way: those with the same inode number in another root, those in the same place on a
  share that is reached over SSH and as a network disk, and all files of a root that looks like
  the same folder (see catalog/lookalikes.py). They count if both files are seen on different
  disks right now (e.g. a cloned disk). All of them also count if the user asks for their root by
  name, because hashtrail can be wrong. But somebody who only wants to know whether the copies are in a
  certain root doesn't know that. So the answer is never good then, and says why.
- A copy that the last scan couldn't read is no copy, nor is one in a root whose folder was
  deleted or moved away, or one in a recycle bin, a snapshot or a cache. A copy in a backup of Time
  Machine isn't one either: when the file is gone from the Mac, it is gone there some day, too.
- Files without a known content are reported: those that couldn't be read, and those that
  scans skip because of patterns the user added for the root.
- If the folder can't be looked at right now, a scan of it must have got to its end once.
  Otherwise there may be files in it that nobody has seen.
- The disks are compared with the catalog right now, as far as they are connected to this
  computer: files in the folder that are new or changed since the last scan are reported,
  and a copy only counts if it is still there, with the same size, modification time and inode.
  It must not lie in the folder itself, reached in another way: when a folder is moved to
  another disk, a symbolic link is often left in its old place.
- A file in the same place of the same cloud on another computer may be deleted there as soon as it is deleted here
  (see synced_folders.py). If there is no other copy, the answer isn't good.
- Files that were touched after hashtrail has read them are read once more, in the folder and among the copies, because a few
  programs change a file and keep its date (see touched_files.py).
- One file that the catalog has under two names isn't its own copy. That happens if it was
  moved, and the scan that found its new name was stopped before it noted that the old one is gone.
"""

import json
import os
import shlex
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path

from hashtrail.analysis.asked_ahead import Question
from hashtrail.analysis.blind_spots import is_long_ago, skipped_patterns
from hashtrail.analysis.disk_check import Copy, DiskCheck, InodeCheck
from hashtrail.analysis.locations import FileInfo, Location
from hashtrail.analysis.outside import OutsideFolder
from hashtrail.analysis.synced_folders import SyncedFolders, is_link_to_document
from hashtrail.analysis.touched_files import CHANGED_WITH_OLD_DATE, TOO_BIG, TouchedFiles
from hashtrail.catalog.database import about_one_moment, catalog_file
from hashtrail.catalog.discards import discarded_hashes, list_discards
from hashtrail.catalog.files import CatalogFile, current_files_by_folder, current_files_in_folder, find_folder_id
from hashtrail.catalog.lookalikes import (
    MAX_TIME_DIFFERENCE_NS,
    find_lookalike_roots,
    find_possible_shares,
    is_same_place,
)
from hashtrail.catalog.roots import Root, is_connected, is_gone, list_roots, require_root
from hashtrail.catalog.scans import complete_scans, last_scan_of, unfinished_parts
from hashtrail.catalog.sql import named_list, within_folder
from hashtrail.catalog.unreadable import SAME_NAME_REASON, UnreadablePath, list_unreadable, unreadable_version_ids
from hashtrail.errors import HashtrailError
from hashtrail.mounted_disks import is_on_network_disk, is_on_system_disk
from hashtrail.paths import common_folder, is_within, join, location, split
from hashtrail.scan.compare import compare_folder
from hashtrail.scan.excludes import ExcludeRules, can_be_gone_tomorrow, is_in_time_machine, own_files
from hashtrail.scan.results import ScanCancelled
from hashtrail.scan.targets import path_as_on_disk
from hashtrail.scan.walker import walk_folders
from hashtrail.steps import StopCheck, tell
from hashtrail.timestamps import format_day, format_local
from hashtrail.units import format_size, plural


_TouchedFile = tuple[int, Path, CatalogFile, str]  # (its size, where it is on the disk, what the catalog knows, its path in the root)


@dataclass(frozen=True)
class CopyPlace:
    """A root that holds copies of the folder's files."""

    root_name: str
    file_count: int  # how many of the folder's files have their copy there
    checked_now: bool  # True: the copies were looked at just now; False: known from the last scan
    last_seen: str  # when scans have last seen the copies (if not all at once: the longest time ago)
    is_in_doubt: bool  # known from the last scan, but a later one didn't get to its end: they may be gone
    last_verified: str | None = None  # when all of the copies were last read again; None if some of them never were
    name_with_note: str = ""  # with what the user has written about the root, e.g. where its disk is
    is_imported: bool = False  # it only comes from imported lists, so there is no disk to look at
    folder: str = ""  # where in the root all of the copies are: the deepest folder that contains them ("": all over the root)
    not_read_since: str | None = None  # if some of them were never verified, and found a long time ago: when that was

    @property
    def label(self) -> str:
        return location(self.root_name, self.folder) if self.folder else self.root_name


@dataclass
class CoverageReport:
    """The answer to the question whether a folder can be deleted, and what it is based on."""

    folder: Location
    last_scan: str | None  # when a scan of the folder last got to its end; None if none ever did
    file_count: int = 0  # current files in the folder and its subfolders
    total_bytes: int = 0
    uncovered: list[FileInfo] = field(default_factory=list)  # files without a copy elsewhere
    copy_places: list[CopyPlace] = field(default_factory=list)  # where the copies are, most first
    # Of these, roots that can't be looked at right now, and hold the files in the same places.
    maybe_same_disk: list[str] = field(default_factory=list)
    # Files that may have another content now, although their date is the same, and that were too big to read them: a sentence for each root.
    maybe_changed: list[str] = field(default_factory=list)
    # Copies that a cloud may delete as soon as the user deletes this folder: a sentence for each root.
    maybe_synced: list[str] = field(default_factory=list)
    # Copies that are probably none, but count, because the user has named their root: how many, and why (one sentence for each reason).
    doubtful_count: int = 0
    only_because_named: list[str] = field(default_factory=list)

    # Files that exist nowhere else, but the user has said before that this content was discarded on purpose. The note says when.
    discarded: list[FileInfo] = field(default_factory=list)
    # Files that only have copies in other folders that could go as well, as the user has heard before: how many, and which folders (labels).
    either_or_count: int = 0
    either_or: list[str] = field(default_factory=list)

    # Files about which nothing can be said (paths relative to the root):
    unreadable: list[UnreadablePath] = field(default_factory=list)
    changed_since_scan: list[str] = field(default_factory=list)  # new or changed
    skipped: list[str] = field(default_factory=list)  # matching the root's own exclude patterns
    own_catalog: str = ""  # where the catalog is, if it lies in the folder itself: it would be deleted, too

    catalog_only: bool = False  # the user didn't want to look at the disks
    checked_now: bool = False  # whether the folder was compared with the disk just now
    # If not: patterns of names that scans of this root skip, so such files may exist unnoticed.
    skipped_patterns: tuple[str, ...] = ()

    @property
    def covered_count(self) -> int:
        return self.file_count - len(self.uncovered)

    @property
    def is_covered(self) -> bool:
        """True if the folder could be deleted without losing anything, as far as can be told."""
        return not (
            self.uncovered
            or self.unreadable
            or self.changed_since_scan
            or self.skipped
            or self.own_catalog
            or self.may_have_more_files
        )

    @property
    def may_have_more_files(self) -> bool:
        """True if there can be files in the folder that nobody has seen: no scan of it ever got to its end."""
        return not self.checked_now and self.last_scan is None

    @property
    def was_checked_completely(self) -> bool:
        """True if the folder and all copies were looked at just now, not only in the catalog, and are certainly copies."""
        was_seen = self.checked_now and all(place.checked_now for place in self.copy_places)
        return was_seen and not (self.only_because_named or self.maybe_changed or self.maybe_synced or self.either_or or self.discarded)

    @property
    def tone(self) -> str:
        """Good news, bad news, or "neutral": probably good, but not everything was looked at just now."""
        if not self.is_covered:
            return "bad"
        return "good" if self.was_checked_completely else "neutral"

    @property
    def verdict(self) -> str:
        """The answer in one sentence."""
        folder = f"{self.folder.label} ({plural(self.file_count, 'file')}, {format_size(self.total_bytes)})"
        if self.uncovered:
            return (
                f"Don't delete {self.folder.label}: {len(self.uncovered):,} of its "
                f"{plural(self.file_count, 'file')} can't be found anywhere else."
            )
        if self.may_have_more_files:
            return (
                f"Don't delete {self.folder.label} yet: no scan has ever seen all of it, so there may be more files "
                f"in it than the {self.file_count:,} in the catalog."
            )
        if self.own_catalog and not (self.unreadable or self.changed_since_scan or self.skipped):
            return f"Don't delete {self.folder.label}: the catalog of hashtrail is in it."
        if self.changed_since_scan or self.skipped:
            return f"Don't delete {self.folder.label} yet: some of its files aren't in the catalog."
        if self.unreadable:
            return f"Don't delete {self.folder.label} yet: some of its files can't be read."
        if self.discarded and not self.copy_places:
            amount = f"{plural(len(self.discarded), 'file')}, {format_size(self.total_bytes)}"
            answer = f"Nothing in {self.folder.label} exists anywhere else, but you have discarded all of it on purpose ({amount})."
            return with_source(answer, self.checked_now)
        if not self.copy_places:
            return with_source(f"There are only empty files in {folder}.", self.checked_now)
        if self.only_because_named:
            names = ", ".join(place.root_name for place in self.copy_places)
            is_one, are_all = self.doubtful_count == 1, self.doubtful_count == sum(place.file_count for place in self.copy_places)
            if are_all:
                which = "this is" if is_one else "these are"
            else:
                which = f"{self.doubtful_count:,} of these files {'is' if is_one else 'are'}"
            return f"Everything in {folder} is also in {names}, but {which} probably no real {'copy' if is_one else 'copies'}!"
        if self.either_or:
            return describe_either_or(self.folder.label, self.either_or, self.either_or_count)
        if self.maybe_synced:
            return f"Everything in {folder} also exists somewhere else, but maybe not for long!"
        if self.discarded:
            count = plural(len(self.discarded), "file")
            answer = f"Everything in {folder} also exists somewhere else, apart from {count} that you have discarded on purpose."
            return with_source(answer, self.checked_now and all(place.checked_now for place in self.copy_places))
        return with_source(f"Everything in {folder} also exists somewhere else.", self.was_checked_completely)

    @property
    def remarks(self) -> list[str]:
        """What the answer is based on, and what is still unknown: one sentence each."""
        remarks = [*self.only_because_named, *self.facts, *self.doubts]
        if self.is_covered and self.copy_places and not self.only_because_named and not self.maybe_synced:
            # Two folders with the same files are copies of each other, so the answer is the same for both.
            remarks.append("These copies have to stay. So delete only one folder, and check the next one after that.")
        return remarks

    @property
    def facts(self) -> list[str]:
        """Where the copies are."""
        facts = []
        for place in self.copy_places:
            seen = "seen on the disk just now" if place.checked_now else f"last seen {format_local(place.last_seen)}"
            seen += f", last verified {format_day(place.last_verified)}" if place.last_verified else ""
            seen += f", not read again since {format_day(place.not_read_since)}" if place.not_read_since else ""
            facts.append(f"{plural(place.file_count, 'file')} with a copy in {place.label} ({seen}).")
        return facts

    @property
    def doubts(self) -> list[str]:
        """What nobody can say, or only the user."""
        remarks = [*self.maybe_synced, *self.maybe_changed]
        if self.discarded:
            first, count = self.discarded[0], len(self.discarded)
            remarks.append(
                f"{plural(count, 'file')} ({format_size(sum(file.size or 0 for file in self.discarded))}) "
                f"{'exists' if count == 1 else 'exist'} nowhere else, but you have "
                f"discarded {'it' if count == 1 else 'them'} on purpose, e.g. {first.location.label} ({first.note})."
            )
        not_seen_now = [place.name_with_note or place.root_name for place in self.copy_places if not place.checked_now and not place.is_imported]
        if not_seen_now and not self.catalog_only:
            remarks.append(
                f"The copies in {', '.join(not_seen_now)} can't be looked at right now. To be sure that they still "
                "exist, connect the disk and check again, or scan it again if it is on another machine."
            )
        in_doubt = [place.root_name for place in self.copy_places if place.is_in_doubt]
        if in_doubt:
            remarks.append(
                f"The last scan of {', '.join(in_doubt)} isn't complete, so the copies there may be gone. "
                "Scan again, then check again."
            )
        if self.maybe_same_disk:
            remarks.append(
                f"The files are in the same places in {', '.join(self.maybe_same_disk)}. If that is the same disk or "
                "folder under another name, these are no copies!"
            )
        if self.changed_since_scan:
            remarks.append(
                f"{plural(len(self.changed_since_scan), 'file')} new or changed since the last scan"
                f"{_in_brackets(self.last_scan)}, e.g. {self.changed_since_scan[0]}. Scan again, then check again."
            )
        if self.unreadable:
            first = self.unreadable[0]
            remarks.append(
                f"{plural(len(self.unreadable), 'file or folder', 'files or folders')} can't be read, so what is in "
                f"there is unknown, e.g. {first.path} ({first.reason})."
            )
        if self.skipped:
            remarks.append(
                f"{plural(len(self.skipped), 'file')} skipped by scans of {self.folder.root_name} "
                f"({', '.join(self.skipped_patterns)}), e.g. {self.skipped[0]}. Look at them yourself."
            )
        if self.own_catalog:
            remarks.append(
                f"hashtrail's own files are in this folder, too: the catalog {self.own_catalog}, the log, and all backups that are "
                "next to them. If you delete it, the whole history is gone. Scans skip these files, so they aren't counted here."
            )
        if not self.checked_now:
            remarks.append(
                f"{self.folder.root_name} can't be looked at right now, so files that are new or changed since the "
                f"last scan{_in_brackets(self.last_scan)} would not be noticed."
            )
            if self.skipped_patterns:
                remarks.append(
                    f"Scans of {self.folder.root_name} skip {', '.join(self.skipped_patterns)}: look for such files yourself."
                )
        return remarks


def with_source(answer: str, checked_now: bool) -> str:
    """The same sentence. If the disks weren't looked at right now, it says that only the last scans know it."""
    return answer if checked_now else f"According to the last scans, {answer[0].lower()}{answer[1:]}"


def describe_either_or(folder: str, others: Sequence[str], count: int) -> str:
    """For the last two, see CoverageReport."""
    if len(others) == 1:
        return f"Either {folder} can go or {others[0]}, but not both: {plural(count, 'file')} would be gone!"
    return f"Delete only one of these: {folder}, {', '.join(others)}. Otherwise, {plural(count, 'file')} can be gone!"


def _in_brackets(moment: str | None) -> str:
    return f" ({format_local(moment)})" if moment else ""


@about_one_moment
def check_coverage(
    db: sqlite3.Connection,
    root: Root,
    folder: str,
    copy_roots: Sequence[str] = (),
    look_at_disks: bool = True,
    should_stop: StopCheck = lambda: False,
    without_roots: Collection[str] = (),
    could_go: Sequence[Location] = (),
) -> CoverageReport:
    """Does every file in `folder` (or below it) have a copy outside of the folder?

    copy_roots     only count copies in these roots; if empty, in all roots that can be
                   relied on (see the module description)
    look_at_disks  compare the catalog with the disks that are connected
    should_stop    asked regularly; if it returns True, ScanCancelled is raised
    without_roots  copies in these roots don't count, e.g. because they are on the same disk, which is about to go
    could_go       other folders for which the answer was good before. If the user deletes both, files can be gone that are in no third place
    """
    files_by_folder = current_files_by_folder(db, root.id, folder)
    last_scan = last_scan_of(folder, complete_scans(db, root.id))
    report = CoverageReport(
        Location(root.name, root.path, folder),
        last_scan=last_scan.started_at if last_scan else None,
        unreadable=list_unreadable(db, root.id, folder),
        skipped_patterns=skipped_patterns(db, root, folder),
        catalog_only=not look_at_disks,
        own_catalog=_catalog_in(db, root, folder, look_at_disks),
    )
    if not files_by_folder and _is_file(db, root, folder):
        raise HashtrailError(
            f"{report.folder.label} is a file, but this check is for folders.",
            f"To see where else its content is right now: hashtrail where {shlex.quote(report.folder.label)}",
        )
    if not files_by_folder and not report.unreadable:
        raise HashtrailError(
            f"The catalog has no files in {report.folder.label}. Is it spelled right, and was it scanned?"
        )
    if look_at_disks and is_gone(root):
        raise HashtrailError(f"{root.path} doesn't exist anymore. Scan {root.name} again to update the catalog.")
    touched = TouchedFiles(db, should_stop)
    if look_at_disks and is_connected(root):
        _compare_with_disk(db, root, folder, files_by_folder, report, touched, should_stop)

    copy_finder = _CopyFinder(
        db, root, folder, copy_roots, look_at_disks, touched, without_roots=without_roots, could_go=could_go, should_stop=should_stop
    )
    _find_copies(report, files_by_folder, lambda path: Location(root.name, root.path, path), copy_finder, should_stop)
    return report


@about_one_moment
def check_outside_folder(
    db: sqlite3.Connection,
    outside: OutsideFolder,
    copy_roots: Sequence[str] = (),
    should_stop: StopCheck = lambda: False,
    could_go: Sequence[Location] = (),
) -> CoverageReport:
    """The same for a folder that isn't in the catalog, and was read just now (see outside.py), e.g. a memory card."""
    report = CoverageReport(
        outside.place(),
        last_scan=None,
        unreadable=list(outside.unreadable),
        own_catalog=_catalog_in(db, outside.root, "", look_at_disks=True),
        checked_now=True,
    )
    files_by_folder = outside.files_with_contents(db)
    contents = {file.content_id for files in files_by_folder.values() for file in files.values()}
    touched = TouchedFiles(db, should_stop)
    copy_finder = _CopyFinder(
        db, outside.root, "", copy_roots, look_at_disks=True, touched=touched, contents=contents, could_go=could_go, should_stop=should_stop
    )
    _find_copies(report, files_by_folder, outside.place, copy_finder, should_stop)
    return report


def _find_copies(
    report: CoverageReport,
    files_by_folder: Mapping[str, Mapping[str, CatalogFile]],
    place_of: Callable[[str], Location],
    copy_finder: "_CopyFinder",
    should_stop: StopCheck,
) -> None:
    """Look for a copy of each file, and note in the report what was found."""
    copies_by_place: dict[str, list[Copy]] = defaultdict(list)
    discarded, marks = discarded_hashes(copy_finder.db), {mark.id: mark.label for mark in list_discards(copy_finder.db)}
    total = sum(map(len, files_by_folder.values()))
    everything = ((file, place_of(join(folder_path, file.name))) for folder_path, files in files_by_folder.items() for file in files.values())
    with closing(copy_finder.with_answers(everything)) as files_to_check:
        for file, where in files_to_check:
            if should_stop():
                raise ScanCancelled("The check was cancelled.")
            tell("Looking for copies", report.file_count, total)
            report.file_count += 1
            report.total_bytes += file.size or 0
            if is_link_to_document(where):
                report.unreadable.append(UnreadablePath(where.path, ONLY_A_LINK))
                continue
            if file.size == 0:  # it holds nothing that could be lost
                if copy_finder.is_not_really_empty(where):
                    report.unreadable.append(UnreadablePath(where.path, ONLY_RESOURCE_FORK))
                continue
            copy, why_not = copy_finder.find_copy(file, where)
            if copy is not None:
                copies_by_place[copy.root.name].append(copy)
            elif file.sha256 in discarded:
                report.discarded.append(FileInfo(where, file.size, marks[discarded[file.sha256]]))
            else:
                report.uncovered.append(FileInfo(where, file.size, why_not))

    report.copy_places = [copy_finder.describe_place(copies) for copies in copies_by_place.values()]
    report.copy_places.sort(key=lambda place: -place.file_count)
    report.maybe_same_disk = sorted(copy_finder.maybe_same_disk)
    report.maybe_changed, report.maybe_synced = copy_finder.touched.describe(), copy_finder.describe_synced_copies()
    report.either_or_count, report.either_or = copy_finder.either_or_count, sorted(copy_finder.either_or)
    report.doubtful_count, report.only_because_named = copy_finder.doubtful_count, copy_finder.describe_doubtful_copies()


def _catalog_in(db: sqlite3.Connection, root: Root, folder: str, look_at_disks: bool) -> str:
    """Where the catalog is, if it lies in this folder. "" if it is somewhere else."""
    if root.is_remote or root.is_imported:
        return ""
    catalog, top = path_as_on_disk(catalog_file(db)), Location(root.name, root.path, folder).disk_path
    if look_at_disks and is_connected(root):  # if its disk doesn't answer, looking there would never end
        top = path_as_on_disk(top)
    return str(catalog) if catalog.is_relative_to(top) else ""


def _is_file(db: sqlite3.Connection, root: Root, path: str) -> bool:
    folder, name = split(path)
    folder_id = find_folder_id(db, root.id, folder)
    return folder_id is not None and name in current_files_in_folder(db, folder_id)


def _read_touched_files(report: CoverageReport, touched: TouchedFiles, to_read: Sequence[_TouchedFile]) -> None:
    """Note in the report which of these files aren't what the catalog knows."""
    smallest_first = sorted(to_read, key=lambda file: file[0])  # so that few are left if there is too much to read
    for number, (size, place, known, path) in enumerate(smallest_first):
        tell("Reading files again that were touched since the last scan", number, len(to_read))
        problem = touched.problem_with(place, size, known.sha256, replace(report.folder, path=path))
        if problem == CHANGED_WITH_OLD_DATE:
            report.changed_since_scan.append(path)
        elif problem and problem != TOO_BIG:  # that is noted already
            report.unreadable.append(UnreadablePath(path, problem))


def _compare_with_disk(
    db: sqlite3.Connection,
    root: Root,
    folder: str,
    files_by_folder: dict[str, dict[str, CatalogFile]],
    report: CoverageReport,
    touched: TouchedFiles,
    should_stop: StopCheck,
) -> None:
    """Note in the report what is in the folder right now that the catalog doesn't know."""
    top = path_as_on_disk(report.folder.disk_path)
    if not os.path.isdir(top):
        raise HashtrailError(f"{top} doesn't exist anymore. Scan again to update the catalog.")
    problems_in_last_scan = {problem.path: problem for problem in report.unreadable}
    report.checked_now = True
    report.unreadable = []

    inodes = InodeCheck(db)
    to_read: list[_TouchedFile] = []
    rules = ExcludeRules.from_text(root.excludes)
    without_own_patterns = ExcludeRules(use_defaults=rules.use_defaults)
    seen, in_catalog = 0, sum(map(len, files_by_folder.values()))
    for listing in walk_folders(top, folder, without_own_patterns, skip_files=own_files(db), before_deleting=True):
        if should_stop():
            raise ScanCancelled("The check was cancelled.")
        seen += len(listing.files)
        tell(f"Looking what is in {report.folder.label} right now", seen, in_catalog)
        if listing.error is not None:
            report.unreadable.append(UnreadablePath(listing.path, listing.error))
            continue
        for name, reason in listing.unreadable.items():
            report.unreadable.append(UnreadablePath(join(listing.path, name), reason))
        known_files = files_by_folder.get(listing.path, {})
        comparison = compare_folder(listing, known_files)
        for name in comparison.name_clashes:
            report.unreadable.append(UnreadablePath(join(listing.path, name), SAME_NAME_REASON))
        replaced = [check for check in comparison.new_details if check.has_new_inode]
        if replaced and not inodes.keeps_numbers(root, listing.disk):
            replaced = []  # the new numbers say nothing
        for check in comparison.to_check + replaced:
            path = join(listing.path, check.observed.name)
            if path in problems_in_last_scan:
                report.unreadable.append(problems_in_last_scan[path])
            elif rules.matches_any_part(path):
                report.skipped.append(path)
            else:
                report.changed_since_scan.append(path)
        doubtful = {check.observed.name for check in comparison.to_check + replaced}
        for file in listing.files:
            known = known_files.get(file.name) if file.size and file.name not in doubtful else None
            if known is None:
                continue
            path = join(listing.path, file.name)
            version = known.version_id, known.added_in_scan_id
            if touched.is_touched(root.id, listing.path, *version, file.size, file.touched_ns, was_not_readable=path in problems_in_last_scan):
                to_read.append((file.size, Path(file.disk_path), known, path))
    _read_touched_files(report, touched, to_read)


ONLY_RESOURCE_FORK = "it seems to be empty, but its data is in the resource fork, as in old files of a Mac, and hashtrail doesn't read that"

ONLY_A_LINK = "it is only a link to a document that is online, and that is gone, too, if you delete the link"

# Why a copy is probably none.
_LOOKALIKE = "probably the same file, not a copy"  # because its root looks like the same folder
_ONLY_LISTED = "only listed in an imported manifest"
_TIME_MACHINE = "it is in a backup of Time Machine, which deletes the oldest ones by itself"
_SAME_FILE = "probably the same file, reached in another way, not a copy"


class _CopyFinder:
    """Finds copies outside of the folder that can be relied on."""

    def __init__(
        self,
        db: sqlite3.Connection,
        root: Root,
        folder: str,
        copy_roots: Sequence[str],
        look_at_disks: bool,
        touched: TouchedFiles,
        contents: Collection[int] | None = None,
        without_roots: Collection[str] = (),
        could_go: Sequence[Location] = (),
        should_stop: StopCheck = lambda: False,
    ):
        """`contents`: what is in the folder, if it isn't in the catalog."""
        self._synced_folders = SyncedFolders(db)
        self._synced: Counter[tuple[str, str]] = Counter()  # (root, cloud): files that only have a copy in the same place of that cloud
        self._could_go = could_go
        self.either_or_count, self.either_or = 0, set[str]()  # see CoverageReport
        self.db, self.touched = db, touched
        self._root = root
        self._only_named_roots = bool(copy_roots)
        roots = [other for other in [require_root(db, name) for name in copy_roots] or list_roots(db) if other.name not in without_roots]
        self._roots = {other.name: other for other in roots}
        self._lookalikes = set(find_lookalike_roots(db, root))
        self._possible_shares = {other.name for other in find_possible_shares(db, root)}
        self.maybe_same_disk: set[str] = set()  # see CoverageReport
        self._doubtful: Counter[tuple[str, str]] = Counter()  # (root, why its copies are probably none): of how many files
        self._connected = {other.name for other in roots if look_at_disks and is_connected(other)}
        self._gone = {other.name for other in roots if look_at_disks and is_gone(other)}
        self._unreadable_ids = unreadable_version_ids(db)
        self._looks_at_disks = look_at_disks
        self._can_see_folder = look_at_disks and is_connected(root)
        self._disk = DiskCheck(
            db, path_as_on_disk(Location(root.name, root.path, folder).disk_path) if self._can_see_folder else None, should_stop
        )
        # Only there, it is worth it: a disk in the computer answers faster than another thread can be told to ask.
        self._on_network = {other.name for other in roots if other.name in self._connected and is_on_network_disk(other.path)}
        self._folder_is_on_network = self._can_see_folder and is_on_network_disk(root.path)
        self._copies = self._copies_outside(folder, contents)
        # Some contents exist ten thousand times, in the folder and outside of it. To look at each copy for each file would take hours then. So
        # copies that don't count for one file, and won't for any other, are left out after that. By content: the copies that are left, and why
        # the others don't count (the last reason that was found).
        self._left: dict[int, list[Copy]] = {}
        self._why_not_others: dict[int, str] = {}
        self._never_count: set[int] = set()  # found just now (ids of versions)

    def find_copy(self, file: CatalogFile, where: Location) -> tuple[Copy | None, str]:
        """A copy of the file (which is at `where`) that can be relied on. If there is none: None, and why (if known)."""
        found = self._look_for_copy(file, where)
        if self._never_count:
            self._left[file.content_id] = [copy for copy in self._best_first(file.content_id) if copy.version_id not in self._never_count]
            self._never_count.clear()
        return found

    def _look_for_copy(self, file: CatalogFile, where: Location) -> tuple[Copy | None, str]:
        """See `find_copy`. A copy without any doubt is the best answer.

        Then one in the same place of the same cloud, then one that is probably none.
        """
        why_not, doubtful, synced = self._why_not_others.get(file.content_id, ""), None, None
        copies = self._copies.get(file.content_id, [])
        for copy in self._best_first(file.content_id):
            why_not, doubt = self._why_not_counted(file, where, copy)
            if why_not:
                continue
            if doubt:
                doubtful = doubtful or (copy, doubt)
                continue
            if cloud := self._synced_folders.cloud_of_both(where, copy.location):
                synced = synced or (copy, cloud)
                continue
            if self._could_be_the_same_disk(file, where, copy):
                self.maybe_same_disk.add(copy.root.name)
            if self._folder_that_could_go(copy):  # so there is none in another place
                self.either_or_count += 1
                self.either_or.update(filter(None, map(self._folder_that_could_go, copies)))
            return copy, ""
        if synced is not None:
            copy, cloud = synced
            self._synced[copy.root.name, cloud] += 1
            return copy, ""
        if doubtful is None:
            return None, why_not
        copy, doubt = doubtful
        self._doubtful[copy.root.name, doubt] += 1
        return copy, ""

    def _best_first(self, content_id: int) -> list[Copy]:
        """The copies of a content that may count. Prefer those that stay, and those that can be looked at right now."""
        if content_id not in self._left:
            copies = self._copies.get(content_id, [])
            self._left[content_id] = sorted(copies, key=lambda copy: (self._folder_that_could_go(copy) != "", copy.root.name not in self._connected))
        return self._left[content_id]

    def with_answers(self, files: Iterable[tuple[CatalogFile, Location]]) -> Iterator[tuple[CatalogFile, Location]]:
        """The same files. On a network disk, what `find_copy` will ask about the next ones is asked ahead, several questions at the same time."""
        if not self._on_network and not self._folder_is_on_network:
            yield from files
            return
        try:
            yield from self._disk.ahead.one_by_one(files, self._ask_about)
        finally:
            self._disk.ahead.close()

    def _ask_about(self, file_and_place: tuple[CatalogFile, Location]) -> list[Question]:
        """Only about the copy that is looked at first: mostly, it is good. If not, `find_copy` asks about the next one itself."""
        file, where = file_and_place
        if file.size == 0:
            return self._disk.ask_whether_empty(where) if self._can_see_folder else []
        copy = next(iter(self._best_first(file.content_id)), None)
        if copy is None or copy.root.name not in self._connected:
            return []
        return self._disk.ask_about(where, copy)

    def _folder_that_could_go(self, copy: Copy) -> str:
        """If the copy is in a folder that could be deleted as well: which one."""
        there = (place.label for place in self._could_go if place.root_name == copy.root.name and is_within(copy.location.path, place.path))
        return next(there, "")

    @property
    def doubtful_count(self) -> int:
        return self._doubtful.total()

    def describe_doubtful_copies(self) -> list[str]:
        """What to say about copies that only count because the user has named their root."""
        sentences = []
        for (name, doubt), count in self._doubtful.items():
            one = count == 1
            if doubt == _LOOKALIKE:
                what = (
                    f"{name} looks like the same folder as {self._root.name}, reached in another way. Then these are no copies: if you "
                    "delete one, both are gone!"
                )
            elif doubt == _ONLY_LISTED:
                what = (
                    f"{plural(count, 'file')} in {name} {'is' if one else 'are'} only known from an imported list. Nobody knows whether "
                    "that is still true."
                )
            elif doubt == _TIME_MACHINE:
                what = (
                    f"The copies in {name} are in a backup of Time Machine. It deletes the oldest ones by itself, so what you delete is "
                    "gone there some day, too."
                )
            else:
                what = (
                    f"{plural(count, 'file')} in {name} {'is probably the same one' if one else 'are probably the same ones'}, reached in "
                    f"another way, and no {'copy' if one else 'copies'}."
                )
            sentences.append(f"{what} That only counts because you have named {name}.")
        return sentences

    def describe_synced_copies(self) -> list[str]:
        """What to say about copies that a cloud may delete together with the files."""
        return [
            f"{plural(count, 'file')} in {name} {'is' if count == 1 else 'are'} in the same place of {cloud}. If it keeps both folders the "
            "same, it deletes there what you "
            f"delete here. Then {'this is no copy' if count == 1 else 'these are no copies'}: first make a real one, outside of {cloud}."
            for (name, cloud), count in self._synced.items()
        ]

    def is_not_really_empty(self, where: Location) -> bool:
        """True if a file of the folder seems to be empty, but isn't. That can only be seen on the disk."""
        return self._can_see_folder and self._disk.is_not_really_empty(where)

    def describe_place(self, copies: Sequence[Copy]) -> CopyPlace:
        """The root that holds these copies."""
        root = copies[0].root
        scans = complete_scans(self.db, root.id)
        verifies = [scan for scan in scans if scan.is_verify]
        parts_in_doubt = unfinished_parts(self.db, root.id)
        is_connected_now = root.name in self._connected

        def last_seen(copy: Copy) -> str:
            last_scan = last_scan_of(copy.location.path, scans)
            return max(copy.found_at, last_scan.started_at) if last_scan else copy.found_at

        def last_verified(copy: Copy) -> str:
            last_verify = last_scan_of(copy.location.path, verifies)
            return last_verify.started_at if last_verify else ""

        def is_in_doubt(copy: Copy) -> bool:
            return any(is_within(copy.location.path, part) for part in parts_in_doubt)

        verified = list(map(last_verified, copies))
        not_read_since = min((copy.found_at for copy, moment in zip(copies, verified, strict=True) if not moment), default=None)
        return CopyPlace(
            root.name,
            len(copies),
            checked_now=is_connected_now,
            last_seen=min(map(last_seen, copies)),
            is_in_doubt=not is_connected_now and any(map(is_in_doubt, copies)),
            last_verified=min(verified) or None,
            name_with_note=root.name_with_note,
            is_imported=root.is_imported,
            folder=common_folder(split(copy.location.path)[0] for copy in copies),
            not_read_since=not_read_since if not_read_since and is_long_ago(not_read_since) and not root.is_imported else None,
        )

    def _why_not_counted(self, file: CatalogFile, where: Location, copy: Copy) -> tuple[str, str]:
        """Why the copy can't be relied on. Empty if it can.

        Or why it probably can't: that is the second text, but only if the user has named its root. Then hashtrail may be wrong.
        """
        label, is_named = copy.location.label, self._only_named_roots
        doubt = _LOOKALIKE if copy.root.name in self._lookalikes else ""
        if doubt and not is_named:  # nobody has to look at the disk
            return self._never(file, copy, f"{doubt} ({copy.root.name} looks like the same folder): {label}"), ""
        if problem := self._problem_in_catalog(copy):
            return self._never(file, copy, f"{problem}: {label}"), ""
        # Hard links have more than one link.
        if copy.root.id == self._root.id and copy.inode is not None and copy.inode == file.inode and file.links == 1:
            return f"the same file under another name, not a copy: {label}", ""
        doubt = doubt or self._doubt_in_catalog(file, where, copy)
        if doubt in (_ONLY_LISTED, _TIME_MACHINE) and not is_named:
            return self._never(file, copy, f"{doubt}: {label}"), ""
        if (is_named or not doubt) and copy.root.name in self._connected:
            problem, details = self._look_at_copy(file, copy)
            if problem:
                return self._never(file, copy, f"{problem}: {label}"), ""
            if not doubt and self._disk.is_same_file_elsewhere(where, copy.location, details):
                doubt = _SAME_FILE
        return ("", doubt) if is_named or not doubt else (f"{doubt}: {label}", "")

    def _never(self, file: CatalogFile, copy: Copy, why_not: str) -> str:
        """This copy doesn't count for any other file with this content either: see `find_copy`."""
        self._never_count.add(copy.version_id)
        self._why_not_others[file.content_id] = why_not
        return why_not

    def _look_at_copy(self, file: CatalogFile, copy: Copy) -> tuple[str, os.stat_result | None]:
        """What is wrong with a copy on the disk right now, and what the disk says about it."""
        problem, details = self._disk.look_at(copy)
        if problem or details is None or copy.mtime_ns is None:
            return problem, details
        folder, _ = split(copy.location.path)
        if not self.touched.is_touched(copy.root.id, folder, copy.version_id, copy.scan_id, details.st_size, details.st_ctime_ns):
            return "", details
        problem = self.touched.problem_with(self._disk.place_of(copy.location), details.st_size, file.sha256, copy.location)
        if problem in ("", TOO_BIG):  # the second one is noted already
            return "", details
        return DiskCheck.GONE_OR_CHANGED if problem == CHANGED_WITH_OLD_DATE else f"the copy can't be read ({problem})", details

    def _problem_in_catalog(self, copy: Copy) -> str:
        if copy.root.name in self._gone:
            return f"the folder of {copy.root.name} doesn't exist anymore"
        if copy.version_id in self._unreadable_ids:
            return "the last scan could not read the copy"
        if can_be_gone_tomorrow(copy.location.disk_path.parent.as_posix()):
            return "it is in a recycle bin, a snapshot or a cache, so it can be gone tomorrow"
        return ""

    def _doubt_in_catalog(self, file: CatalogFile, where: Location, copy: Copy) -> str:
        if copy.mtime_ns is None:
            return _ONLY_LISTED
        if is_in_time_machine(copy.location.disk_path.parent.as_posix()):
            return _TIME_MACHINE
        if copy.root.id != self._root.id and copy.inode is not None and copy.inode == file.inode and not self._is_certainly_another_name(where, copy):
            return _SAME_FILE
        if copy.root.name in self._possible_shares and _is_in_same_place(file, where, copy):
            return _SAME_FILE
        return ""

    def _could_be_the_same_disk(self, file: CatalogFile, where: Location, copy: Copy) -> bool:
        """True if the copy can't be looked at, and may be the same file: a disk can get another name."""
        if not self._looks_at_disks or self._only_named_roots:
            return False  # the user knows better, or doesn't want to know
        if copy.root.name in self._connected or copy.root.id == self._root.id:
            return False
        if copy.root.is_remote and (self._root.is_remote or self._can_see_folder):
            # Both on other machines: then the inode numbers would tell. Or one there, and the other on a disk
            # of this computer (network disks were ruled out before): then they can't be the same.
            return False
        return _is_in_same_place(file, where, copy) and self._folder_can_have_another_name

    @cached_property
    def _folder_can_have_another_name(self) -> bool:
        """False if the checked folder is on the disk that this computer starts from."""
        return not (self._can_see_folder and is_on_system_disk(self._root.path))

    def _is_certainly_another_name(self, where: Location, copy: Copy) -> bool:
        """True if a copy in another root is certainly not the same file under the same name, reached in another way.

        Although it has the same inode number, it can be a hard link: then the content stays if one of
        the names is deleted. Or it is on another disk, e.g. on a clone.
        """
        if copy.root.name not in self._connected or not self._can_see_folder:
            return False
        return self._disk.are_hard_links(where, copy.location) or self._disk.are_on_different_disks(where, copy.location)

    def _copies_outside(self, folder: str, contents: Collection[int] | None) -> dict[int, list[Copy]]:
        """For each content in the folder: the files outside of the folder that have it too."""
        content_in_folder = f"""
            SELECT DISTINCT v.content_id
            FROM file_version AS v
            JOIN folder AS f ON f.id = v.folder_id
            WHERE f.root_id = :root_id AND {within_folder("f.path")} AND v.removed_in_scan_id IS NULL
        """
        if contents is not None:
            content_in_folder = "SELECT value AS content_id FROM json_each(:contents)"
        roots_by_id = {other.id: other for other in self._roots.values()}
        root_filter, root_params = named_list("copy_root", list(roots_by_id))
        rows = self.db.execute(
            f"""
            WITH content_in_folder AS ({content_in_folder})
            SELECT copy.id, copy.content_id, f.root_id, f.path AS folder, copy.name, c.size, copy.mtime_ns, copy.inode,
                   found.id AS scan_id, found.started_at AS found_at
            FROM content_in_folder
            JOIN file_version AS copy  ON copy.content_id = content_in_folder.content_id
            JOIN folder       AS f     ON f.id = copy.folder_id
            JOIN content      AS c     ON c.id = copy.content_id
            JOIN scan         AS found ON found.id = copy.added_in_scan_id
            WHERE copy.removed_in_scan_id IS NULL
              AND NOT (f.root_id = :root_id AND {within_folder("f.path")})
              AND f.root_id IN ({root_filter})
            ORDER BY copy.id
            """,
            {"root_id": self._root.id, "folder": folder, "contents": json.dumps(sorted(contents or ())), **root_params},
        )
        copies: dict[int, list[Copy]] = defaultdict(list)
        for row in rows:
            copy_root = roots_by_id[row["root_id"]]
            where = Location(copy_root.name, copy_root.path, join(row["folder"], row["name"]))
            copy = Copy(row["id"], copy_root, where, row["size"], row["mtime_ns"], row["inode"], row["found_at"], row["scan_id"])
            copies[row["content_id"]].append(copy)
        return copies


def _is_in_same_place(file: CatalogFile, where: Location, copy: Copy) -> bool:
    if file.mtime_ns is None or copy.mtime_ns is None:
        return False
    is_same_time = abs(file.mtime_ns - copy.mtime_ns) <= MAX_TIME_DIFFERENCE_NS
    return is_same_time and is_same_place(where.path, copy.location.path)
