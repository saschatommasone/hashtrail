"""What would be lost if a disk broke right now, or a whole NAS?

`backup_checks.py` answers that for a root: a copy in any other root counts there, even if both are on the same disk. Here, all roots
on one disk belong together, and all shares of one machine. For each of them, this counts the contents that exist nowhere else.

These are numbers from the last scans. Which files count as copies is described in coverage.py. If two roots seem to be the same
folder, reached in two ways, they count as one disk: together, they have one copy of each file, not two.
"""

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from hashtrail.analysis.backup_checks import files_with_doubtful_copy, folders_in_bins
from hashtrail.analysis.blind_spots import doubts_about_old_scans, doubts_about_places, doubts_about_unknown_files
from hashtrail.analysis.locations import FileInfo, Location
from hashtrail.catalog.database import about_one_moment
from hashtrail.catalog.lookalikes import find_lookalike_pairs
from hashtrail.catalog.discards import discarded_content_ids
from hashtrail.catalog.roots import Root, current_host, is_connected, is_gone, list_roots
from hashtrail.catalog.scans import last_scan_of_whole_root, latest_scan_start
from hashtrail.catalog.unreadable import unreadable_version_ids
from hashtrail.errors import HashtrailError
from hashtrail.mounted_disks import DiskBehind, disk_behind, machine_name
from hashtrail.paths import join
from hashtrail.units import format_size, plural, with_note


@dataclass(frozen=True)
class DiskRisk:
    """A disk (or another machine) with scanned folders, and what exists only there."""

    name: str
    roots: tuple[str, ...]
    is_connected: bool  # at least one of its roots can be looked at right now
    contents: int  # different contents on it, without empty files
    only_here: int  # of these, how many exist on no other disk
    only_here_bytes: int
    is_machine: bool = False
    note: str = ""  # what the user has written about its roots
    last_scan: str | None = None  # of its roots, the one whose last scan was the longest time ago. None if one was never scanned to the end

    @property
    def state(self) -> str:
        """Why it can't be looked at right now, and maybe where it is. "" if it can."""
        return "" if self.is_connected else with_note("another machine" if self.is_machine else "not connected", self.note)

    @property
    def loss(self) -> str:
        """What would be gone, in words."""
        if not self.only_here:
            return "nothing"
        return f"{plural(self.only_here, 'content')} ({format_size(self.only_here_bytes)})"


@about_one_moment
def what_if_disks_die(db: sqlite3.Connection) -> list[DiskRisk]:
    """All disks, the one with the greatest loss first."""
    disks = disks_with_roots(db)
    rows = db.execute(
        f"""
        {_CONTENTS_BY_DISK}
        SELECT p.disk, p.contents, COALESCE(o.contents, 0) AS only_here, COALESCE(o.bytes, 0) AS bytes
        FROM (SELECT disk, COUNT(*) AS contents FROM place GROUP BY disk) AS p
        LEFT JOIN (
            SELECT disk, COUNT(*) AS contents, SUM(c.size) AS bytes FROM only_one JOIN content AS c ON c.id = content_id GROUP BY disk
        ) AS o ON o.disk = p.disk
        """,
        _parameters(db, disks),
    )
    counts = {row["disk"]: row for row in rows}
    risks = []
    for number, (disk, roots) in enumerate(disks):
        row = counts.get(number)
        risks.append(
            DiskRisk(
                disk.name,
                tuple(root.name for root in roots),
                any(map(is_connected, roots)),
                row["contents"] if row else 0,
                row["only_here"] if row else 0,
                row["bytes"] if row else 0,
                disk.is_machine,
                "; ".join(dict.fromkeys(root.note for root in roots if root.note)),
                _oldest_scan(db, roots),
            )
        )
    return sorted(risks, key=lambda risk: (-risk.only_here_bytes, -risk.only_here, risk.name))


@about_one_moment
def files_only_on(db: sqlite3.Connection, disk_name: str, limit: int = 0) -> list[FileInfo]:
    """The files whose content exists only on this disk, the biggest first. Of several with the same content, all are listed."""
    disks = disks_with_roots(db)
    number = number_of(disks, disk_name)
    roots = {root.id: root for root in disks[number][1]}
    rows = db.execute(
        f"""
        {_CONTENTS_BY_DISK}
        SELECT f.root_id, f.path AS folder, v.name, c.size
        FROM only_one AS o
        JOIN file_version AS v ON v.content_id = o.content_id AND v.removed_in_scan_id IS NULL
        JOIN folder       AS f ON f.id = v.folder_id AND f.root_id IN (SELECT value FROM json_each(:roots))
        JOIN content      AS c ON c.id = v.content_id
        WHERE o.disk = :disk
        ORDER BY c.size DESC, f.root_id, f.path, v.name
        LIMIT :limit
        """,
        {**_parameters(db, disks), "disk": number, "roots": json.dumps(list(roots)), "limit": limit or -1},
    )
    return [FileInfo(Location(roots[row["root_id"]].name, roots[row["root_id"]].path, join(row["folder"], row["name"])), row["size"]) for row in rows]


@about_one_moment
def doubts_about_same_disk(db: sqlite3.Connection, root: Root, other_roots: Sequence[str] = ()) -> list[str]:
    """`files_without_copy_in_other_roots` (with the same arguments) counts a copy in any other root, even if both are on one disk."""
    disk, on_it = next(((disk, roots) for disk, roots in disks_with_roots(db) if root in roots), (None, []))
    neighbours = {other.id: other.name for other in on_it if other != root and (not other_roots or other.name in other_roots)}
    if disk is None or not neighbours:
        return []
    rows = db.execute("SELECT id FROM folder WHERE root_id IN (SELECT value FROM json_each(?))", (json.dumps(list(neighbours)),))
    count = files_with_doubtful_copy(db, root, other_roots, without_folders=[folder_id for (folder_id,) in rows])
    if not count:
        return []
    where = f"machine ({disk.name})" if disk.is_machine else "disk"
    return [
        f"{plural(count, 'file')} of {root.name} only {'has a copy' if count == 1 else 'have copies'} on the same {where}, in "
        f"{', '.join(neighbours.values())}. "
        "If that breaks, both are gone. “If a disk dies” (hashtrail disks) doesn't count such copies."
    ]


def number_of(disks: Sequence[tuple[DiskBehind, Sequence[Root]]], disk_name: str) -> int:
    """Which one of these disks has this name? An unknown name is an error."""
    number = next((number for number, (disk, _) in enumerate(disks) if disk.name == disk_name), None)
    if number is None:
        names = ", ".join(sorted(disk.name for disk, _ in disks))
        raise HashtrailError(f"There is no disk named {disk_name!r}. There is: {names}." if disks else "Nothing was scanned yet.")
    return number


def describe_risks(risks: Sequence[DiskRisk]) -> str:
    """The answer in one sentence."""
    if not risks:
        return "Nothing was scanned yet."
    if len(risks) == 1:
        return f"Everything that was scanned is on {risks[0].name}. If that breaks, all of it is gone."
    at_risk = [risk for risk in risks if risk.only_here]
    if not at_risk:
        return "Whichever disk breaks: everything that was scanned on it also exists on another one."
    return (
        f"{plural(len(at_risk), 'disk holds', 'disks hold')} something that exists nowhere else. The most is on {at_risk[0].name}: "
        f"{at_risk[0].loss}."
    )


def _oldest_scan(db: sqlite3.Connection, roots: Sequence[Root]) -> str | None:
    """When the roots were last scanned: all of them, or if that has never happened, a part.

    The oldest of these moments, and None if one never was.
    """
    moments = []
    for root in roots:
        scan = last_scan_of_whole_root(db, root.id, only_complete=True)
        moments.append(scan["started_at"] if scan else latest_scan_start(db, root.id, only_complete=True))
    return min(moments, default=None) if None not in moments else None


def doubts_about_risks(db: sqlite3.Connection, risks: Sequence[DiskRisk], disk_name: str = "") -> list[str]:
    """Why the disks may be other ones than it seems, and which files aren't counted.

    `disk_name`: only what matters for the answer about this disk.
    """
    names = next((risk.roots for risk in risks if risk.name == disk_name), ())
    # What is only in the cloud isn't on the disk, so it isn't gone with it.
    in_catalog = doubts_about_places(db) + doubts_about_old_scans(db)
    return _doubts_about_disks(risks) + in_catalog + doubts_about_unknown_files(db, names, also_in_cloud=False) + _discarded_on_one_disk(db)


def _discarded_on_one_disk(db: sqlite3.Connection) -> list[str]:
    """What isn't counted, because the user has said that nobody needs it."""
    parameters = _parameters(db, disks_with_roots(db))
    if parameters["discarded"] == "[]":
        return []
    query = f"{_CONTENTS_BY_DISK} SELECT COUNT(*) FROM only_one WHERE content_id IN (SELECT value FROM json_each(:these))"
    count = db.execute(query, {**parameters, "discarded": "[]", "these": parameters["discarded"]}).fetchone()[0]
    if not count:
        return []
    is_only, does_not = ("is", "doesn’t") if count == 1 else ("are", "don’t")
    return [f"{plural(count, 'content')} that you have discarded on purpose {is_only} only on one disk, too, but {does_not} count here."]


def _doubts_about_disks(risks: Sequence[DiskRisk]) -> list[str]:
    doubts = []
    machines = [risk.name for risk in risks if risk.is_machine]
    if len(machines) > 1:
        doubts.append(
            "If some of these are one and the same machine under two names, their files are no copies of each other: "
            f"{', '.join(machines)}."
        )
    away = [risk.name for risk in risks if not risk.is_connected and not risk.is_machine]
    if away and len(risks) > 1:
        doubts.append(
            f"{'This disk is' if len(away) == 1 else 'These disks are'} not connected, so nobody can tell whether it is one of the others, "
            f"with another name: {', '.join(away)}."
        )
    return doubts


# `place`: for each content, the disks that have a copy that counts. `only_one`: the contents that only one disk has.
_CONTENTS_BY_DISK = """
    WITH place AS MATERIALIZED (
        SELECT DISTINCT v.content_id, d.value AS disk
        FROM file_version AS v
        JOIN folder  AS f ON f.id = v.folder_id
        JOIN json_each(:disk_of_root) AS d ON CAST(d.key AS INTEGER) = f.root_id
        JOIN content AS c ON c.id = v.content_id
        WHERE v.removed_in_scan_id IS NULL AND v.mtime_ns IS NOT NULL AND (c.size IS NULL OR c.size > 0)
          AND v.id NOT IN (SELECT value FROM json_each(:unreadable))
          AND v.folder_id NOT IN (SELECT value FROM json_each(:in_bins))
    ),
    only_one AS MATERIALIZED (
        SELECT content_id, MIN(disk) AS disk FROM place
        WHERE content_id NOT IN (SELECT value FROM json_each(:discarded))  -- nobody would miss those
        GROUP BY content_id HAVING COUNT(*) = 1
    )
"""


def _parameters(db: sqlite3.Connection, disks: Sequence[tuple[DiskBehind, Sequence[Root]]]) -> dict[str, str]:
    return {
        "disk_of_root": json.dumps({root.id: number for number, (_, roots) in enumerate(disks) for root in roots}),
        "unreadable": json.dumps(list(unreadable_version_ids(db))),
        "in_bins": json.dumps(folders_in_bins(db, [root for _, roots in disks for root in roots])),
        "discarded": json.dumps(discarded_content_ids(db)),
    }


def disks_with_roots(db: sqlite3.Connection) -> list[tuple[DiskBehind, list[Root]]]:
    """The disks that roots are on, each with its roots. No name is there twice."""
    roots = [root for root in list_roots(db) if not root.is_imported and not is_gone(root)]
    disk_of = {root.name: _disk_behind_root(root) for root in roots}
    for one, other in find_lookalike_pairs(db):  # probably one folder, reached in two ways
        if one in disk_of and other in disk_of:
            same, keep = disk_of[other], disk_of[one]
            disk_of = {name: keep if disk.key == same.key else disk for name, disk in disk_of.items()}
    found: dict[str, tuple[DiskBehind, list[Root]]] = {}
    for root in roots:
        disk = disk_of[root.name]
        found.setdefault(disk.key, (disk, []))[1].append(root)
    names: dict[str, int] = {}
    disks = []
    for disk, on_it in found.values():
        names[disk.name] = names.get(disk.name, 0) + 1
        name = disk.name if names[disk.name] == 1 else f"{disk.name} ({on_it[0].name})"
        disks.append((DiskBehind(disk.key, name, disk.is_this_computer, disk.is_machine), on_it))
    return disks


def _disk_behind_root(root: Root) -> DiskBehind:
    if root.is_remote:
        host = machine_name(root.host or "")
        return DiskBehind(f"machine:{host}", host, is_machine=True)
    is_there = is_connected(root)
    disk = disk_behind(Path(root.path), is_there)
    if disk.key.startswith("path:") and not is_there and root.host != current_host():  # it was scanned on another computer, with this catalog
        return DiskBehind(f"machine:{root.host}", root.host or "", is_machine=True)
    return disk
