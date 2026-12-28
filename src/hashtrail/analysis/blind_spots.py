"""What the catalog can't know.

The backup checks rely on the catalog. But there may be files that no scan has seen, and files in
the catalog that are gone by now. Then an answer such as "every file has a backup" isn't the whole
truth, and the user has to know why. Every doubt is a sentence for the user.
"""

import json
import sqlite3
from collections.abc import Sequence

from hashtrail.analysis.locations import Location
from hashtrail.catalog.database import about_one_moment
from hashtrail.catalog.files import count_current_files
from hashtrail.catalog.lookalikes import find_lookalike_pairs
from hashtrail.catalog.roots import Root, is_gone, list_roots, require_root
from hashtrail.catalog.scans import complete_scans, last_scan_of, unfinished_parts
from hashtrail.catalog.unreadable import list_unreadable, unreadable_version_ids
from hashtrail.paths import join
from hashtrail.scan.excludes import ExcludeRules
from hashtrail.units import plural


@about_one_moment
def doubts_about_backups(db: sqlite3.Connection, root: Root, other_roots: Sequence[str] = ()) -> list[str]:
    """Why the answer of `files_without_copy_in_other_roots` (with the same arguments) may be too good."""
    others = [require_root(db, name) for name in other_roots] or list_roots(db)
    # The root itself can have files that aren't in the catalog. The others can list copies that are gone.
    return _existing(
        _unfinished_scans(db, [root, *others]),
        _gone_roots(db, [root, *others]),
        _files_never_read(db, root),
        _skipped_files(db, root),
    )


@about_one_moment
def doubts_about_losses(db: sqlite3.Connection, root_names: Sequence[str] = ()) -> list[str]:
    """Why the answer of `find_lost_contents` (with the same arguments) may be too good."""
    # A file that is gone can still be listed in any root. Then its content doesn't seem to be lost.
    return doubts_about_places(db) + _existing(_contents_not_readable_anymore(db, root_names))


@about_one_moment
def doubts_about_copies(db: sqlite3.Connection, root_names: Sequence[str] = ()) -> list[str]:
    """Why files in these roots (or in all roots) that seem to exist more than once may be the same ones, or not be there anymore."""
    return doubts_about_same_folders(db, root_names) + doubts_about_places(db, root_names)


def doubts_about_same_folders(db: sqlite3.Connection, root_names: Sequence[str] = ()) -> list[str]:
    """Which of these roots (or of all roots) are probably one and the same folder."""
    return [
        f"{one} and {other} look like the same folder, reached in two ways. Then their files are not copies of each other: if you delete "
        "one, both are gone! Remove one of the two roots from the catalog. (If it is a cloned disk, connect both of them.)"
        for one, other in find_lookalike_pairs(db, root_names)
    ]


@about_one_moment
def doubts_about_places(db: sqlite3.Connection, root_names: Sequence[str] = ()) -> list[str]:
    """Why files that the catalog lists in these roots (or in all roots) may not be there anymore."""
    roots = [require_root(db, name) for name in root_names] or list_roots(db)
    return _existing(_unfinished_scans(db, roots), _gone_roots(db, roots))


def skipped_patterns(db: sqlite3.Connection, root: Root, folder: str = "") -> tuple[str, ...]:
    """The user's own patterns of names that scans of the folder skip: such files aren't in the catalog.

    The patterns can have been changed since the last scan. These are the ones it used, and the current ones.
    """
    last_scan = last_scan_of(folder, complete_scans(db, root.id))
    patterns_then = last_scan.own_patterns if last_scan else ()
    patterns_now = ExcludeRules.from_text(root.excludes).own_patterns
    return tuple(dict.fromkeys(patterns_then + patterns_now))  # without repetitions


# --- the single reasons: a sentence each, or "" -------------------------------------------------


def _existing(*doubts: str) -> list[str]:
    return [doubt for doubt in doubts if doubt]


def _unfinished_scans(db: sqlite3.Connection, roots: Sequence[Root]) -> str:
    parts = [Location(root.name, root.path, part) for root in roots for part in unfinished_parts(db, root.id)]
    if not parts:
        return ""
    labels = ", ".join(dict.fromkeys(part.label for part in parts))
    return (
        f"The last scan of {labels} isn't complete: it was stopped or refused, or is still running. So there may be "
        "files that aren't in the catalog, and files in the catalog that are gone."
    )


def _gone_roots(db: sqlite3.Connection, roots: Sequence[Root]) -> str:
    """Folders of whole roots that were deleted or moved: the catalog still lists their files."""
    gone = [root.name for root in roots if is_gone(root) and count_current_files(db, root.id) > 0]
    names = list(dict.fromkeys(gone))  # without repetitions
    if not names:
        return ""
    return (
        f"The {'folder' if len(names) == 1 else 'folders'} of {', '.join(names)} can't be found anymore, but the "
        "catalog doesn't know yet that the files are gone. Scan again to record that."
    )


def _files_never_read(db: sqlite3.Connection, root: Root) -> str:
    unreadable = list_unreadable(db, root.id)
    if not unreadable:
        return ""
    return (
        f"{plural(len(unreadable), 'file or folder', 'files or folders')} of {root.name} could not be read, so "
        f"whether they have a backup is unknown, e.g. {unreadable[0].path} ({unreadable[0].reason})."
    )


def _skipped_files(db: sqlite3.Connection, root: Root) -> str:
    patterns = skipped_patterns(db, root)
    if not patterns:
        return ""
    return f"Scans of {root.name} skip {', '.join(patterns)}, so whether such files have a backup is unknown."


def _contents_not_readable_anymore(db: sqlite3.Connection, root_names: Sequence[str]) -> str:
    """Files that were read once, but not by the last scan, and that are the only ones with their content."""
    rows = db.execute(
        """
        SELECT r.name AS root_name, r.path AS root_folder, f.path AS folder, v.name
        FROM file_version AS v
        JOIN folder  AS f ON f.id = v.folder_id
        JOIN root    AS r ON r.id = f.root_id
        JOIN content AS c ON c.id = v.content_id
        WHERE v.id IN (SELECT value FROM json_each(:unreadable))
          AND c.size > 0
          AND NOT EXISTS (
              SELECT 1 FROM file_version AS other
              WHERE other.content_id = v.content_id AND other.removed_in_scan_id IS NULL
                AND other.mtime_ns IS NOT NULL
                AND other.id NOT IN (SELECT value FROM json_each(:unreadable))
          )
        ORDER BY r.name, f.path, v.name
        """,
        {"unreadable": json.dumps(list(unreadable_version_ids(db)))},
    )
    files = [
        Location(row["root_name"], row["root_folder"], join(row["folder"], row["name"]))
        for row in rows
        if not root_names or row["root_name"] in root_names
    ]
    if not files:
        return ""
    return (
        f"{plural(len(files), 'file')} can't be read anymore, and no other file with the same content is known. "
        f"Whether it still exists is unknown, e.g. {files[0].label}."
    )
