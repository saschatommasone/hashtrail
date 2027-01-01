"""Which files are damaged, as far as somebody has looked, and where is an intact copy of them?

Only a verify notices damage: the content of a file has changed, but its size and modification time haven't, so nobody has
saved it. (Or a program has kept the old time on purpose.) An ordinary scan only notices it in a file that couldn't be read before.
The catalog keeps the version from before that, and with it the hash of what the file should contain. So a damaged file can still
be found long after the verify, until it is repaired or saved.

hashtrail doesn't repair anything. It writes a script (see repair_script.py), which keeps the damaged file under another name.
"""

import os
import sqlite3
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from hashtrail.analysis.blind_spots import skipped_patterns
from hashtrail.analysis.copying import name_with
from hashtrail.analysis.disk_check import Copy
from hashtrail.analysis.file_history import IN_BIN, THERE, PlacesNow, Sighting, describe_copies, sightings_of_content
from hashtrail.analysis.locations import Location
from hashtrail.catalog.database import about_one_moment
from hashtrail.catalog.files import DamagedVersion, damaged_versions
from hashtrail.catalog.roots import Root, list_roots
from hashtrail.catalog.scans import last_verify_of_root
from hashtrail.catalog.unreadable import SAME_NAME_REASON, is_only_in_cloud, known_but_unreadable, list_unreadable
from hashtrail.paths import join, location
from hashtrail.scan.results import SilentChange
from hashtrail.shell_scripts import fits_into_script
from hashtrail.steps import StopCheck
from hashtrail.timestamps import format_day
from hashtrail.units import format_size, plural


VERIFIED_LONG_AGO = timedelta(days=365)  # an older answer says little about today


@dataclass(frozen=True)
class Repair:
    """How a damaged file can be replaced by an intact copy."""

    file_on_disk: Path
    copy: Location
    copy_on_disk: Path
    kept_as: Path  # the new name of the damaged file


@dataclass(frozen=True)
class DamagedFile:
    """A file whose content changed, although nobody saved it."""

    location: Location
    size: int | None
    found_at: str  # when the scan began that has found it, mostly a verify
    sha256: bytes  # what it contains now
    intact_sha256: bytes  # what it should contain
    copies: str  # where the intact content is, in words: "usb:a.jpg, ...", or "none"
    repair: Repair | None
    problem: str = ""  # why it can't be repaired right now, if so


@dataclass(frozen=True)
class DamageReport:
    """Which files are damaged, and how much is known about the others."""

    files: tuple[DamagedFile, ...]  # sorted by their places
    verified: tuple[tuple[str, str | None], ...] = ()  # (root, when all of its files were last read again)
    # What the last scans couldn't read, with the reason. A disk that fails mostly begins with that. Without what is only in the cloud.
    not_readable: tuple[tuple[str, str], ...] = ()
    no_longer_readable: int = 0  # how many files that an earlier scan could read
    skipped: tuple[str, ...] = ()  # "root: patterns" of names that scans skip because of the user, so no verify has read such files

    @property
    def repairable(self) -> tuple[DamagedFile, ...]:
        return tuple(file for file in self.files if file.repair is not None)

    @property
    def tone(self) -> str:
        """As in CoverageReport. If nobody has looked, that is no good news."""
        if self.files or self.no_longer_readable:
            return "bad"
        too_old = (datetime.now(timezone.utc) - VERIFIED_LONG_AGO).isoformat()
        is_unknown = self.not_readable or self.skipped or any(moment is None or moment < too_old for _, moment in self.verified)
        return "neutral" if is_unknown or not self.verified else "good"

    @property
    def remarks(self) -> list[str]:
        remarks = []
        if self.not_readable:
            place, reason = self.not_readable[0]
            remarks.append(
                f"{plural(len(self.not_readable), 'file or folder', 'files or folders')} could not be read by the last scan, so what is in "
                "there is unknown, "
                f"e.g. {place} ({reason})."
            )
        if self.skipped:
            remarks.append(f"Scans skip the names that you have chosen ({'; '.join(self.skipped)}), so nobody has verified such files.")
        return [*remarks, self.remark]

    @property
    def remark(self) -> str:
        """How far the answer goes: damage in files that nobody has read again is unknown."""
        never = [name for name, moment in self.verified if moment is None]
        dates = [f"{name} {format_day(moment)}" for name, moment in sorted(self.verified, key=lambda one: one[1] or "") if moment]
        text = "Only a verify finds damage, because it reads every file again."
        text += f" Last ones: {', '.join(dates)}." if dates else ""
        return text + (f" Never verified: {', '.join(never)}." if never else "")

    @property
    def verdict(self) -> str:
        """The answer in one sentence."""
        if not self.files and self.no_longer_readable:
            return f"{plural(self.no_longer_readable, 'file')} can't be read anymore. Apart from that, no damaged files are known."
        if not self.files and self.verified and all(moment is None for _, moment in self.verified):
            return "No damaged files are known, because nobody has looked yet."
        if not self.files:
            return "No damaged files are known."
        count, possible = len(self.files), len(self.repairable)
        text = f"{plural(count, 'file seems', 'files seem')} to be damaged."
        if not possible:
            return f"{text} No intact copy can be reached right now."
        size = format_size(sum(file.size or 0 for file in self.repairable))
        return (
            f"{text} {'It' if count == 1 else 'All of them' if possible == count else f'{possible:,} of them'} can be replaced by an "
            f"intact copy ({size})."
        )


@about_one_moment
def find_damaged_files(
    db: sqlite3.Connection, root_names: Sequence[str] = (), should_stop: StopCheck = lambda: False
) -> DamageReport:
    """The files that are damaged according to the last verify, in these roots (all if empty). The disks are looked at right now."""
    roots = {root.id: root for root in list_roots(db) if not root_names or root.name in root_names}
    versions = [version for version in damaged_versions(db) if version.root_id in roots]
    files = _look_at(db, roots, versions, should_stop) if versions else []  # else, nobody has to wait for a disk
    verified = tuple((root.name, last_verify_of_root(db, root.id)) for root in roots.values() if root.host)
    not_readable = [
        (location(root.name, problem.path), problem.reason)
        for root in roots.values()
        for problem in list_unreadable(db, root.id)
        if not is_only_in_cloud(problem.reason) and problem.reason != SAME_NAME_REASON
    ]
    no_longer_readable = sum(len(known_but_unreadable(db, root_id)) for root_id in roots)
    skipped = tuple(f"{root.name}: {', '.join(patterns)}" for root in roots.values() if (patterns := skipped_patterns(db, root)))
    return DamageReport(tuple(files), verified, tuple(not_readable), no_longer_readable, skipped)


def _look_at(db: sqlite3.Connection, roots: dict[int, Root], versions: Sequence[DamagedVersion], should_stop: StopCheck) -> list[DamagedFile]:
    """Each of these damaged files, with the places of its intact content right now, and how it can be repaired."""
    places, files = PlacesNow(db), []
    finder = _RepairFinder(places)
    for version_id, root_id, _, intact in versions:
        row = db.execute(
            """
            SELECT v.id, f.path AS folder, v.name, v.mtime_ns, v.inode, c.size, c.sha256, s.started_at
            FROM file_version AS v
            JOIN scan AS s ON s.id = v.added_in_scan_id
            JOIN folder AS f ON f.id = v.folder_id
            JOIN content AS c ON c.id = v.content_id
            WHERE v.id = ?
            """,
            (version_id,),
        ).fetchone()
        root = roots[root_id]
        place = Location(root.name, root.path, join(row["folder"], row["name"]))
        file = Copy(row["id"], root, place, row["size"], row["mtime_ns"], row["inode"], row["started_at"])
        sightings = sightings_of_content(db, intact, should_stop, places=places)
        repair, problem = finder.find(file, sightings)
        files.append(DamagedFile(place, row["size"], row["started_at"], row["sha256"], intact, describe_copies(sightings), repair, problem))
    return files


@about_one_moment
def damage_found_since(db: sqlite3.Connection, scan_id: int) -> dict[str, list[SilentChange]]:
    """What scans after this one have found: {root: files}. A scan that was stopped has no result, but what it has found must not get lost.

    The next verify doesn't report it again: for it, the damaged content is the one that the catalog knows.
    """
    roots, found = {root.id: root.name for root in list_roots(db)}, defaultdict(list)
    for version in damaged_versions(db):
        if version.scan_id > scan_id:
            row = db.execute(
                """
                SELECT f.path AS folder, v.name, c.sha256
                FROM file_version AS v JOIN folder AS f ON f.id = v.folder_id JOIN content AS c ON c.id = v.content_id WHERE v.id = ?
                """,
                (version.version_id,),
            ).fetchone()
            found[roots[version.root_id]].append(SilentChange(join(row["folder"], row["name"]), version.intact_sha256, row["sha256"]))
    return dict(found)


class _RepairFinder:
    """Looks for an intact copy that is there right now, and for a new name for the damaged file."""

    def __init__(self, places: PlacesNow):
        self._places = places
        self._taken: set[Path] = set()

    def find(self, file: Copy, sightings: Sequence[Sighting]) -> tuple[Repair | None, str]:
        """The repair, or why there is none. `sightings` are all places of the intact content."""
        if file.root.is_remote:
            return None, "it is on another machine"
        if file.root.id not in self._places.connected:
            return None, "its disk isn't connected"
        if self._places.disk.problem_with(file):
            return None, "it is gone or was changed since: scan it again"
        place = self._places.place_of(file.location)
        # Also one in a recycle bin helps right now, if there is no better one.
        in_order = [sighting for state in (THERE, IN_BIN) for sighting in sightings if sighting.state == state]
        there = [(sighting.location, self._places.place_of(sighting.location)) for sighting in in_order]
        copy = next(((location, path) for location, path in there if fits_into_script(path)), None)
        if copy is None:
            return None, "no intact copy is known" if not sightings else "no intact copy can be reached right now"
        if not fits_into_script(place):
            return None, "there is a line break or the like in its name"
        return Repair(place, *copy, self._free_name(place)), ""

    def _free_name(self, place: Path) -> Path:
        """ "a (damaged).jpg", or, if there is one already, "a (damaged 2).jpg", and so on."""
        number = 1
        while True:
            kept = place.with_name(name_with(f" (damaged{f' {number}' if number > 1 else ''})", place.name))
            if kept not in self._taken and not os.path.lexists(kept):
                self._taken.add(kept)
                return kept
            number += 1
