"""Can a whole disk go, with all roots on it? E.g. because it is old, or gets full, or is broken already.

That is the question of coverage.py for each of its roots, but copies in the other roots on the same disk don't count: they go, too.
What is still missing elsewhere can be copied first (copying.py). After that, the roots can be removed from the catalog. Otherwise,
hashtrail would say for years that a disk isn't connected, and count its files as copies "according to the last scans".

The catalog only knows the folders that were scanned, but the whole disk shall go. So this also looks for other folders on it, and for
other volumes on the same disk. If it isn't connected, or is another machine, nobody can do that, and the answer says so. The same goes
for volumes that aren't mounted. And hashtrail's own catalog can be on it, too.
"""

import os
import sqlite3
from collections.abc import Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from hashtrail.analysis.coverage import CoverageReport, check_coverage, describe_either_or
from hashtrail.analysis.disk_risks import disks_with_roots, number_of
from hashtrail.analysis.locations import Location
from hashtrail.backups import read_status
from hashtrail.catalog.database import about_one_moment, catalog_file
from hashtrail.catalog.files import count_current_files
from hashtrail.catalog.roots import Root, is_connected
from hashtrail.catalog.scans import complete_scans
from hashtrail.catalog.unreadable import list_unreadable
from hashtrail.mounted_disks import disk_behind, volumes_not_mounted_on, volumes_on
from hashtrail.scan.excludes import ExcludeRules, own_files, why_not_only_clutter
from hashtrail.scan.results import ScanCancelled
from hashtrail.scan.targets import path_as_on_disk
from hashtrail.scan.walker import walk_folders
from hashtrail.steps import StopCheck
from hashtrail.units import format_size, plural

# On the top level of a disk, besides what scans skip anyway. Nobody has put anything in there.
_MADE_BY_SYSTEMS = frozenset({".VolumeIcon.icns", ".apdisk", ".com.apple.timemachine.donotpresent"})


@dataclass(frozen=True)
class RootToRetire:
    """A root on the disk, and whether everything in it is on other disks, too."""

    name: str
    report: CoverageReport | None  # None if the catalog has no files in it
    problem: str = ""  # why nobody knows what is in it, although the catalog has no files

    @property
    def missing(self) -> int:
        return len(self.report.uncovered) if self.report else 0

    @property
    def missing_bytes(self) -> int:
        return sum(file.size or 0 for file in self.report.uncovered) if self.report else 0

    @property
    def tone(self) -> str:
        if self.report is None:
            return "bad" if self.problem else "good"
        return self.report.tone

    @property
    def state(self) -> str:
        """What stands in the way, in a few words."""
        if self.report is None:
            return self.problem or "empty"
        if self.missing:
            return f"{plural(self.missing, 'file')} ({format_size(self.missing_bytes)}) only here"
        if not self.report.is_covered:
            return "some files aren't in the catalog, or can't be read"
        if self.report.discarded:
            return f"all of it is on other disks, apart from {plural(len(self.report.discarded), 'file')} that you have discarded on purpose"
        return "all of it is on other disks" if self.tone == "good" else "all of it is on other disks, according to the last scans"


@dataclass(frozen=True)
class RetirePlan:
    """Whether a whole disk can go: what is known about each of its roots, and what nobody has ever scanned on it."""

    disk_name: str
    roots: tuple[RootToRetire, ...]
    has_backups: bool  # the backups of the catalog are on it
    never_scanned: tuple[str, ...] = ()  # files, folders and volumes on it that aren't in any root
    was_looked_at: bool = True  # False: it isn't connected, or is another machine, so there can be more that was never scanned
    is_this_computer: bool = False
    not_mounted: tuple[str, ...] = ()  # other volumes on it that nobody can look at right now
    catalog: Path | None = None  # hashtrail's own catalog, if that is on it

    @property
    def tone(self) -> str:
        """As in CoverageReport: the worst one of its roots."""
        tones = {root.tone for root in self.roots}
        if "bad" in tones or self.has_backups or self.catalog or self.never_scanned or self.is_this_computer:
            return "bad"
        return "neutral" if "neutral" in tones or self.not_mounted or not self.was_looked_at else "good"

    @property
    def can_go(self) -> bool:
        return self.tone != "bad"

    @property
    def either_or(self) -> list[str]:
        """As in CoverageReport: other folders that could go as well, but not both."""
        return sorted({folder for root in self.roots if root.report for folder in root.report.either_or})

    @property
    def verdict(self) -> str:
        """The answer in one sentence."""
        missing = sum(root.missing for root in self.roots)
        if missing:
            return (
                f"{self.disk_name} can't go yet: {plural(missing, 'file')} ({format_size(sum(root.missing_bytes for root in self.roots))}) "
                "can't be found on any other disk."
            )
        if self.is_this_computer:
            return "hashtrail can't say that about the disk of this computer: it only knows the folders that were scanned."
        if self.never_scanned:
            return (
                f"{self.disk_name} can't go yet: {plural(len(self.never_scanned), 'file or folder', 'files or folders')} on it "
                f"{'was' if len(self.never_scanned) == 1 else 'were'} never scanned."
            )
        if any(root.tone == "bad" for root in self.roots):
            return f"{self.disk_name} can't go yet: nothing can be said about some of its files."
        if self.catalog:
            return f"{self.disk_name} can't go yet: hashtrail's own catalog is on it, with the whole history."
        if self.has_backups:
            return f"{self.disk_name} can't go yet: the backups of hashtrail's catalog are on it. Choose another folder for them first."
        if self.either_or:
            return describe_either_or(self.disk_name, self.either_or, sum(root.report.either_or_count for root in self.roots if root.report))
        discarded = sum(len(root.report.discarded) for root in self.roots if root.report)
        if discarded:
            places = [place for root in self.roots if root.report for place in root.report.copy_places]
            when = "E" if self.was_looked_at and all(place.checked_now for place in places) else "According to the last scans, e"
            return (
                f"{when}verything that was scanned on {self.disk_name} is also on other disks, apart from {plural(discarded, 'file')} that "
                "you have discarded on purpose."
            )
        if self.tone == "neutral":
            return f"According to the last scans, everything that was scanned on {self.disk_name} is also on other disks."
        return f"{self.disk_name} can go: everything on it is also on other disks."

    @property
    def remarks(self) -> list[str]:
        """What the answers about its roots are based on. What matters most comes first."""
        remarks = []
        if self.catalog:
            remarks.append(
                f"The catalog is {self.catalog}. Quit hashtrail, copy its folder to another disk, and open the catalog there: "
                "“Open other catalog…”, "
                "or --catalog on the command line."
            )
        if self.not_mounted:
            is_there, not_mounted, them = "are other volumes", "aren't", "them"
            if len(self.not_mounted) == 1:
                is_there, not_mounted, them = "is another volume", "isn't", "it"
            remarks.append(
                f"There {is_there} on this disk that {not_mounted} mounted, so nobody knows what is in {them}: {', '.join(self.not_mounted)}. "
                f"Look at {them} yourself before you erase the disk."
            )
        if self.never_scanned:
            some = ", ".join(self.never_scanned[:5]) + (", …" if len(self.never_scanned) > 5 else "")
            remarks.append(
                f"Never scanned: {some}. Nobody knows whether that is anywhere else. Scan it, or delete it if you are sure that you don't "
                "need it."
            )
        elif not self.was_looked_at:
            remarks.append(f"Only the scanned folders on {self.disk_name} are known. If there are others, look at them yourself.")
        if self.has_backups and not self.verdict.count("backups"):
            remarks.append("The backups of hashtrail's catalog are on this disk, too. Choose another folder for them.")
        reports = [(root.name, root.report) for root in self.roots if root.report]
        remarks += [f"{name}: {doubt}" for name, report in reports for doubt in report.doubts]
        if self.can_go and any(report.copy_places for _, report in reports):
            remarks.append("The copies on the other disks have to stay. So retire only one disk, and check the next one after that.")
        return remarks + [f"{name}: {fact}" for name, report in reports for fact in report.facts]


@about_one_moment
def plan_retiring(
    db: sqlite3.Connection, disk_name: str, should_stop: StopCheck = lambda: False, could_go: Sequence[Location] = ()
) -> RetirePlan:
    """Look for a copy of each file on this disk, on all others. `could_go`: see `check_coverage`."""
    disks = disks_with_roots(db)
    disk, roots = disks[number_of(disks, disk_name)]
    names = [root.name for root in roots]
    checked = [_check(db, root, names, should_stop, could_go) for root in roots]
    catalog = path_as_on_disk(catalog_file(db))
    folder = read_status(catalog).folder
    has_backups = folder is not None and disk_behind(Path(folder), is_there=False).key == disk.key
    has_catalog = not disk.is_this_computer and disk_behind(catalog, is_there=True).key == disk.key
    here = [root.path for root in roots if not root.is_remote and is_connected(root)]
    was_looked_at = bool(here) and len(here) == len(roots) and not disk.is_machine
    never_scanned: list[str] = []
    if here and not disk.is_this_computer:
        never_scanned = sorted(_find_never_scanned(volumes_on(disk) or here, here, own_files(db)))
    not_mounted = () if disk.is_this_computer else tuple(volumes_not_mounted_on(disk))
    return RetirePlan(
        disk.name,
        tuple(checked),
        has_backups,
        tuple(never_scanned),
        was_looked_at,
        disk.is_this_computer,
        not_mounted,
        catalog if has_catalog else None,
    )


def _check(db: sqlite3.Connection, root: Root, names: list[str], should_stop: StopCheck, could_go: Sequence[Location]) -> RootToRetire:
    """One of the roots on the disk. `names` are all of them: copies in there don't count."""
    if count_current_files(db, root.id) or list_unreadable(db, root.id):
        return RootToRetire(root.name, check_coverage(db, root, "", should_stop=should_stop, without_roots=names, could_go=could_go))
    # The catalog has no files in it. But that can also be because it was never read.
    if not any(scan.subtree == "" for scan in complete_scans(db, root.id)):
        return RootToRetire(root.name, None, "it was never scanned to the end")
    if is_connected(root):
        # Also those that scans skip because of the user's own patterns.
        rules = ExcludeRules(use_defaults=ExcludeRules.from_text(root.excludes).use_defaults)
        for listing in walk_folders(path_as_on_disk(root.path), "", rules, skip_files=own_files(db), before_deleting=True):
            if should_stop():
                raise ScanCancelled("The check was cancelled.")
            if listing.error or listing.files or listing.unreadable:
                return RootToRetire(root.name, None, "there are files in it that no scan has seen, or that scans skip")
    return RootToRetire(root.name, None)


def _find_never_scanned(volumes: Iterable[Path], roots: Iterable[Path], skipped: Collection[str]) -> Iterator[str]:
    """What is on these volumes, but in none of the roots. A folder counts as one, with all that is in it."""
    clutter, scanned = ExcludeRules(), {Path(os.path.realpath(root)) for root in roots}
    above_roots = {folder for root in scanned for folder in root.parents}
    all_volumes = [Path(os.path.realpath(volume)) for volume in volumes]
    for volume in all_volumes:
        to_look_at = [volume]
        while to_look_at:
            folder = to_look_at.pop()
            if any(folder == root or folder.is_relative_to(root) for root in scanned):
                continue
            if folder not in above_roots and folder != volume:
                if _has_files(folder, clutter):
                    yield str(folder)
                continue
            try:
                entries = sorted(os.scandir(folder), key=lambda entry: entry.name, reverse=True)
            except OSError:
                yield str(folder)  # nobody can tell what is in it
                continue
            for entry in entries:
                if entry.is_dir(follow_symlinks=False) and why_not_only_clutter(entry.path, skipped):
                    yield entry.path
                    continue
                if clutter.matches(entry.name) or entry.name in _MADE_BY_SYSTEMS or entry.path in skipped or entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if Path(entry.path) not in all_volumes:
                        to_look_at.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_size:
                    yield entry.path


def _has_files(folder: Path, clutter: ExcludeRules) -> bool:
    """False if there are only empty files, empty folders and clutter in it. True if it can't be read."""
    listings = walk_folders(folder, "", clutter, before_deleting=True)
    return any(listing.error or listing.unreadable or any(file.size for file in listing.files) for listing in listings)
