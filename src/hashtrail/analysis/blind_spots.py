"""What the catalog can't know.

The backup checks rely on the catalog. But there may be files that no scan has seen, and files in
the catalog that are gone by now. Then an answer such as "every file has a backup" isn't the whole
truth, and the user has to know why. Every doubt is a sentence for the user.
"""

import json
import sqlite3
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta, timezone

from hashtrail.analysis.backup_checks import files_with_doubtful_copy, files_without_copy_in_other_roots, folders_in_bins
from hashtrail.analysis.locations import Location
from hashtrail.analysis.synced_folders import is_link_to_document
from hashtrail.catalog.database import about_one_moment
from hashtrail.catalog.discards import discarded_content_ids
from hashtrail.catalog.files import count_current_files
from hashtrail.catalog.lookalikes import find_lookalike_pairs
from hashtrail.catalog.roots import Root, first_roots_on_same_disks, is_gone, list_roots, require_root
from hashtrail.catalog.scans import complete_scans, last_scan_of, last_scan_of_whole_root, last_scans_of_parts, unfinished_parts
from hashtrail.catalog.unreadable import is_only_in_cloud, list_unreadable, unreadable_version_ids
from hashtrail.paths import join, location
from hashtrail.scan.excludes import ExcludeRules
from hashtrail.timestamps import format_day, to_utc_text
from hashtrail.units import plural

LONG_AGO = timedelta(days=90)  # what the last scan of a root has found says little about today then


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
        _links_to_documents(db, root),
        _doubtful_copies_in_named_roots(db, root, other_roots),
        _not_scanned_for_long(db, [root]),
        _copies_not_seen_for_long(db, root, others, other_roots),
        _discarded_files(db, root, other_roots),
    )


@about_one_moment
def doubts_about_losses(db: sqlite3.Connection, root_names: Sequence[str] = ()) -> list[str]:
    """Why the answer of `find_lost_contents` (with the same arguments) may be too good."""
    # A file that is gone can still be listed in any root. Then its content doesn't seem to be lost.
    roots = list_roots(db)
    old = _folders_not_scanned_for_long(db, roots)
    old_folders, bins = [folder_id for _, folder_ids in old.values() for folder_id in folder_ids], folders_in_bins(db, roots)
    in_bins = "in a recycle bin, a snapshot or a cache, and can be gone tomorrow"
    not_seen = f"where no scan has looked for a long time, so nobody knows whether they are still there: {_names_and_days(old)}"
    return doubts_about_places(db) + _existing(
        _contents_not_readable_anymore(db, root_names),
        _contents_only_left_in(db, bins, in_bins, root_names),
        _contents_only_left_in(db, old_folders, not_seen, root_names, or_in=bins),
        _contents_only_in_lists(db, root_names),
    )


@about_one_moment
def doubts_about_copies(db: sqlite3.Connection, root_names: Sequence[str] = ()) -> list[str]:
    """Why files in these roots (or in all roots) that seem to exist more than once may be the same ones, or not be there anymore."""
    return doubts_about_same_folders(db, root_names) + doubts_about_places(db, root_names) + doubts_about_old_scans(db, root_names)


def doubt_about_age(db: sqlite3.Connection, root: Root, folder: str) -> str:
    """If no scan has looked at all of this folder for a long time: when the last one did."""
    last_scan = None if root.is_imported else last_scan_of(folder, complete_scans(db, root.id))
    if last_scan is None or not is_long_ago(last_scan.started_at):
        return ""
    return f"{location(root.name, folder)} was last scanned on {format_day(last_scan.started_at)}. Nobody knows what is new, changed or gone there."


@about_one_moment
def doubts_about_old_scans(db: sqlite3.Connection, root_names: Sequence[str] = ()) -> list[str]:
    """Where no scan has looked for a long time, in these roots (or in all roots). What the catalog says about that isn't about today."""
    return _existing(_not_scanned_for_long(db, [require_root(db, name) for name in root_names] or list_roots(db)))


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
    return _existing(_unfinished_scans(db, roots), _gone_roots(db, roots)) + _files_moved_to_other_roots(db, roots)


@about_one_moment
def doubts_about_whole_folders(db: sqlite3.Connection, root_names: Sequence[str] = ()) -> list[str]:
    """Why it may not be true that all of a folder in these roots (or in all roots) is also somewhere else."""
    return doubts_about_copies(db, root_names) + doubts_about_unknown_files(db, root_names)


@about_one_moment
def doubts_about_unknown_files(db: sqlite3.Connection, root_names: Sequence[str] = (), also_in_cloud: bool = True) -> list[str]:
    """What is in these roots (or in all roots), but not in the catalog. Whatever is said about all files of a folder isn't about that."""
    roots = [require_root(db, name) for name in root_names] or list_roots(db)
    problems = [(root, problem) for root in roots for problem in list_unreadable(db, root.id)]
    not_read = [(root, problem) for root, problem in problems if not is_only_in_cloud(problem.reason)]
    in_cloud = [(root, problem) for root, problem in problems if is_only_in_cloud(problem.reason)] if also_in_cloud else []
    skipped = [f"{root.name}: {', '.join(patterns)}" for root in roots if (patterns := skipped_patterns(db, root))]
    doubts = []
    if not_read:
        root, first = not_read[0]
        doubts.append(
            f"{plural(len(not_read), 'file or folder', 'files or folders')} of {_names_of(root for root, _ in not_read)} could not be "
            "read, so nobody "
            f"knows what is in {'it' if len(not_read) == 1 else 'them'}, e.g. {location(root.name, first.path)} ({first.reason})."
        )
    if in_cloud:
        doubts.append(
            f"{plural(len(in_cloud), 'file')} of {_names_of(root for root, _ in in_cloud)} {'is' if len(in_cloud) == 1 else 'are'} only in "
            "the cloud, so "
            f"{'it was' if len(in_cloud) == 1 else 'they were'} not read."
        )
    if skipped:
        doubts.append(f"Scans skip the names that you have chosen ({'; '.join(skipped)}), so nobody knows whether there are such files.")
    return doubts


def _names_of(roots: Iterable[Root]) -> str:
    return ", ".join(dict.fromkeys(root.name for root in roots))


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


def _files_moved_to_other_roots(db: sqlite3.Connection, roots: Sequence[Root]) -> list[str]:
    """A sentence for each pair of roots on the same disk, if files of the first one were found in the second one after its last scan.

    The scan of one root records nothing about another one. So both list these files, although they exist only once.
    """
    last_scans = []  # (root id, a root that stands for its disk, id of its last complete scan)
    for root_id, disk in first_roots_on_same_disks(db).items():
        last_scan = last_scan_of_whole_root(db, root_id, only_complete=True)
        last_scans.append((root_id, disk, last_scan["id"] if last_scan else 0))
    if len({disk for _, disk, _ in last_scans}) == len(last_scans):  # each root is on a disk of its own
        return []
    rows = db.execute(
        f"""
        WITH last_scan (root_id, disk, scan_id) AS (VALUES {", ".join(map(str, last_scans))})
        SELECT root.id AS root_id, root.name AS root_name, other_root.name AS other_name, COUNT(*) AS files,
               MIN(folder.path || '/' || file.name) AS example
        -- First what was found since the first of these scans: that is little, usually.
        FROM file_version AS other
        CROSS JOIN folder       AS other_folder ON other_folder.id = other.folder_id
        CROSS JOIN last_scan    AS other_last   ON other_last.root_id = other_folder.root_id
        CROSS JOIN file_version AS file         ON file.inode = other.inode
        CROSS JOIN folder                       ON folder.id = file.folder_id
        CROSS JOIN last_scan                    ON last_scan.root_id = folder.root_id
        CROSS JOIN root                         ON root.id = folder.root_id
        CROSS JOIN root         AS other_root   ON other_root.id = other_folder.root_id
        WHERE other.removed_in_scan_id IS NULL AND other.links = 1  -- else, it can have both names
          AND other.added_in_scan_id > (SELECT MIN(scan_id) FROM last_scan)
          AND file.removed_in_scan_id IS NULL AND file.content_id = other.content_id AND file.mtime_ns = other.mtime_ns
          AND root.id != other_root.id AND last_scan.disk = other_last.disk AND other.added_in_scan_id > last_scan.scan_id
        GROUP BY root.id, other_root.id
        ORDER BY root.name, other_root.name
        """
    )
    asked_for = {root.id for root in roots}
    return [
        f"{plural(row['files'], 'file')} of {row['root_name']} {'was' if row['files'] == 1 else 'were'} probably moved to {row['other_name']} after "
        f"{row['root_name']} was scanned the last time. Both list {'it, but it exists' if row['files'] == 1 else 'them, but they exist'} only "
        f"once, e.g. {location(row['root_name'], row['example'].lstrip('/'))}. Scan {row['root_name']} again."
        for row in rows
        if row["root_id"] in asked_for
    ]


def _doubtful_copies_in_named_roots(db: sqlite3.Connection, root: Root, other_roots: Sequence[str]) -> str:
    """If the user names roots, everything in them counts, because hashtrail can be wrong. But then the user has to know."""
    if not other_roots:
        return ""
    count = files_with_doubtful_copy(db, root, other_roots, only_real_copies=True)
    if not count:
        return ""
    names, one = ", ".join(require_root(db, name).name for name in other_roots), count == 1
    return (
        f"{plural(count, 'file')} of {root.name} only {'counts' if one else 'count'} as backed up because you have named {names}. What is there is "
        f"probably no real {'copy' if one else 'copies'}: the same {'file' if one else 'files'}, reached in another way, or only listed in an "
        f"imported list. Then {'it has' if one else 'they have'} no backup!"
    )


def _folders_not_scanned_for_long(db: sqlite3.Connection, roots: Iterable[Root]) -> dict[Root, tuple[str, list[int]]]:
    """{root: (when these folders were last scanned, their ids)}, only for roots that have such folders.

    Some people never scan all of a big root again, but only the folders that they use. So each folder counts for itself.
    """
    old = {}
    for root in roots:
        scans = [] if root.is_imported else last_scans_of_parts(complete_scans(db, root.id))
        if not scans or any(scan.subtree == "" and not is_long_ago(scan.started_at) for scan in scans):
            continue
        folders = db.execute("SELECT id, path FROM folder WHERE root_id = ?", (root.id,))
        last_scans = {
            folder_id: scan.started_at for folder_id, path in folders if (scan := last_scan_of(path, scans)) and is_long_ago(scan.started_at)
        }
        if last_scans:
            old[root] = (min(last_scans.values()), list(last_scans))
    return old


def is_long_ago(moment: str) -> bool:
    """`moment` is a time in the catalog."""
    return moment < to_utc_text(datetime.now(timezone.utc) - LONG_AGO)


def _names_and_days(old: dict[Root, tuple[str, list[int]]]) -> str:
    return ", ".join(f"{root.name} (last scan {format_day(moment)})" for root, (moment, _) in old.items())


def _not_scanned_for_long(db: sqlite3.Connection, roots: Sequence[Root]) -> str:
    old = _folders_not_scanned_for_long(db, roots)
    if not old:
        return ""
    return f"No scan has looked at all of this for a long time: {_names_and_days(old)}. Nobody knows what is new, changed or gone there."


def _copies_not_seen_for_long(db: sqlite3.Connection, root: Root, other_roots: Sequence[Root], names: Sequence[str]) -> str:
    """Files with copies only where no scan has looked for a long time. `names` are the roots that the user has named."""
    old = _folders_not_scanned_for_long(db, (other for other in other_roots if other != root))
    folders = [folder_id for _, folder_ids in old.values() for folder_id in folder_ids]
    if not folders:
        return ""
    count = files_with_doubtful_copy(db, root, names, without_folders=folders)
    if not count:
        return ""
    return (
        f"{plural(count, 'file')} of {root.name} only {'has a copy' if count == 1 else 'have copies'} where no scan has looked for a long time: "
        f"{_names_and_days(old)}. Nobody knows whether {'it is' if count == 1 else 'they are'} still there."
    )


def _links_to_documents(db: sqlite3.Connection, root: Root) -> str:
    """A copy of such a link is no backup of the document."""
    rows = db.execute(
        """
        SELECT f.path, v.name FROM file_version AS v JOIN folder AS f ON f.id = v.folder_id
        WHERE f.root_id = ? AND v.removed_in_scan_id IS NULL AND (v.name LIKE '%.g__%' OR v.name LIKE '%.paper')
        """,
        (root.id,),
    )
    links = [place for folder, name in rows if is_link_to_document(place := Location(root.name, root.path, join(folder, name)))]
    if not links:
        return ""
    return (
        f"{plural(len(links), 'file')} of {root.name} "
        f"{'is only a link to a document that is' if len(links) == 1 else 'are only links to documents that are'} online, e.g. "
        f"{links[0].label}. A copy of such a file is no backup of the document. To have one, export it, e.g. as a PDF."
    )


def _discarded_files(db: sqlite3.Connection, root: Root, other_roots: Sequence[str]) -> str:
    """Files without a backup that aren't in the list, because the user has said that nobody needs them."""
    if not discarded_content_ids(db):
        return ""
    listed = len(files_without_copy_in_other_roots(db, root, other_roots))
    count = len(files_without_copy_in_other_roots(db, root, other_roots, also_discarded=True)) - listed
    if not count:
        return ""
    return (
        f"{plural(count, 'file')} of {root.name} {'has' if count == 1 else 'have'} no backup, but {'isn’t' if count == 1 else 'aren’t'} "
        f"listed: you have discarded {'it' if count == 1 else 'them'} on purpose."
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


def _files_in(root_names: Sequence[str], rows: Iterable[sqlite3.Row]) -> list[Location]:
    """The files in these roots (in all roots if empty)."""
    return [
        Location(row["root_name"], row["root_folder"], join(row["folder"], row["name"]))
        for row in rows
        if not root_names or row["root_name"] in root_names
    ]


def _contents_not_readable_anymore(db: sqlite3.Connection, root_names: Sequence[str]) -> str:
    """Files that were read once, but not by the last scan, and that are the only ones with their content."""
    rows = db.execute(
        """
        WITH unreadable AS MATERIALIZED (SELECT value AS version_id FROM json_each(:unreadable)),
        only_there AS MATERIALIZED (  -- each content once: some exist ten thousand times
            SELECT it.content_id FROM (SELECT DISTINCT content_id FROM file_version WHERE id IN unreadable) AS it
            WHERE NOT EXISTS (
                SELECT 1 FROM file_version AS other
                WHERE other.content_id = it.content_id AND other.removed_in_scan_id IS NULL AND other.mtime_ns IS NOT NULL
                  AND other.id NOT IN unreadable
            )
        )
        SELECT r.name AS root_name, r.path AS root_folder, f.path AS folder, v.name
        FROM file_version AS v
        JOIN folder  AS f ON f.id = v.folder_id
        JOIN root    AS r ON r.id = f.root_id
        JOIN content AS c ON c.id = v.content_id
        WHERE v.id IN unreadable AND v.content_id IN only_there AND c.size > 0
        ORDER BY r.name, f.path, v.name
        """,
        {"unreadable": json.dumps(list(unreadable_version_ids(db)))},
    )
    files = _files_in(root_names, rows)
    if not files:
        return ""
    return (
        f"{plural(len(files), 'file')} can't be read anymore, and no other file with the same content is known. "
        f"Whether it still exists is unknown, e.g. {files[0].label}."
    )


def _contents_only_in_lists(db: sqlite3.Connection, root_names: Sequence[str]) -> str:
    """Contents of imported lists that no scan has found on any disk. They existed once, so they can be lost, but nobody has seen them go.

    Not those that a scan has found gone, because these are in the answer itself.
    """
    rows = db.execute(
        """
        SELECT r.name AS root_name, r.path AS root_folder, f.path AS folder, v.name, MIN(v.id)
        FROM file_version AS v
        JOIN folder  AS f ON f.id = v.folder_id
        JOIN root    AS r ON r.id = f.root_id
        JOIN content AS c ON c.id = v.content_id
        WHERE v.removed_in_scan_id IS NULL AND v.mtime_ns IS NULL AND c.size IS NOT 0
          AND (:all_roots OR r.name IN (SELECT value FROM json_each(:root_names)))
          AND v.content_id NOT IN (SELECT value FROM json_each(:discarded))
          AND v.content_id NOT IN (SELECT content_id FROM file_version WHERE removed_in_scan_id IS NULL AND mtime_ns IS NOT NULL)
          AND v.content_id NOT IN (
              SELECT gone.content_id
              FROM file_version AS gone
              JOIN folder AS its_folder ON its_folder.id = gone.folder_id
              JOIN root   AS its_root   ON its_root.id = its_folder.root_id
              WHERE gone.removed_in_scan_id IS NOT NULL AND (:all_roots OR its_root.name IN (SELECT value FROM json_each(:root_names)))
          )
        GROUP BY v.content_id
        ORDER BY r.name, f.path, v.name
        """,
        {"all_roots": not root_names, "root_names": json.dumps(list(root_names)), "discarded": json.dumps(discarded_content_ids(db))},
    )
    files = [Location(row["root_name"], row["root_folder"], join(row["folder"], row["name"])) for row in rows]
    if not files:
        return ""
    names = dict.fromkeys(file.root_name for file in files)
    return (
        f"{plural(len(files), 'content')} {'is' if len(files) == 1 else 'are'} only known from imported lists. No scan has found "
        f"{'it' if len(files) == 1 else 'them'} on a disk, "
        f"so nobody knows whether {'it still exists' if len(files) == 1 else 'they still exist'}, e.g. {files[0].label}. “Files without backup” "
        f"(hashtrail unique) lists what is only in {', '.join(names)}."
    )


def _contents_only_left_in(
    db: sqlite3.Connection, folder_ids: Sequence[int], where: str, root_names: Sequence[str], or_in: Sequence[int] = ()
) -> str:
    """Contents that were somewhere else before, or are there, but can't be read anymore, and are only left in these folders.

    `where`: what that means. `or_in`: folders that are no better.
    """
    if not folder_ids:
        return ""
    rows = db.execute(
        """
        WITH there AS MATERIALIZED (SELECT value AS folder_id FROM json_each(:folder_ids)),
        no_better AS MATERIALIZED (SELECT value AS folder_id FROM json_each(:no_better)),
        unreadable AS MATERIALIZED (SELECT value AS version_id FROM json_each(:unreadable)),
        left_there AS MATERIALIZED (
            SELECT DISTINCT v.content_id FROM file_version AS v JOIN content AS c ON c.id = v.content_id
            WHERE v.folder_id IN there AND v.removed_in_scan_id IS NULL AND v.mtime_ns IS NOT NULL AND c.size > 0 AND v.id NOT IN unreadable
        )
        SELECT r.name AS root_name, r.path AS root_folder, f.path AS folder, v.name, MAX(COALESCE(v.removed_in_scan_id, 1e18))
        FROM left_there
        JOIN file_version AS v ON v.content_id = left_there.content_id AND v.folder_id NOT IN no_better
             AND (v.removed_in_scan_id IS NOT NULL OR v.id IN unreadable)
        JOIN folder       AS f ON f.id = v.folder_id
        JOIN root         AS r ON r.id = f.root_id
        WHERE NOT EXISTS (
            SELECT 1 FROM file_version AS other
            WHERE other.content_id = left_there.content_id AND other.removed_in_scan_id IS NULL AND other.mtime_ns IS NOT NULL
              AND other.folder_id NOT IN no_better AND other.id NOT IN unreadable
        )
        GROUP BY left_there.content_id
        ORDER BY r.name, f.path, v.name
        """,
        {
            "folder_ids": json.dumps(folder_ids),
            "no_better": json.dumps([*folder_ids, *or_in]),
            "unreadable": json.dumps(list(unreadable_version_ids(db))),
        },
    )
    files = _files_in(root_names, rows)
    if not files:
        return ""
    return f"{plural(len(files), 'content')} {'is' if len(files) == 1 else 'are'} only left {where}, e.g. {files[0].label}."
