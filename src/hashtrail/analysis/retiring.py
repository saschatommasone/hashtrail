"""Can a whole disk go, with all roots on it? E.g. because it is old, or gets full, or is broken already.

That is the question of coverage.py for each of its roots, but copies in the other roots on the same disk don't count: they go, too.
What is still missing elsewhere can be copied first (copying.py). After that, the roots can be removed from the catalog. Otherwise,
hashtrail would say for years that a disk isn't connected, and count its files as copies "according to the last scans".
"""

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from hashtrail.analysis.coverage import CoverageReport, check_coverage
from hashtrail.analysis.disk_risks import disks_with_roots, number_of
from hashtrail.backups import read_status
from hashtrail.catalog.database import about_one_moment, catalog_file
from hashtrail.errors import HashtrailError
from hashtrail.mounted_disks import disk_behind
from hashtrail.units import format_size, plural


@dataclass(frozen=True)
class RootToRetire:
    """A root on the disk, and whether everything in it is on other disks, too."""

    name: str
    report: CoverageReport | None  # None if the catalog has no files in it

    @property
    def missing(self) -> int:
        return len(self.report.uncovered) if self.report else 0

    @property
    def missing_bytes(self) -> int:
        return sum(file.size or 0 for file in self.report.uncovered) if self.report else 0

    @property
    def tone(self) -> str:
        return self.report.tone if self.report else "good"

    @property
    def state(self) -> str:
        """What stands in the way, in a few words."""
        if self.report is None:
            return "empty"
        if self.missing:
            return f"{plural(self.missing, 'file')} ({format_size(self.missing_bytes)}) only here"
        if not self.report.is_covered:
            return "some files aren't in the catalog, or can't be read"
        return "all of it is on other disks" if self.tone == "good" else "all of it is on other disks, according to the last scans"


@dataclass(frozen=True)
class RetirePlan:
    disk_name: str
    roots: tuple[RootToRetire, ...]
    has_backups: bool  # the backups of the catalog are on it

    @property
    def tone(self) -> str:
        """As in CoverageReport: the worst one of its roots."""
        tones = {root.tone for root in self.roots}
        return "bad" if "bad" in tones or self.has_backups else "neutral" if "neutral" in tones else "good"

    @property
    def can_go(self) -> bool:
        return self.tone != "bad"

    @property
    def verdict(self) -> str:
        """The answer in one sentence."""
        missing = sum(root.missing for root in self.roots)
        if missing:
            return f"{self.disk_name} can't go yet: {plural(missing, 'file')} ({format_size(sum(root.missing_bytes for root in self.roots))}) can't be found on any other disk."
        if any(root.tone == "bad" for root in self.roots):
            return f"{self.disk_name} can't go yet: nothing can be said about some of its files."
        if self.has_backups:
            return f"{self.disk_name} can't go yet: the backups of hashtrail's catalog are on it. Choose another folder for them first."
        if self.tone == "neutral":
            return f"According to the last scans, everything on {self.disk_name} is also on other disks."
        return f"{self.disk_name} can go: everything on it is also on other disks."

    @property
    def remarks(self) -> list[str]:
        """What the answers about its roots are based on."""
        remarks = [f"{root.name}: {remark}" for root in self.roots if root.report for remark in root.report.remarks]
        if self.has_backups and not self.verdict.count("backups"):
            remarks.append("The backups of hashtrail's catalog are on this disk, too. Choose another folder for them.")
        return remarks


@about_one_moment
def plan_retiring(db: sqlite3.Connection, disk_name: str, should_stop: Callable[[], bool] = lambda: False) -> RetirePlan:
    """Look for a copy of each file on this disk, on all others."""
    disks = disks_with_roots(db)
    disk, roots = disks[number_of(disks, disk_name)]
    names = [root.name for root in roots]
    checked = []
    for root in roots:
        try:
            report = check_coverage(db, root, "", should_stop=should_stop, without_roots=names)
        except HashtrailError:
            if db.execute(
                "SELECT 1 FROM file_version AS v JOIN folder AS f ON f.id = v.folder_id WHERE f.root_id = ? AND v.removed_in_scan_id IS NULL LIMIT 1", (root.id,)
            ).fetchone():
                raise
            report = None  # there are no files in it
        checked.append(RootToRetire(root.name, report))
    folder = read_status(catalog_file(db)).folder
    has_backups = folder is not None and disk_behind(Path(folder), is_there=False).key == disk.key
    return RetirePlan(disk.name, tuple(checked), has_backups)
