"""What has to be copied first, so that a whole folder can go.

Often, coverage.py says that a folder has to stay because of a few files that exist nowhere else. This makes a list of
them, and says where in another folder they could go. hashtrail doesn't copy them: it writes a script (see copy_script.py).

- Of several files with the same content, one is copied: that is enough so that nothing gets lost.
- They keep their places: "old/Letters/a.pdf" becomes "Letters/a.pdf" in the other folder. If there is another file with
  this name, the copy gets a name of its own. So does its folder, if there is a file or a link with the name of the folder.
- After that, the copies only count when a scan has seen them. So before the folder is deleted, it has to be checked once
  more, and nothing relies on the script.
"""

import os
import sqlite3
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from hashtrail.analysis.cleanup import refuse_what_cannot_be_looked_at
from hashtrail.analysis.coverage import CoverageReport, check_coverage, check_outside_folder
from hashtrail.analysis.disk_check import DiskCheck, identity_of
from hashtrail.analysis.locations import Location
from hashtrail.analysis.outside import OutsideFolder
from hashtrail.catalog.database import about_one_moment
from hashtrail.catalog.files import current_files_by_folder
from hashtrail.catalog.roots import Root, list_roots
from hashtrail.catalog.unreadable import list_unreadable
from hashtrail.errors import HashtrailError
from hashtrail.mounted_disks import are_different_disks, disk_behind
from hashtrail.paths import comparable, join
from hashtrail.scan.excludes import ExcludeRules
from hashtrail.scan.results import ScanCancelled
from hashtrail.scan.targets import local_path, path_as_on_disk, path_in_root, resolve_location, root_containing
from hashtrail.shell_scripts import fits_into_script, for_comment, refuse_if_too_full, refuse_unusable_target
from hashtrail.steps import StopCheck
from hashtrail.units import format_size, plural

BLOCK_SIZE = 1024 * 1024
LONGEST_NAME = 255  # bytes, on most disks
LONGEST_ORIGIN = 40  # characters of the root's name that get into the name of a copy


@dataclass(frozen=True)
class FileToCopy:
    """A file that exists nowhere else, and where a copy of it could go."""

    file: Location
    size: int | None
    file_on_disk: Path
    copy_on_disk: Path


@dataclass(frozen=True)
class CopyPlan:
    """What to copy where."""

    folder: Location
    target: Path  # the folder that gets the copies
    target_root: str  # the root that it is in; "" if it isn't in the catalog
    files: tuple[FileToCopy, ...]  # sorted by their places
    remarks: tuple[str, ...]  # what else the user should know, in a sentence or two each
    # What the script can't do, or what isn't certain. Without that, the folder could go when the script was run.
    unknown_count: int = 0  # files about which nothing can be said: new, changed, not readable, or skipped by scans
    by_hand_count: int = 0  # files whose names don't fit into a script
    there_count: int = 0  # files that are in the target already, but no scan has seen that yet
    has_catalog: bool = False  # the catalog of hashtrail is in the folder
    is_certain: bool = True  # False: some copies can't be looked at right now, or are probably none
    discarded_count: int = 0  # files that aren't copied, because the user has discarded them on purpose

    @property
    def total_bytes(self) -> int:
        return sum(file.size or 0 for file in self.files)

    @property
    def tone(self) -> str:
        """As in CoverageReport. Only "good" if the folder can go as it is."""
        if self.unknown_count or self.by_hand_count or self.has_catalog:
            return "bad"
        return "neutral" if self.files or self.there_count or not self.is_certain else "good"

    @property
    def verdict(self) -> str:
        """The answer in one sentence."""
        folder = self.folder.label
        if self.files:
            what = f"{plural(len(self.files), 'file')} ({format_size(self.total_bytes)}) of {folder}"
            if self.tone == "bad":
                return f"At least {what} {'has' if len(self.files) == 1 else 'have'} to be copied before you can delete it, but that isn't all."
            return f"{what} {'has' if len(self.files) == 1 else 'have'} to be copied, so that nothing gets lost if you delete it."
        if self.unknown_count:
            one = self.unknown_count == 1
            return (
                f"Don't delete {folder} yet: {plural(self.unknown_count, 'file or folder', 'files or folders')} in it "
                f"{'is' if one else 'are'} unknown, so nobody can say whether {'it has' if one else 'they have'} to be copied."
            )
        if self.by_hand_count:
            return f"Don't delete {folder} yet: {plural(self.by_hand_count, 'file has', 'files have')} to be copied, but a script can't do that."
        if self.has_catalog:
            return f"Don't delete {folder}: the catalog of hashtrail is in it."
        if self.there_count:
            return f"Nothing more has to be copied from {folder}. But the copies only count when {self.target_root or self.target} was scanned."
        if self.discarded_count:
            return (
                f"Nothing has to be copied from {folder}: what exists nowhere else, you have discarded on purpose "
                f"({plural(self.discarded_count, 'file')})."
            )
        return f"Nothing has to be copied from {folder}{'' if self.is_certain else ', if the copies are still there'}."


@about_one_moment
def plan_copying(
    db: sqlite3.Connection,
    root: Root,
    folder: str,
    target: Path,
    copy_roots: Sequence[str] = (),
    should_stop: StopCheck = lambda: False,
    outside: OutsideFolder | None = None,
    without_roots: Collection[str] = (),
) -> CopyPlan:
    """Find the files in `folder` (or below it) that exist nowhere else, and a place for each of them in `target`.

    `copy_roots` are the only roots whose copies count, as for `check_coverage`. If `should_stop` returns True,
    ScanCancelled is raised. Copies in `without_roots` don't count. `outside`: the folder isn't in the catalog, and this is
    what is in it. Then `root` is `outside.root`.
    """
    place = outside.place() if outside else Location(root.name, root.path, folder)
    refuse_what_cannot_be_looked_at(place, root)
    target = path_as_on_disk(target)
    _refuse_target(target, place)
    if outside:
        report = check_outside_folder(db, outside, copy_roots, should_stop)
    else:
        report = check_coverage(db, root, folder, copy_roots, should_stop=should_stop, without_roots=without_roots)

    disk = DiskCheck(db, checked_folder=None)
    top = disk.place_of(place)
    chosen = _choose_files(db, root, folder, report, outside, disk, FreeNames(target, root.name, top, should_stop))
    target_root = root_containing(list_roots(db), target, host=None)
    if target_root is not None and target_root.name in without_roots:
        raise HashtrailError(f"{target} is in {target_root.name}, and copies there don't count now. Please choose a folder on another disk.")
    unknown = len(report.changed_since_scan) + len(report.unreadable) + len(report.skipped)

    remarks = list(report.only_because_named)
    if report.own_catalog:
        remarks.append(f"The catalog of hashtrail, its log and its backups are in {place.label}, too. They aren't in this list.")
    remarks += chosen.remarks(target)
    if unknown and outside:
        remarks.append(f"{plural(unknown, 'more file or folder', 'more files or folders')} can't be read, and can't be in this list.")
    elif unknown:
        remarks.append(
            f"{plural(unknown, 'more file isn’t', 'more files aren’t')} in the catalog as {'it is' if unknown == 1 else 'they are'} now (new, "
            f"changed, not readable or skipped by scans), and can't be in this list. Scan {root.name} again, then make a new one."
        )
    remarks += _doubts_about_target(target, target_root, top, chosen.files)
    if report.discarded and chosen.files:
        count = len(report.discarded)
        remarks.append(
            f"{plural(count, 'file')} that you have discarded on purpose {'isn’t' if count == 1 else 'aren’t'} in the list, e.g. "
            f"{report.discarded[0].location.label}."
        )
    plan = CopyPlan(
        place,
        target,
        target_root.name if target_root else "",
        tuple(sorted(chosen.files, key=lambda file: file.file.path)),
        tuple(remarks),
        unknown,
        len(chosen.odd_names),
        chosen.there_count,
        bool(report.own_catalog),
        report.was_checked_completely,
        len(report.discarded),
    )
    refuse_if_too_full(target, plan.total_bytes)
    return plan


@dataclass
class _ChosenFiles:
    """Which files have to be copied, and how many others don't have to be, or can't be."""

    files: list[FileToCopy] = field(default_factory=list)
    same_count: int = 0  # more files with the same content as one of these
    there_count: int = 0  # files that are in the target folder already
    odd_names: list[str] = field(default_factory=list)  # of files that can't be named in a script

    def remarks(self, target: Path) -> list[str]:
        """What the user has to know about the files that aren't in the list."""
        remarks = []
        if self.same_count:
            remarks.append(f"{plural(self.same_count, 'more file has', 'more files have')} the same content as one of these: one copy is enough.")
        if self.odd_names:
            count = plural(len(self.odd_names), "file")
            remarks.append(f"Copy {count} yourself, because of a line break or the like in the name, e.g. {self.odd_names[0]!r}.")
        if self.there_count:
            remarks.append(f"{plural(self.there_count, 'file is', 'files are')} in {target} already, but no scan has seen that yet.")
        return remarks


def _choose_files(
    db: sqlite3.Connection,
    root: Root,
    folder: str,
    report: CoverageReport,
    outside: OutsideFolder | None,
    disk: DiskCheck,
    names: "FreeNames",
) -> _ChosenFiles:
    """One file for each content that exists nowhere else according to the report, and a place for its copy."""
    # Without a hash, it wasn't read, because the catalog has nothing of its size. Then nobody knows whether two of them are the same.
    content_of = {
        join(folder_path, name): file.sha256 or join(folder_path, name)
        for folder_path, files in (outside.files if outside else current_files_by_folder(db, root.id, folder)).items()
        for name, file in files.items()
    }
    top = disk.place_of(report.folder)
    # What the catalog says about these isn't true anymore. If one of them stood for a content, another file that still has it
    # would be left out, and that one could be the last.
    changed = set(report.changed_since_scan)
    not_readable = {problem.path for problem in list_unreadable(db, root.id, folder)}
    chosen, seen_contents = _ChosenFiles(), set()
    for missing in sorted(report.uncovered, key=lambda file: (file.location.path in not_readable, file.location.path)):
        content, source = content_of[missing.location.path], disk.place_of(missing.location)
        if missing.location.path in changed or not source.is_file():
            continue  # the remarks say so
        if content in seen_contents:
            chosen.same_count += 1
            continue
        if not fits_into_script(source):
            chosen.odd_names.append(missing.location.label)
            continue
        seen_contents.add(content)
        copy = names.find_free_one(source, source.relative_to(top))
        if copy is None:
            chosen.there_count += 1
        else:
            chosen.files.append(FileToCopy(missing.location, missing.size, source, copy))
    return chosen


def _doubts_about_target(target: Path, target_root: Root | None, original: Path, files: Sequence[FileToCopy]) -> list[str]:
    """Why these copies may not count, or not help. `original` is the folder that they are made of."""
    doubts = []
    if target_root is None:
        doubts.append(f"{target} isn't in the catalog yet. Add it after that: copies only count when a scan has seen them.")
        name, top_of_target, rules = target, target, ExcludeRules()
    else:
        name, top_of_target, rules = target_root.name, target_root.path, ExcludeRules.from_text(target_root.excludes)
    skipped = [path for file in files if rules.matches_any_part(path := path_in_root(file.copy_on_disk, top_of_target))]
    if skipped:
        doubts.append(
            f"{len(skipped):,} of these copies will never count, because scans of {name} skip their "
            f"names, e.g. {skipped[0]}. Change which names it skips before."
        )
    disk = disk_behind(target, is_there=True)
    if disk.key == disk_behind(original, is_there=True).key:
        doubts.append(f"Both folders are on {disk.name if disk.is_machine else 'the same disk'}. If it breaks, both are gone.")
    return doubts


def folder_for_copies(db: sqlite3.Connection, text: str) -> Path:
    """The folder on this computer that is meant by `text`: a path, or a place in the catalog (ROOT:PATH).

    A root on another machine has a path, too, but on that machine. Here, it can be another folder, or none.
    """
    folder = local_path(text)
    if folder.is_dir():
        return folder
    try:
        root, path = resolve_location(db, text)
    except HashtrailError:
        return folder  # the plan explains what is wrong with it
    place = Location(root.name, root.path, path)
    refuse_what_cannot_be_looked_at(place, root)
    return place.disk_path


def _refuse_target(target: Path, folder: Location) -> None:
    refuse_unusable_target(target)
    top = path_as_on_disk(folder.disk_path)
    if any(_is_the_folder(parent, top) for parent in (target, *target.parents)):
        raise HashtrailError(f"{target} is in {folder.label} itself. The copies would be deleted together with it.")


def _is_the_folder(place: Path, folder: Path) -> bool:
    """True if a place is this folder, however it is reached."""
    return identity_of(place) == identity_of(folder) or _are_probably_one_folder(place, folder)


def _are_probably_one_folder(one: Path, other: Path) -> bool:
    """True if a share seems to be mounted in two places. Then the system gives them different numbers, but a folder has the same.

    That alone says nothing: the top folders of most shares have the same one.
    """
    try:
        details, other_details = os.stat(one), os.stat(other)
        if (details.st_ino, details.st_mtime_ns) != (other_details.st_ino, other_details.st_mtime_ns) or are_different_disks(one, other):
            return False
        return sorted(os.listdir(one)) == sorted(os.listdir(other))
    except OSError:  # one of them isn't there, or can't be read
        return False


def name_with(addition: str, name: str) -> str:
    """The name of a file with something added before its ending. If that is too long for a disk, the name is shortened."""
    stem, ending = os.path.splitext(name)
    while len(stem) > 1 and len(os.fsencode(f"{stem}{addition}{ending}")) > LONGEST_NAME:
        stem = stem[:-1]
    return f"{stem}{addition}{ending}"


class FreeNames:
    """Finds places for copies, so that nothing else is in the way, and no two copies get the same name."""

    def __init__(self, target: Path, root_name: str, original: Path, should_stop: StopCheck):
        """`original` is the folder that the copies are made of."""
        self._original, self._should_stop = original, should_stop
        self._origin = for_comment(root_name).replace("/", "-")[:LONGEST_ORIGIN]  # a root can be called "old/usb", but no file
        self._taken: set[str] = set()  # places of copies and of new folders
        self._folders: dict[Path, Path] = {Path(): target}  # folder in the original, relative to it: where its copies go

    def find_free_one(self, source: Path, wanted: Path) -> Path | None:
        """The wanted place in the target folder, or a similar one. None if the file is there already."""
        for place in self._similar_places(wanted):
            if os.path.lexists(place):
                if place.is_file() and not place.is_symlink() and self._is_same(source, place):
                    return None
            elif self._take(place):
                return place
        raise HashtrailError(f"There is no free name for {wanted} in {self._folders[Path()]}.")

    def _folder_for(self, wanted: Path) -> Path:
        """The folder with this name, or, if it can't hold any copies, a similar one."""
        if wanted not in self._folders:
            self._folders[wanted] = next(filter(self._can_hold_copies, self._similar_places(wanted)))
        return self._folders[wanted]

    def _can_hold_copies(self, place: Path) -> bool:
        """False if there is something else than a folder. Also for a link to one: scans don't follow links, so nothing behind it
        counts as a copy, and it can lead back to the original. And the original itself can lie in the target folder.
        """
        if not os.path.lexists(place):
            return self._take(place)
        return place.is_dir() and not place.is_symlink() and not _is_the_folder(place, self._original)

    def _similar_places(self, wanted: Path) -> Iterator[Path]:
        """The place itself, then "a (from usb).jpg", "a (from usb 2).jpg", and so on."""
        folder = self._folder_for(wanted.parent)
        yield folder / wanted.name
        for number in range(1, 10_000):
            yield folder / name_with(f" (from {self._origin}{f' {number}' if number > 1 else ''})", wanted.name)

    def _take(self, place: Path) -> bool:
        """False if something else gets this place already. Many disks don't tell "a.jpg" and "A.jpg" apart."""
        is_free = comparable(str(place)) not in self._taken
        self._taken.add(comparable(str(place)))
        return is_free

    def _is_same(self, one: Path, other: Path) -> bool:
        """False also if one of them can't be read: then nobody can rely on it."""
        try:
            if one.stat().st_size != other.stat().st_size or os.path.samefile(one, other):
                return False
            with open(one, "rb") as first, open(other, "rb") as second:
                while block := first.read(BLOCK_SIZE):
                    if self._should_stop():
                        raise ScanCancelled("The comparison was cancelled.")
                    if second.read(len(block)) != block:
                        return False
        except OSError:
            return False
        return True
