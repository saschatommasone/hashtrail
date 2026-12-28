"""Files and folders that exist, but that the last scan couldn't read.

The catalog doesn't know their content, so nothing can be said about them: for example,
a folder with an unreadable file in it must not be called "fully backed up".

Most of them are a problem, e.g. a failing disk. Files that are only in the cloud are not: they are
fine, but reading them would download them. So these two are counted and explained separately.
"""

import sqlite3
import sys
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from hashtrail.catalog.sql import within_folder
from hashtrail.paths import split
from hashtrail.units import plural

# The reason for a file that could be read, but isn't recorded (see FolderComparison.name_clashes).
SAME_NAME_REASON = "another one has the same name, only with umlauts written differently"

# How the reason begins for a file that isn't on the Mac, but only in iCloud, or in another cloud such as Dropbox.
ONLY_IN_CLOUD = "only in the cloud"
_ONLY_IN_CLOUD_FORMERLY = "only in iCloud"  # in catalogs and logs of older versions
ON_OTHER_MAC = "not on that Mac"  # how it ends for a file on another Mac, scanned over SSH (see remote/helper.py)


@dataclass(frozen=True)
class UnreadablePath:
    """A file or folder that the last scan could not read."""

    path: str  # relative to the root
    reason: str


def is_only_in_cloud(reason: str) -> bool:
    """True if this is the reason of a file that is only in the cloud."""
    return reason.startswith((ONLY_IN_CLOUD, _ONLY_IN_CLOUD_FORMERLY))


# --- for the user --------------------------------------------------------------------------


def describe_unreadable(problems: Sequence[UnreadablePath]) -> str:
    """How many files weren't read, and why, in one or two sentences."""
    in_cloud = sum(is_only_in_cloud(problem.reason) for problem in problems)
    others = len(problems) - in_cloud
    sentences = []
    if others:
        sentences.append(
            f"{plural(others, 'file or folder', 'files or folders')} could not be read, so what is in there is unknown."
        )
    if in_cloud:
        sentences.append(
            f"{plural(in_cloud, 'file is', 'files are')} only in the cloud, so {'it was' if in_cloud == 1 else 'they were'} "
            "not read."
        )
    return " ".join(sentences)


def problems_first(problems: Iterable[UnreadablePath]) -> list[UnreadablePath]:
    """Files that are only in the cloud come last: there can be thousands, which would hide the real problems."""
    return sorted(problems, key=lambda problem: is_only_in_cloud(problem.reason))


def hints_for(problems: Iterable[UnreadablePath]) -> list[str]:
    """What the user can do so that the next scan reads these files: a sentence or two for each kind of problem."""
    reasons = {problem.reason for problem in problems}
    hints = []
    if sys.platform == "darwin" and "Operation not permitted" in reasons:
        hints.append(
            "macOS protects some of these files. To allow reading them, add the program you run hashtrail with (e.g. "
            "Terminal) in System Settings > Privacy & Security > Full Disk Access."
        )
    in_cloud = {reason for reason in reasons if is_only_in_cloud(reason)}
    if in_cloud:
        hint = (
            "Files that are only in the cloud are not read, because that would download them. To include them, "
            "download them first (right-click them in the Finder), then scan again."
        )
        if any(not reason.endswith(ON_OTHER_MAC) for reason in in_cloud):  # it is only possible on this one
            hint += (
                " Or let a scan do that: hashtrail scan FOLDER --download, or in the window: More > “Download from the cloud and "
                "scan…”."
            )
        hints.append(hint)
    return hints


# --- in the catalog ------------------------------------------------------------------------


def list_unreadable(db: sqlite3.Connection, root_id: int, folder: str = "") -> list[UnreadablePath]:
    """What couldn't be read in a folder of the root, or below it. Includes unreadable folders
    that contain `folder`."""
    rows = db.execute(
        f"""
        SELECT path, reason FROM unreadable
        WHERE root_id = :root_id
          AND ({within_folder("path")} OR substr(:folder, 1, length(path) + 1) = path || '/')
        ORDER BY path
        """,
        {"root_id": root_id, "folder": folder},
    )
    return [UnreadablePath(row["path"], row["reason"]) for row in rows]


def count_unreadable(db: sqlite3.Connection) -> dict[int, dict[str, int]]:
    """For every root (its id): how many files are "only_in_cloud", and how many are "unreadable" for another reason."""
    counts: dict[int, dict[str, int]] = defaultdict(lambda: {"only_in_cloud": 0, "unreadable": 0})
    rows = db.execute("SELECT root_id, reason, COUNT(*) AS count FROM unreadable GROUP BY root_id, reason")
    for row in rows:
        kind = "only_in_cloud" if is_only_in_cloud(row["reason"]) else "unreadable"
        counts[row["root_id"]][kind] += row["count"]
    return counts


def known_but_unreadable(db: sqlite3.Connection, root_id: int) -> set[int]:
    """The current versions of a root (their ids) that the last scan couldn't read anymore, without those in the cloud."""
    reasons = db.execute("SELECT DISTINCT reason FROM unreadable WHERE root_id = ?", (root_id,)).fetchall()
    return {id for (reason,) in reasons if not is_only_in_cloud(reason) for id in _versions_at(db, "root_id = ? AND reason = ?", root_id, reason)}


def unreadable_version_ids(db: sqlite3.Connection) -> set[int]:
    """The current file versions (their ids) that the last scan of their root couldn't read anymore.

    The catalog knows their content from an earlier scan. But whether it can still be read, or is
    there at all, is unknown: nobody should rely on such a file as a copy.
    """
    return _versions_at(db, "reason != ?", SAME_NAME_REASON)


def _versions_at(db: sqlite3.Connection, condition: str, *params: object) -> set[int]:
    """The current file versions in the places (files, or whole folders) that a condition for the table `unreadable` finds."""
    version_ids = set()
    problems = db.execute(f"SELECT root_id, path FROM unreadable WHERE {condition}", params).fetchall()
    for root_id, path in problems:
        folder, name = split(path)
        rows = db.execute(
            """
            SELECT v.id FROM folder AS f JOIN file_version AS v ON v.folder_id = f.id
             WHERE f.root_id = :root_id AND f.path = :folder AND v.name = :name AND v.removed_in_scan_id IS NULL
            UNION ALL  -- or it is a folder: then this is about every file in it ("0" comes right after "/")
            SELECT v.id FROM folder AS f JOIN file_version AS v ON v.folder_id = f.id
             WHERE f.root_id = :root_id AND f.path = :path AND v.removed_in_scan_id IS NULL
            UNION ALL
            SELECT v.id FROM folder AS f JOIN file_version AS v ON v.folder_id = f.id
             WHERE f.root_id = :root_id AND f.path > :path || '/' AND f.path < :path || '0'
               AND v.removed_in_scan_id IS NULL
            """,
            {"root_id": root_id, "path": path, "folder": folder, "name": name},
        )
        version_ids.update(row[0] for row in rows)
    return version_ids


def record_unreadable(
    db: sqlite3.Connection, root_id: int, subtree: str, problems: Iterable[UnreadablePath], complete: bool
) -> None:
    """Remember what a scan of `subtree` couldn't read.

    A `complete` scan replaces what was known about the subtree; a scan that was stopped
    early only adds to it.
    """
    if complete:
        db.execute(
            f"DELETE FROM unreadable WHERE root_id = :root_id AND {within_folder('path')}",
            {"root_id": root_id, "folder": subtree},
        )
    db.executemany(
        "INSERT OR REPLACE INTO unreadable (root_id, path, reason) VALUES (?, ?, ?)",
        ((root_id, problem.path, problem.reason) for problem in problems),
    )
