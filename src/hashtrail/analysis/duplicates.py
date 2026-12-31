"""Finding duplicates: contents that currently exist in more than one place.

Hardlinks (several names for the same file on disk) take no extra space, so they count as
one copy: a group is only a duplicate if there are at least two physical copies. Files on a disk
that have the same inode number are one file, also if it is said to have only one name: network
disks often don't know better, or it was moved, and is still listed in its old place.
"""

import sqlite3
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path

from hashtrail.analysis.locations import Location
from hashtrail.catalog.database import about_one_moment
from hashtrail.catalog.roots import first_roots_on_same_disks
from hashtrail.catalog.unreadable import unreadable_version_ids
from hashtrail.paths import join
from hashtrail.scan.hashing import EMPTY_FILE_SHA256
from hashtrail.units import BIGGEST_NUMBER


@dataclass(frozen=True)
class DuplicateGroup:
    """One content and all the places where it currently exists."""

    sha256: bytes
    size: int | None  # None if unknown (only seen in imported manifests)
    copies: int  # physical copies: hardlinks of the same file count once
    root_count: int  # number of roots the copies are spread over
    locations: list[Location]

    @property
    def wasted_bytes(self) -> int | None:
        """Space taken by the extra copies."""
        return None if self.size is None else (self.copies - 1) * self.size


@dataclass(frozen=True)
class DuplicateSummary:
    """How many contents exist more than once, and how much space their extra copies take."""

    groups: int
    wasted_bytes: int  # sizes that are unknown count as 0
    empty_files: int = 0  # left out, although files of any other size are counted


@about_one_moment
def find_duplicates(
    db: sqlite3.Connection,
    *,
    root_names: Sequence[str] = (),
    min_size: int = 1,
    across_roots: bool = False,
    limit: int | None = 50,
) -> list[DuplicateGroup]:
    """Duplicate groups, the ones wasting the most space first.

    root_names    only look at files in these roots (all roots if empty)
    min_size      ignore smaller files; the default of 1 skips empty files
    across_roots  only contents found in more than one root
    limit         at most this many groups (None = all)
    """
    groups_sql, params = _duplicate_groups_sql(db, root_names, min_size, across_roots)
    sql = f"{groups_sql} ORDER BY (copies - 1) * COALESCE(size, 0) DESC, copies DESC, content_id"  # oldest first
    if limit is not None:
        sql += " LIMIT ?"
        params.append(min(limit, BIGGEST_NUMBER))

    unreadable_ids = unreadable_version_ids(db)
    return [
        DuplicateGroup(
            sha256=row["sha256"],
            size=row["size"],
            copies=row["copies"],
            root_count=row["root_count"],
            locations=_current_locations(db, row["content_id"], root_names, unreadable_ids),
        )
        for row in db.execute(sql, params).fetchall()
    ]


@about_one_moment
def summarize_duplicates(
    db: sqlite3.Connection, *, root_names: Sequence[str] = (), min_size: int = 1, across_roots: bool = False
) -> DuplicateSummary:
    """Number of duplicate groups and the space all their extra copies take (no limit)."""
    groups_sql, params = _duplicate_groups_sql(db, root_names, min_size, across_roots)
    row = db.execute(
        f"SELECT COUNT(*), COALESCE(SUM((copies - 1) * size), 0) FROM ({groups_sql})", params
    ).fetchone()
    empty_files = _count_empty_files(db, root_names, across_roots) if min_size == 1 else 0
    return DuplicateSummary(groups=row[0], wasted_bytes=row[1], empty_files=empty_files)


def _count_empty_files(db: sqlite3.Connection, root_names: Sequence[str], across_roots: bool) -> int:
    """How many files are empty, if there are several (with `across_roots`: in several roots). One alone has no duplicate."""
    root_filter, params = _root_filter(root_names)
    files, root_count = db.execute(
        f"""
        SELECT COUNT(*), COUNT(DISTINCT f.root_id)
        FROM content      AS c
        JOIN file_version AS v ON v.content_id = c.id AND v.removed_in_scan_id IS NULL
        JOIN folder       AS f ON f.id = v.folder_id
        JOIN root         AS r ON r.id = f.root_id
        WHERE c.sha256 = ? {root_filter}
        """,
        (EMPTY_FILE_SHA256, *params),
    ).fetchone()
    return files if (root_count if across_roots else files) > 1 else 0


def _duplicate_groups_sql(
    db: sqlite3.Connection, root_names: Sequence[str], min_size: int, across_roots: bool
) -> tuple[str, list]:
    """SQL for one row per duplicated content, without ordering. Returns (sql, parameters)."""
    root_filter, params = _root_filter(root_names)
    same_disks = " ".join(f"WHEN {root} THEN {first}" for root, first in first_roots_on_same_disks(db).items() if first != root)
    disk = f"CASE f.root_id {same_disks} ELSE f.root_id END" if same_disks else "f.root_id"
    sql = f"""
        SELECT v.content_id, c.sha256, c.size,
               -- Hardlinks (same disk, same inode) are one file: count them once.
               -- A file without an inode (e.g. imported) counts on its own.
               COUNT(DISTINCT CASE WHEN v.inode IS NULL THEN 'version ' || v.id
                                   ELSE {disk} || ':' || v.inode END) AS copies,
               COUNT(DISTINCT f.root_id) AS root_count
        FROM file_version AS v
        JOIN folder  AS f ON f.id = v.folder_id
        JOIN root    AS r ON r.id = f.root_id
        JOIN content AS c ON c.id = v.content_id
        WHERE v.removed_in_scan_id IS NULL
          AND (c.size IS NULL OR c.size >= ?)
          {root_filter}
        GROUP BY v.content_id
        HAVING copies > 1 {"AND root_count > 1" if across_roots else ""}
    """
    return sql, [min_size, *params]


def _current_locations(
    db: sqlite3.Connection, content_id: int, root_names: Sequence[str], unreadable_ids: Collection[int]
) -> list[Location]:
    """All places where a content is now, in these roots (in all roots if empty)."""
    root_filter, params = _root_filter(root_names)
    rows = db.execute(
        f"""
        SELECT v.id, r.name AS root_name, r.path AS root_folder, f.path AS folder, v.name,
               v.mtime_ns IS NULL AS only_in_manifest
        FROM file_version AS v
        JOIN folder AS f ON f.id = v.folder_id
        JOIN root   AS r ON r.id = f.root_id
        WHERE v.content_id = ? AND v.removed_in_scan_id IS NULL {root_filter}
        ORDER BY r.name, f.path, v.name
        """,
        (content_id, *params),
    )
    return [
        Location(
            row["root_name"],
            Path(row["root_folder"]),
            join(row["folder"], row["name"]),
            only_in_manifest=bool(row["only_in_manifest"]),
            is_unreadable=row["id"] in unreadable_ids,
        )
        for row in rows
    ]


def _root_filter(root_names: Sequence[str]) -> tuple[str, list]:
    """An SQL condition limiting rows to the given roots (none if the list is empty)."""
    if not root_names:
        return "", []
    placeholders = ", ".join("?" for _ in root_names)
    return f"AND r.name IN ({placeholders})", list(root_names)
