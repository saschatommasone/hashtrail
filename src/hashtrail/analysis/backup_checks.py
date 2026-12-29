"""Is the data safe? Two checks, e.g. before and after cleaning up:

unique  Which files of a root exist in no other root? They have no backup.
lost    Which contents existed before, but exist nowhere now? Something got lost.

(The third check, whether a folder can be deleted, is in coverage.py.)

As in coverage.py, only files that a scan has seen on a disk count as existing, not entries
of imported manifests. The checks use what the catalog knows from the last scans, so scan
first to be up to date. What the catalog can't know is in blind_spots.py: tell the user, too.
"""

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from hashtrail.analysis.locations import FileInfo, Location
from hashtrail.catalog.database import about_one_moment
from hashtrail.catalog.lookalikes import find_lookalike_roots, is_on_another_disk
from hashtrail.catalog.roots import Root, is_gone, list_roots, require_root
from hashtrail.catalog.sql import named_list
from hashtrail.catalog.unreadable import unreadable_version_ids
from hashtrail.paths import join
from hashtrail.scan.excludes import ExcludeRules, can_be_gone_tomorrow


@dataclass(frozen=True)
class LostContent:
    """A content that existed before, but that no scan sees anywhere now."""

    sha256: bytes
    size: int | None
    last_location: Location  # where it was seen last
    gone_since: str  # start of the scan that found it gone
    changed: bool  # True if the file was changed (its old content is gone), not deleted
    may_be_skipped: bool = False  # scans skip a file that had it now, so it may still exist there


@about_one_moment
def files_without_copy_in_other_roots(
    db: sqlite3.Connection, root: Root, other_roots: Sequence[str] = (), min_size: int = 1, only_real_copies: bool = False
) -> list[FileInfo]:
    """Current files of `root` whose content exists in no other root, the biggest first.

    other_roots       only count copies in these roots; if empty, in all roots
    min_size          ignore smaller files; the default of 1 ignores empty files
    only_real_copies  not those that are only known from an imported list, and not what is probably the same file, reached in another
                      way. If no roots are named, these never count

    Which files count as copies is described in coverage.py.
    """
    named_roots = [require_root(db, name) for name in other_roots]
    if named_roots and not only_real_copies:
        counted_roots = named_roots
        condition = ""
    else:
        lookalikes = find_lookalike_roots(db, root)
        counted_roots = [other for other in named_roots or list_roots(db) if other.name not in lookalikes]
        # Not entries of imported manifests, and not the same file, reached in another way.
        condition = (
            "AND copy.mtime_ns IS NOT NULL AND (copy.inode IS NULL OR copy.inode IS NOT v.inode"
            " OR copy_folder.root_id IN (SELECT value FROM json_each(:on_other_disks)))"
        )
    counted_ids = [other.id for other in counted_roots if other.id != root.id and not is_gone(other)]
    root_filter, root_params = named_list("counted", counted_ids)
    root_params["unreadable"] = json.dumps(list(unreadable_version_ids(db)))
    root_params["in_bins"] = json.dumps(folders_in_bins(db, counted_roots))
    if condition:
        root_params["on_other_disks"] = json.dumps([other.id for other in counted_roots if is_on_another_disk(other, root)])
    rows = db.execute(
        f"""
        SELECT f.path AS folder, v.name, c.size
        FROM file_version AS v
        JOIN folder  AS f ON f.id = v.folder_id
        JOIN content AS c ON c.id = v.content_id
        WHERE f.root_id = :root_id
          AND v.removed_in_scan_id IS NULL
          AND (c.size IS NULL OR c.size >= :min_size)
          AND NOT EXISTS (
              SELECT 1
              FROM file_version AS copy
              JOIN folder AS copy_folder ON copy_folder.id = copy.folder_id
              WHERE copy.content_id = v.content_id
                AND copy.removed_in_scan_id IS NULL
                AND copy_folder.root_id IN ({root_filter})
                AND copy.id NOT IN (SELECT value FROM json_each(:unreadable))
                AND copy.folder_id NOT IN (SELECT value FROM json_each(:in_bins))
                {condition}
          )
        ORDER BY c.size DESC, f.path, v.name
        """,
        {"root_id": root.id, "min_size": min_size, **root_params},
    )
    return [FileInfo(Location(root.name, root.path, join(row["folder"], row["name"])), row["size"]) for row in rows]


def folders_in_bins(db: sqlite3.Connection, roots: Sequence[Root]) -> list[int]:
    """The recycle bins, snapshots and caches in these roots (the ids of their folders): what is in there is no backup."""
    folders = []
    for root in roots:
        is_bin_itself = can_be_gone_tomorrow(root.path.as_posix())
        rows = db.execute("SELECT id, path FROM folder WHERE root_id = ?", (root.id,))
        folders += [folder_id for folder_id, path in rows if is_bin_itself or can_be_gone_tomorrow(path)]
    return folders


@about_one_moment
def find_lost_contents(
    db: sqlite3.Connection, root_names: Sequence[str] = (), include_changed: bool = False, min_size: int = 1
) -> list[LostContent]:
    """Contents that the catalog saw before, but that exist nowhere now; most recently lost first.

    root_names       only contents last seen in these roots (all roots if empty)
    include_changed  also contents that disappeared because their file was changed;
                     normally only contents of deleted files are lost
    min_size         ignore smaller files; the default of 1 ignores empty files

    Contents of files that scans skip now are in the list, too, but marked (`may_be_skipped`).
    """
    rules_by_root = {root.name: ExcludeRules.from_text(root.excludes) for root in list_roots(db)}
    rows = db.execute(
        f"""
        SELECT v.content_id, c.sha256, c.size, r.name AS root_name, r.path AS root_folder,
               f.path AS folder, v.name, gone.started_at AS gone_since,
               -- changed, not deleted: a new version took its place in the same scan
               EXISTS (
                   SELECT 1 FROM file_version AS newer
                   WHERE newer.folder_id = v.folder_id AND newer.name = v.name
                     AND newer.added_in_scan_id = v.removed_in_scan_id
               ) AS changed
        FROM file_version AS v
        JOIN folder  AS f    ON f.id = v.folder_id
        JOIN root    AS r    ON r.id = f.root_id
        JOIN content AS c    ON c.id = v.content_id
        JOIN scan    AS gone ON gone.id = v.removed_in_scan_id
        WHERE v.removed_in_scan_id IS NOT NULL
          AND (c.size IS NULL OR c.size >= :min_size)
          AND NOT EXISTS (
              SELECT 1 FROM file_version AS current
              WHERE current.content_id = v.content_id AND current.removed_in_scan_id IS NULL
                AND current.mtime_ns IS NOT NULL
          )
        -- A content can disappear from several places at once: then a deleted file matters most.
        ORDER BY v.removed_in_scan_id DESC, changed, f.path, v.name
        """,
        {"min_size": min_size},
    )
    lost_by_content: dict[int, LostContent] = {}
    maybe_skipped_ids = set()
    for row in rows:
        path = join(row["folder"], row["name"])
        if rules_by_root[row["root_name"]].matches_any_part(path):
            maybe_skipped_ids.add(row["content_id"])
        # Rows come most recent first: keep where the content was seen last.
        if row["content_id"] not in lost_by_content and (not root_names or row["root_name"] in root_names):
            lost_by_content[row["content_id"]] = LostContent(
                sha256=row["sha256"],
                size=row["size"],
                last_location=Location(row["root_name"], Path(row["root_folder"]), path),
                gone_since=row["gone_since"],
                changed=bool(row["changed"]),
            )
    return [
        replace(lost, may_be_skipped=content_id in maybe_skipped_ids)
        for content_id, lost in lost_by_content.items()
        if include_changed or not lost.changed
    ]
