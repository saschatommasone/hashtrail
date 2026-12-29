"""Scans: every scan (or import) of a root is one row, and file versions refer to it."""

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass

from hashtrail.errors import HashtrailError
from hashtrail.paths import is_within, without_surrogates
from hashtrail.timestamps import parse_moment, to_utc_text, utc_now

# Values of scan.status
RUNNING = "running"
COMPLETE = "complete"
ABORTED = "aborted"  # stopped early: what it added is kept, but it recorded no removals


def start_scan(
    db: sqlite3.Connection, root_id: int, subtree: str, kind: str, source: str, started_at: str
) -> int:
    """Create a scan in state "running" and return its id, which no other scan has ever had."""
    # An older version of hashtrail that was still running during the upgrade doesn't count its scans.
    db.execute("UPDATE used_scan_ids SET highest = MAX(highest, (SELECT COALESCE(MAX(id), 0) FROM scan)) + 1")
    scan_id = db.execute("SELECT highest FROM used_scan_ids").fetchone()[0]
    db.execute(
        "INSERT INTO scan (id, root_id, subtree, kind, source, status, started_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (scan_id, root_id, subtree, kind, without_surrogates(source), RUNNING, started_at),
    )
    db.commit()
    return scan_id


def finish_scan(db: sqlite3.Connection, scan_id: int, status: str, stats: dict) -> None:
    """Set the final status and counters of a scan, and commit everything it wrote."""
    db.execute(
        "UPDATE scan SET status = ?, finished_at = ?, stats = ? WHERE id = ?",
        (status, utc_now(), json.dumps(stats), scan_id),
    )
    db.commit()


def abort_interrupted_scans(db: sqlite3.Connection, root_id: int) -> None:
    """Scans still marked as running were interrupted (crash, power loss): mark them aborted."""
    db.execute(
        "UPDATE scan SET status = ? WHERE root_id = ? AND status = ?", (ABORTED, root_id, RUNNING)
    )
    db.commit()


def latest_scan_id(db: sqlite3.Connection, root_id: int) -> int | None:
    """The root's most recent scan, or None if it has none."""
    return db.execute("SELECT MAX(id) FROM scan WHERE root_id = ?", (root_id,)).fetchone()[0]


def highest_scan_id(db: sqlite3.Connection) -> int:
    """The most recent scan of any root, or 0 if there was none."""
    return db.execute("SELECT COALESCE(MAX(id), 0) FROM scan").fetchone()[0]


def previous_scan_id(db: sqlite3.Connection, root_id: int, scan_id: int) -> int:
    """The root's scan before `scan_id`, or 0 ("before the first scan") if there is none."""
    row = db.execute("SELECT MAX(id) FROM scan WHERE root_id = ? AND id < ?", (root_id, scan_id)).fetchone()
    return row[0] or 0


def last_scan_of_whole_root(db: sqlite3.Connection, root_id: int, only_complete: bool = False) -> dict | None:
    """The most recent scan of all of a root, with its counters (see `list_scans`). Imports don't count."""
    row = db.execute(
        f"""
        SELECT * FROM scan WHERE root_id = ? AND subtree = '' AND kind != 'import'
        {"AND status = 'complete'" if only_complete else ""}
        ORDER BY id DESC LIMIT 1  -- not by time, which is wrong if the clock was
        """,
        (root_id,),
    ).fetchone()
    return None if row is None else {**dict(row), **json.loads(row["stats"] or "{}")}


def latest_scan_start(db: sqlite3.Connection, root_id: int, only_complete: bool = False) -> str | None:
    """When the most recent (complete) scan of the root started, or None if it has none."""
    status_filter = "AND status = 'complete'" if only_complete else ""
    row = db.execute(f"SELECT MAX(started_at) FROM scan WHERE root_id = ? {status_filter}", (root_id,)).fetchone()
    return row[0]


@dataclass(frozen=True)
class CompleteScan:
    """A scan that got to its end: then the catalog knows everything that was in that part of the root."""

    subtree: str  # the scanned part of the root ("" = all of it)
    started_at: str
    own_patterns: tuple[str, ...]  # names it skipped because of the user (older versions didn't store them)
    is_verify: bool = False  # it has read every file, not only new and changed ones


def complete_scans(db: sqlite3.Connection, root_id: int) -> list[CompleteScan]:
    """All complete scans of a root, the most recent first."""
    rows = db.execute(
        "SELECT subtree, started_at, stats, kind FROM scan WHERE root_id = ? AND status = ? ORDER BY id DESC",
        (root_id, COMPLETE),
    )
    scans = []
    for row in rows:
        stats = json.loads(row["stats"] or "{}")
        scans.append(CompleteScan(row["subtree"], row["started_at"], tuple(stats.get("own_patterns", ())), row["kind"] == "verify"))
    return scans


def last_scan_of(path: str, scans: Sequence[CompleteScan]) -> CompleteScan | None:
    """The most recent of these scans that has seen everything in the folder `path`. None if none has.

    A scan of another part of the root says nothing about this folder, however recent it is.
    """
    return next((scan for scan in scans if is_within(path, scan.subtree)), None)


def last_scans_of_parts(scans: Sequence[CompleteScan]) -> list[CompleteScan]:
    """Only the most recent scan of each part of a root, the most recent first. For `last_scan_of`, the others don't matter."""
    last_ones: dict[str, CompleteScan] = {}
    for scan in scans:
        last_ones.setdefault(scan.subtree, scan)
    return list(last_ones.values())


def last_verify_of_root(db: sqlite3.Connection, root_id: int) -> str | None:
    """When all files of a root were last read again, also if that was done one folder after the other: when the first of these verifies began.

    None if some of them never were.
    """
    verifies = last_scans_of_parts([scan for scan in complete_scans(db, root_id) if scan.is_verify])
    if not verifies or verifies[0].subtree == "":
        return verifies[0].started_at if verifies else None
    folders = db.execute(
        """
        SELECT DISTINCT f.path
        FROM folder AS f JOIN file_version AS v ON v.folder_id = f.id AND v.removed_in_scan_id IS NULL JOIN content AS c ON c.id = v.content_id
        WHERE f.root_id = ? AND c.size IS NOT 0
        """,
        (root_id,),
    )
    last_ones = [last_scan_of(path, verifies) for (path,) in folders]
    return min((scan.started_at for scan in last_ones if scan), default=None) if None not in last_ones else None


def unfinished_parts(db: sqlite3.Connection, root_id: int) -> list[str]:
    """The parts of a root whose last scan was stopped or refused, or is still running ("" = all of it).

    There, the catalog can lack files that exist, and list files that are gone. That is only over when
    a scan of the same part, or of a bigger one, gets to its end. A complete scan of another part doesn't help.
    """
    scans = db.execute("SELECT subtree, status FROM scan WHERE root_id = ? ORDER BY id", (root_id,)).fetchall()
    if not scans:
        return [""]  # the program was stopped right before the first scan
    parts: list[str] = []
    for scan in scans:
        if scan["status"] == COMPLETE:
            parts = [part for part in parts if not is_within(part, scan["subtree"])]
        elif not any(is_within(scan["subtree"], part) for part in parts):
            parts = [part for part in parts if not is_within(part, scan["subtree"])] + [scan["subtree"]]
    return parts


def resolve_scan_reference(db: sqlite3.Connection, root_id: int, reference: str) -> int:
    """Find the scan meant by `reference`: a scan id, or a date/time (the last scan until then)."""
    if reference.isdecimal():
        scan_ids = {row["id"] for row in db.execute("SELECT id FROM scan WHERE root_id = ?", (root_id,))}
        if int(reference) not in scan_ids:
            raise HashtrailError(f"Scan {reference} does not belong to this root.")
        return int(reference)

    moment = to_utc_text(parse_moment(reference))
    row = db.execute(
        "SELECT id FROM scan WHERE root_id = ? AND started_at <= ? ORDER BY id DESC LIMIT 1",
        (root_id, moment),
    ).fetchone()
    if row is None:
        raise HashtrailError(f"The root has no scan from {reference} or earlier.")
    return row["id"]


def list_scans(db: sqlite3.Connection, root_id: int | None = None) -> list[dict]:
    """All scans, oldest first (only those of one root, if given), with their counters (see ScanStats).

    Older versions counted files that are only in the cloud as errors. If such a scan has errors, nobody knows
    how many of them were in the cloud, so it has no `only_in_cloud`.
    """
    sql = "SELECT s.*, r.name AS root FROM scan AS s JOIN root AS r ON r.id = s.root_id"
    params: tuple = ()
    if root_id is not None:
        sql += " WHERE s.root_id = ?"
        params = (root_id,)
    scans = []
    for row in db.execute(sql + " ORDER BY s.id", params):
        scan = dict(row)
        scan.update(json.loads(scan.pop("stats") or "{}"))  # counters become normal fields
        if scan.get("errors") == 0:
            scan.setdefault("only_in_cloud", 0)
        scans.append(scan)
    return scans
