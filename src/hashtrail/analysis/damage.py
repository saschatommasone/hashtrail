"""Which files are damaged, as far as somebody has looked, and where is an intact copy of them?

Only a verify notices damage: the content of a file has changed, but its size and modification time haven't, so nobody has
saved it. (Or a program has kept the old time on purpose.) An ordinary scan only notices it in a file that couldn't be read before.
The catalog keeps the version from before that, and with it the hash of what the file should contain. So a damaged file can still
be found long after the verify, until it is repaired or saved.

hashtrail doesn't repair anything. It writes a script (see repair_script.py), which keeps the damaged file under another name.
"""

import os
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from hashtrail.analysis.copying import name_with
from hashtrail.analysis.disk_check import Copy, DiskCheck
from hashtrail.analysis.file_history import IN_BIN, THERE, describe_copies, sightings_of_content
from hashtrail.analysis.locations import Location
from hashtrail.catalog.database import about_one_moment
from hashtrail.catalog.files import sha256_before_damage
from hashtrail.catalog.roots import is_connected, list_roots, root_summaries
from hashtrail.paths import join
from hashtrail.scan.results import ScanCancelled
from hashtrail.shell_scripts import fits_into_script
from hashtrail.timestamps import format_day
from hashtrail.units import format_size, plural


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
    files: tuple[DamagedFile, ...]  # sorted by their places
    verified: tuple[tuple[str, str | None], ...] = ()  # (root, when all of its files were last read again)

    @property
    def repairable(self) -> tuple[DamagedFile, ...]:
        return tuple(file for file in self.files if file.repair is not None)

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
        if not self.files:
            return "No damaged files are known."
        count, possible = len(self.files), len(self.repairable)
        text = f"{plural(count, 'file seems', 'files seem')} to be damaged."
        if not possible:
            return f"{text} No intact copy can be reached right now."
        size = format_size(sum(file.size or 0 for file in self.repairable))
        return f"{text} {'It' if count == 1 else 'All of them' if possible == count else f'{possible:,} of them'} can be replaced by an intact copy ({size})."


@about_one_moment
def find_damaged_files(
    db: sqlite3.Connection, root_names: Sequence[str] = (), should_stop: Callable[[], bool] = lambda: False
) -> DamageReport:
    """The files that are damaged according to the last verify, in these roots (all if empty). The disks are looked at right now."""
    rows = db.execute(
        """
        SELECT v.id, f.root_id, f.path AS folder, v.name, v.mtime_ns, v.inode, c.size, c.sha256, s.started_at
        FROM file_version AS old  -- first the versions that were replaced: usually, these are few
        CROSS JOIN file_version AS v ON v.folder_id = old.folder_id AND v.name = old.name AND v.removed_in_scan_id IS NULL
                                    AND v.added_in_scan_id = old.removed_in_scan_id
        JOIN scan    AS s ON s.id = v.added_in_scan_id
        JOIN folder  AS f ON f.id = v.folder_id
        JOIN root    AS r ON r.id = f.root_id
        JOIN content AS c ON c.id = v.content_id
        WHERE old.removed_in_scan_id IS NOT NULL AND old.mtime_ns = v.mtime_ns AND old.content_id != v.content_id
          AND (s.kind = 'verify' OR old.inode IS v.inode)  -- else, it is another file, see sha256_before_damage
        ORDER BY r.name, f.path, v.name
        """
    ).fetchall()
    roots = {root.id: root for root in list_roots(db) if not root_names or root.name in root_names}
    finder = _RepairFinder(db, {root.id for root in roots.values() if is_connected(root)}, should_stop)
    files = []
    for row in rows:
        intact = sha256_before_damage(db, row["id"]) if row["root_id"] in roots else row["sha256"]
        if intact == row["sha256"]:
            continue  # not asked for, or it has its old content again
        root = roots[row["root_id"]]
        place = Location(root.name, root.path, join(row["folder"], row["name"]))
        file = Copy(row["id"], root, place, row["size"], row["mtime_ns"], row["inode"], row["started_at"])
        repair, problem = finder.find(file, intact)
        copies = describe_copies(db, intact)
        files.append(DamagedFile(place, row["size"], row["started_at"], row["sha256"], intact, copies, repair, problem))
    verified = tuple((summary["name"], summary["last_verify"]) for summary in root_summaries(db) if summary["id"] in roots and summary["host"])
    return DamageReport(tuple(files), verified)


class _RepairFinder:
    """Looks for an intact copy that is there right now, and for a new name for the damaged file."""

    def __init__(self, db: sqlite3.Connection, connected: set[int], should_stop: Callable[[], bool]):
        self._db, self._connected, self._should_stop = db, connected, should_stop
        self._disk = DiskCheck(db, checked_folder=None)
        self._taken: set[Path] = set()

    def find(self, file: Copy, intact_sha256: bytes) -> tuple[Repair | None, str]:
        """The repair, or why there is none."""
        if self._should_stop():
            raise ScanCancelled("The search was cancelled.")
        if file.root.is_remote:
            return None, "it is on another machine"
        if file.root.id not in self._connected:
            return None, "its disk isn't connected"
        if self._disk.problem_with(file):
            return None, "it is gone or was changed since: scan it again"
        place = self._disk.place_of(file.location)
        sightings = sightings_of_content(self._db, intact_sha256, self._should_stop)
        # Also one in a recycle bin helps right now, if there is no better one.
        there = [(it.location, self._disk.place_of(it.location)) for state in (THERE, IN_BIN) for it in sightings if it.state == state]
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
