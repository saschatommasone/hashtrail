"""What changed in a root between two scans: added, removed, modified and moved files.

Only the file versions that were added or removed between the two scans are read, so
this is quick even for big roots (see catalog/schema.py for how versions are stored).
"""

import sqlite3
from collections import defaultdict
from dataclasses import dataclass

from hashtrail.paths import join

ADDED = "added"
REMOVED = "removed"
MODIFIED = "modified"
MOVED = "moved"  # gone from one place, and the same content appeared in another


@dataclass(frozen=True)
class FileChange:
    """What happened to one file between two scans."""

    kind: str  # ADDED, REMOVED, MODIFIED or MOVED
    path: str  # where the file is afterwards; for a removed file, where it was
    old_path: str | None  # for a moved file: where it was before
    size: int | None  # None if unknown (imported manifests)


@dataclass(frozen=True)
class _Version:
    """What a file contained at one of the two times."""

    content_id: int
    size: int | None


def changes_between(db: sqlite3.Connection, root_id: int, from_scan: int, to_scan: int) -> list[FileChange]:
    """How the root's files changed from right after `from_scan` to right after `to_scan`.

    A `from_scan` of 0 means "before the first scan": then every file counts as added.
    The changes are sorted by path.
    """
    versions_before, versions_after = _versions_that_differ(db, root_id, from_scan, to_scan)
    changes = []

    for path in versions_before.keys() & versions_after.keys():
        # Also the same content can be in both, if a file was deleted and put back.
        if versions_before[path].content_id != versions_after[path].content_id:
            changes.append(FileChange(MODIFIED, path, None, versions_after[path].size))

    # A content that disappeared from one path and appeared at another was moved.
    removed_paths_by_content = defaultdict(list)
    for path in sorted(versions_before.keys() - versions_after.keys()):
        removed_paths_by_content[versions_before[path].content_id].append(path)
    for path in sorted(versions_after.keys() - versions_before.keys()):
        version = versions_after[path]
        old_paths = removed_paths_by_content.get(version.content_id)
        if old_paths:
            changes.append(FileChange(MOVED, path, old_paths.pop(0), version.size))
        else:
            changes.append(FileChange(ADDED, path, None, version.size))
    for old_paths in removed_paths_by_content.values():
        changes.extend(FileChange(REMOVED, path, None, versions_before[path].size) for path in old_paths)

    return sorted(changes, key=lambda change: change.path)


def _versions_that_differ(
    db: sqlite3.Connection, root_id: int, from_scan: int, to_scan: int
) -> tuple[dict[str, _Version], dict[str, _Version]]:
    """The versions that existed after `from_scan` but not after `to_scan`, and the reverse.

    Returns two dicts {path: version}: (gone by `to_scan`, new since `from_scan`).
    """
    rows = db.execute(
        """
        SELECT f.path AS folder, v.name, v.content_id, c.size,
               v.added_in_scan_id > :from_scan AS is_new
        FROM file_version AS v
        JOIN folder  AS f ON f.id = v.folder_id
        JOIN content AS c ON c.id = v.content_id
        WHERE f.root_id = :root_id
          AND (
                -- new: added after `from_scan`, and still there after `to_scan`
                (v.added_in_scan_id > :from_scan AND v.added_in_scan_id <= :to_scan
                 AND (v.removed_in_scan_id IS NULL OR v.removed_in_scan_id > :to_scan))
                -- gone: there after `from_scan`, removed by `to_scan`
             OR (v.added_in_scan_id <= :from_scan
                 AND v.removed_in_scan_id > :from_scan AND v.removed_in_scan_id <= :to_scan)
          )
        """,
        {"root_id": root_id, "from_scan": from_scan, "to_scan": to_scan},
    )
    gone, new = {}, {}
    for row in rows:
        versions = new if row["is_new"] else gone
        versions[join(row["folder"], row["name"])] = _Version(row["content_id"], row["size"])
    return gone, new
