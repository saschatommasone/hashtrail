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
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from hashtrail.analysis.locations import FileInfo, Location
from hashtrail.catalog.database import about_one_moment
from hashtrail.catalog.discards import discarded_content_ids, discarded_hashes
from hashtrail.catalog.files import sha256_before_damage
from hashtrail.catalog.lookalikes import find_lookalike_roots, is_on_another_disk
from hashtrail.catalog.roots import Root, is_gone, list_roots, require_root
from hashtrail.catalog.sql import named_list
from hashtrail.catalog.unreadable import unreadable_version_ids
from hashtrail.paths import join
from hashtrail.scan.excludes import ExcludeRules, can_be_gone_tomorrow
from hashtrail.units import plural


# What happened to the last file that had a content.
DELETED = "deleted"
CHANGED = "changed"  # somebody has saved something else. That happens all the time, and mostly, nobody misses the old content
DAMAGED = "damaged"  # it has another content now, but nobody has saved it, see damage.py


@dataclass(frozen=True)
class LostContent:
    """A content that existed before, but that no scan sees anywhere now."""

    sha256: bytes
    size: int | None
    last_location: Location  # where it was seen last
    gone_since: str  # start of the scan that found it gone
    how: str  # DELETED, CHANGED or DAMAGED
    may_be_skipped: bool = False  # scans skip a file that had it now, so it may still exist there
    is_discarded: bool = False  # the user has said that this was on purpose, see catalog/discards.py


@about_one_moment
def files_without_copy_in_other_roots(
    db: sqlite3.Connection,
    root: Root,
    other_roots: Sequence[str] = (),
    min_size: int = 1,
    only_real_copies: bool = False,
    without_folders: Collection[int] = (),
    also_discarded: bool = False,
) -> list[FileInfo]:
    """Current files of `root` whose content exists in no other root, the biggest first.

    other_roots       only count copies in these roots; if empty, in all roots
    min_size          ignore smaller files; the default of 1 ignores empty files
    only_real_copies  not those that are only known from an imported list, and not what is probably the same file, reached in another
                      way. If no roots are named, these never count
    without_folders   copies in these folders (their ids) don't count
    also_discarded    also files whose content was discarded on purpose. Nobody has to have a backup of these

    Which files count as copies is described in coverage.py.
    """
    named_roots = [require_root(db, name) for name in other_roots]
    if named_roots and not only_real_copies:
        counted_roots = named_roots
        condition = ""
    else:
        lookalikes = find_lookalike_roots(db, root)
        counted_roots = [other for other in named_roots or list_roots(db) if other.name not in lookalikes]
        # Not entries of imported manifests, and not the same file, reached in another way: at least one of the copies must have another number
        # than the file. If they don't all have the same one, that is certain.
        condition = "AND (it.is_certain OR it.lowest_number != it.highest_number OR it.lowest_number IS NOT v.inode)"
    counted_ids = [other.id for other in counted_roots if other.id != root.id and not is_gone(other)]
    root_filter, root_params = named_list("counted", counted_ids)
    root_params["unreadable"] = json.dumps(list(unreadable_version_ids(db)))
    root_params["discarded"] = json.dumps([] if also_discarded else discarded_content_ids(db))
    root_params["not_in"] = json.dumps([*folders_in_bins(db, counted_roots), *without_folders])
    root_params["on_other_disks"] = json.dumps([other.id for other in counted_roots if condition and is_on_another_disk(other, root)])
    # First all copies of each content, once for each. Looking for a copy of each file takes hours if some contents exist ten thousand times.
    rows = db.execute(
        f"""
        WITH in_root AS MATERIALIZED (
            SELECT DISTINCT v.content_id FROM folder AS f CROSS JOIN file_version AS v ON v.folder_id = f.id AND v.removed_in_scan_id IS NULL
            WHERE f.root_id = :root_id
        ),
        copied AS MATERIALIZED (
            SELECT copy.content_id, MIN(copy.inode) AS lowest_number, MAX(copy.inode) AS highest_number,
                   MAX(copy.inode IS NULL OR copy_folder.root_id IN (SELECT value FROM json_each(:on_other_disks))) AS is_certain
            FROM in_root
            CROSS JOIN file_version AS copy        ON copy.content_id = in_root.content_id AND copy.removed_in_scan_id IS NULL
            CROSS JOIN folder       AS copy_folder ON copy_folder.id = copy.folder_id
            WHERE copy_folder.root_id IN ({root_filter})
              AND copy.id NOT IN (SELECT value FROM json_each(:unreadable))
              AND copy.folder_id NOT IN (SELECT value FROM json_each(:not_in))
              {"AND copy.mtime_ns IS NOT NULL" if condition else ""}
            GROUP BY copy.content_id
        )
        SELECT f.path AS folder, v.name, c.size
        FROM file_version AS v
        JOIN folder  AS f ON f.id = v.folder_id
        JOIN content AS c ON c.id = v.content_id
        WHERE f.root_id = :root_id
          AND v.removed_in_scan_id IS NULL
          AND (c.size IS NULL OR c.size >= :min_size)
          AND v.content_id NOT IN (SELECT value FROM json_each(:discarded))
          AND NOT EXISTS (SELECT 1 FROM copied AS it WHERE it.content_id = v.content_id {condition})
        ORDER BY c.size DESC, f.path, v.name
        """,
        {"root_id": root.id, "min_size": min_size, **root_params},
    )
    return [FileInfo(Location(root.name, root.path, join(row["folder"], row["name"])), row["size"]) for row in rows]


def files_with_doubtful_copy(db: sqlite3.Connection, root: Root, other_roots: Sequence[str], **stricter: Any) -> int:
    """How many files of `root` only have copies that don't count with these stricter arguments of `files_without_copy_in_other_roots`.

    Files that were discarded on purpose are counted, too: they need no copy, but if one of them has a doubtful one, no answer may be good
    without a word.
    """
    without = [files_without_copy_in_other_roots(db, root, other_roots, also_discarded=True, **options) for options in (stricter, {})]
    return len(without[0]) - len(without[1])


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
                     normally only contents of deleted and of damaged files are lost
    min_size         ignore smaller files; the default of 1 ignores empty files

    Contents of files that scans skip now are in the list, too, but marked (`may_be_skipped`). The same goes for those that were discarded on
    purpose (`is_discarded`).
    """
    rules_by_root = {root.name: ExcludeRules.from_text(root.excludes) for root in list_roots(db)}
    rows = db.execute(
        """
        WITH lost AS MATERIALIZED (  -- each content once: some exist ten thousand times
            SELECT gone.content_id FROM (SELECT DISTINCT content_id FROM file_version WHERE removed_in_scan_id IS NOT NULL) AS gone
            WHERE NOT EXISTS (
                SELECT 1 FROM file_version AS current
                WHERE current.content_id = gone.content_id AND current.removed_in_scan_id IS NULL AND current.mtime_ns IS NOT NULL
            )
        )
        SELECT v.id, v.content_id, c.sha256, c.size, r.name AS root_name, r.path AS root_folder,
               f.path AS folder, v.name, gone.started_at AS gone_since,
               -- changed, not deleted: a new version took its place in the same scan
               EXISTS (
                   SELECT 1 FROM file_version AS newer
                   WHERE newer.folder_id = v.folder_id AND newer.name = v.name
                     AND newer.added_in_scan_id = v.removed_in_scan_id
               ) AS changed,
               -- ... although nobody has saved it (see sha256_before_damage)
               EXISTS (
                   SELECT 1 FROM file_version AS newer JOIN content AS its ON its.id = newer.content_id
                   WHERE newer.folder_id = v.folder_id AND newer.name = v.name
                     AND newer.added_in_scan_id = v.removed_in_scan_id
                     AND newer.mtime_ns = v.mtime_ns AND its.size = c.size AND (gone.kind = 'verify' OR newer.inode IS v.inode)
               ) AS seems_damaged
        FROM file_version AS v
        JOIN folder  AS f    ON f.id = v.folder_id
        JOIN root    AS r    ON r.id = f.root_id
        JOIN content AS c    ON c.id = v.content_id
        JOIN scan    AS gone ON gone.id = v.removed_in_scan_id
        WHERE v.removed_in_scan_id IS NOT NULL
          AND (c.size IS NULL OR c.size >= :min_size)
          AND v.content_id IN lost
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
        # What a damaged file contained since then is no loss, but what it contained before.
        is_damaged = bool(row["seems_damaged"]) and sha256_before_damage(db, row["id"]) == row["sha256"]
        # Rows come most recent first: keep where the content was seen last. But if it is still missing in a damaged file, that matters more
        # than that somebody has changed another file, which had it, too.
        known = lost_by_content.get(row["content_id"])
        is_news = known is None or (is_damaged and known.how == CHANGED)
        if is_news and (not root_names or row["root_name"] in root_names):
            lost_by_content[row["content_id"]] = LostContent(
                sha256=row["sha256"],
                size=row["size"],
                last_location=Location(row["root_name"], Path(row["root_folder"]), path),
                gone_since=row["gone_since"],
                how=DAMAGED if is_damaged else CHANGED if row["changed"] else DELETED,
            )
    discarded = discarded_hashes(db)
    return [
        replace(lost, may_be_skipped=content_id in maybe_skipped_ids, is_discarded=lost.sha256 in discarded)
        for content_id, lost in lost_by_content.items()
        if include_changed or lost.how != CHANGED
    ]


def describe_losses(everything: Sequence[LostContent], include_changed: bool) -> tuple[list[LostContent], str, list[str]]:
    """What to show of everything that `find_lost_contents` has found with `include_changed`: the list, the answer in one sentence, and what isn't
    in the list, although it is gone, or may be."""
    discarded = sum(content.is_discarded for content in everything)
    everything = [content for content in everything if not content.is_discarded]
    lost = [content for content in everything if not content.may_be_skipped and (include_changed or content.how != CHANGED)]
    old_contents = sum(content.how == CHANGED for content in everything if not content.may_be_skipped)
    skipped = sum(content.may_be_skipped for content in everything)
    remarks = []
    if lost:
        damaged = sum(content.how == DAMAGED for content in lost)
        verdict = f"{plural(len(lost), 'content exists', 'contents exist')} nowhere anymore"
        verdict += f", {damaged:,} of them because of a damaged file." if damaged else "."
    elif old_contents and discarded:
        verdict = "Nothing is lost, apart from what somebody has changed, and what you have discarded on purpose."
    elif old_contents:
        verdict = "Nothing is lost, apart from what somebody has changed."
    elif discarded:
        verdict = "Nothing is lost, apart from what you have discarded on purpose."
    else:
        verdict = "Nothing is lost: everything that a scan has ever found still exists."
    if discarded:
        remarks.append(f"Not listed: {plural(discarded, 'content')} that you have discarded on purpose.")
    if old_contents and not include_changed:
        remarks.append(f"Not listed: {plural(old_contents, 'old content')} of files that were changed since.")
    if skipped:
        remarks.append(
            f"Not listed: {plural(skipped, 'content')} of files that scans skip now, because of the names a root skips. Whether they still "
            "exist is unknown."
        )
    return lost, verdict, remarks
