"""Folders, contents and file versions: the queries a scan needs.

Reminder (see schema.py): a file version is current while `removed_in_scan_id IS NULL`.
"""

import sqlite3
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import NamedTuple

from hashtrail.catalog.sql import within_folder
from hashtrail.paths import join


@dataclass(frozen=True)
class CatalogFile:
    """The current version of a file, as recorded in the catalog."""

    version_id: int
    name: str
    content_id: int
    sha256: bytes
    size: int | None
    mtime_ns: int | None
    inode: int | None
    links: int | None  # number of names (hard links) of the file on disk
    added_in_scan_id: int = 0  # the scan that has found it there first. It has read it, too, except if the file was only moved


# --- folders -----------------------------------------------------------------------------


def find_folder_id(db: sqlite3.Connection, root_id: int, path: str) -> int | None:
    row = db.execute(
        "SELECT id FROM folder WHERE root_id = ? AND path = ?", (root_id, path)
    ).fetchone()
    return row["id"] if row else None


def get_or_create_folder_id(db: sqlite3.Connection, root_id: int, path: str) -> int:
    folder_id = find_folder_id(db, root_id, path)
    if folder_id is None:
        folder_id = db.execute(
            "INSERT INTO folder (root_id, path) VALUES (?, ?)", (root_id, path)
        ).lastrowid
    return folder_id


def current_files_in_folder(db: sqlite3.Connection, folder_id: int) -> dict[str, CatalogFile]:
    """The current files directly in a folder, by name."""
    rows = db.execute(
        """
        SELECT v.id, v.name, v.content_id, c.sha256, c.size, v.mtime_ns, v.inode, v.links, v.added_in_scan_id
        FROM file_version AS v
        JOIN content AS c ON c.id = v.content_id
        WHERE v.folder_id = ? AND v.removed_in_scan_id IS NULL
        """,
        (folder_id,),
    )
    return {row["name"]: _catalog_file(row) for row in rows}


def current_files_by_folder(
    db: sqlite3.Connection, root_id: int, folder: str
) -> dict[str, dict[str, CatalogFile]]:
    """{folder path: {name: file}} for `folder` and all folders below it that have files."""
    rows = db.execute(
        f"""
        SELECT f.path AS folder, v.id, v.name, v.content_id, c.sha256, c.size, v.mtime_ns, v.inode, v.links, v.added_in_scan_id
        FROM file_version AS v
        JOIN folder  AS f ON f.id = v.folder_id
        JOIN content AS c ON c.id = v.content_id
        WHERE f.root_id = :root_id AND v.removed_in_scan_id IS NULL AND {within_folder("f.path")}
        ORDER BY f.path, v.name
        """,
        {"root_id": root_id, "folder": folder},
    )
    files: dict[str, dict[str, CatalogFile]] = defaultdict(dict)
    for row in rows:
        files[row["folder"]][row["name"]] = _catalog_file(row)
    return dict(files)


def _catalog_file(row: sqlite3.Row) -> CatalogFile:
    return CatalogFile(
        version_id=row["id"],
        name=row["name"],
        content_id=row["content_id"],
        sha256=row["sha256"],
        size=row["size"],
        mtime_ns=row["mtime_ns"],
        inode=row["inode"],
        links=row["links"],
        added_in_scan_id=row["added_in_scan_id"],
    )


def current_file_count_by_folder(db: sqlite3.Connection, root_id: int) -> dict[str, int]:
    """Number of current files per folder path, for all folders of a root that have any."""
    rows = db.execute(
        """
        SELECT f.path, COUNT(*) AS files
        FROM file_version AS v
        JOIN folder AS f ON f.id = v.folder_id
        WHERE f.root_id = ? AND v.removed_in_scan_id IS NULL
        GROUP BY f.id
        """,
        (root_id,),
    )
    return {row["path"]: row["files"] for row in rows}


def count_current_files(db: sqlite3.Connection, root_id: int, folder: str = "") -> int:
    """Number of current files in a folder of the root and in all folders below it."""
    row = db.execute(
        f"""
        SELECT COUNT(*) FROM file_version AS v JOIN folder AS f ON f.id = v.folder_id
        WHERE f.root_id = :root_id AND v.removed_in_scan_id IS NULL AND {within_folder("f.path")}
        """,
        {"root_id": root_id, "folder": folder},
    ).fetchone()
    return row[0]


def current_version_ids_in_folder(db: sqlite3.Connection, root_id: int, path: str) -> list[int]:
    rows = db.execute(
        """
        SELECT v.id
        FROM file_version AS v
        JOIN folder AS f ON f.id = v.folder_id
        WHERE f.root_id = ? AND f.path = ? AND v.removed_in_scan_id IS NULL
        """,
        (root_id, path),
    )
    return [row["id"] for row in rows]


# --- contents ----------------------------------------------------------------------------


def get_or_create_content_id(db: sqlite3.Connection, sha256: bytes, size: int | None) -> int:
    """Id of the content with this hash. Each distinct content is stored only once."""
    row = db.execute("SELECT id, size FROM content WHERE sha256 = ?", (sha256,)).fetchone()
    if row is None:
        return db.execute(
            "INSERT INTO content (sha256, size) VALUES (?, ?)", (sha256, size)
        ).lastrowid
    if row["size"] is None and size is not None:
        # First time we learn the size, e.g. a scan finds a file known from an import.
        db.execute("UPDATE content SET size = ? WHERE id = ?", (size, row["id"]))
    return row["id"]


# --- file versions -----------------------------------------------------------------------


def add_file_version(
    db: sqlite3.Connection,
    folder_id: int,
    name: str,
    content_id: int,
    mtime_ns: int | None,
    inode: int | None,
    links: int | None,
    scan_id: int,
) -> None:
    db.execute(
        "INSERT INTO file_version (folder_id, name, content_id, mtime_ns, inode, links, added_in_scan_id)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (folder_id, name, content_id, mtime_ns, inode, links, scan_id),
    )


def mark_versions_removed(db: sqlite3.Connection, version_ids: Iterable[int], scan_id: int) -> None:
    """End the given versions: from `scan_id` on, they are history."""
    db.executemany(
        "UPDATE file_version SET removed_in_scan_id = ? WHERE id = ?",
        ((scan_id, version_id) for version_id in version_ids),
    )


def sha256_before_damage(db: sqlite3.Connection, version_id: int) -> bytes:
    """What a file should contain, if a scan has found that its content changed although nobody saved it: its hash before that.

    If that never happened, it is the hash of this version. A file can be damaged more than once, and a repaired one has its old
    content again: what counts is the content from before the first of these changes.
    """
    query = """
        SELECT v.folder_id, v.name, v.mtime_ns, v.inode, v.added_in_scan_id, c.size, c.sha256, s.kind
        FROM file_version AS v JOIN content AS c ON c.id = v.content_id JOIN scan AS s ON s.id = v.added_in_scan_id
        WHERE """
    version = db.execute(query + "v.id = ?", (version_id,)).fetchone()
    while version["mtime_ns"] is not None:
        before = db.execute(
            query + "v.folder_id = ? AND v.name = ? AND v.removed_in_scan_id = ?",
            (version["folder_id"], version["name"], version["added_in_scan_id"]),
        ).fetchone()
        if before is None or (before["mtime_ns"], before["size"]) != (version["mtime_ns"], version["size"]):
            break  # it was saved, so that is what it should contain
        if version["kind"] != "verify" and before["inode"] != version["inode"]:
            break  # an ordinary scan reads such a file because it is another one than before
        version = before
    return version["sha256"]


class DamagedVersion(NamedTuple):
    """A current file whose content changed, although nobody has saved it."""

    version_id: int
    root_id: int
    scan_id: int  # which one has found it
    intact_sha256: bytes  # what it should contain, see sha256_before_damage


def damaged_versions(db: sqlite3.Connection) -> list[DamagedVersion]:
    """All files that are damaged, as far as somebody has looked, sorted by their places."""
    # Mostly, there are none, and that is clear at once. A scan that was interrupted by a crash has no counters.
    may_be_damaged = "SELECT EXISTS (SELECT 1 FROM scan WHERE COALESCE(json_extract(stats, '$.silent_changes'), 1) > 0)"
    if not db.execute(may_be_damaged).fetchone()[0]:
        return []
    rows = db.execute(
        """
        SELECT v.id, f.root_id, v.added_in_scan_id, c.sha256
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
    intact = {row["id"]: sha256_before_damage(db, row["id"]) for row in rows}
    return [
        DamagedVersion(row["id"], row["root_id"], row["added_in_scan_id"], intact[row["id"]]) for row in rows if intact[row["id"]] != row["sha256"]
    ]


def update_version_metadata(
    db: sqlite3.Connection, version_id: int, mtime_ns: int | None, inode: int | None, links: int | None
) -> None:
    """Change the recorded details of a version whose content stayed the same."""
    db.execute(
        "UPDATE file_version SET mtime_ns = ?, inode = ?, links = ? WHERE id = ?",
        (mtime_ns, inode, links, version_id),
    )


class KnownName(NamedTuple):
    """A current file in the catalog that seems to be a certain file on the disk."""

    version_id: int
    folder: str
    name: str
    sha256: bytes

    @property
    def path(self) -> str:
        return join(self.folder, self.name)


def find_same_file(
    db: sqlite3.Connection, root_id: int, inode: int, size: int, mtime_ns: int
) -> list[KnownName]:
    """The current files in this root with this inode, size and modification time.

    These seem to be all names of the same file, but that isn't certain (see scan/known_files.py).
    """
    rows = db.execute(
        """
        SELECT v.id, f.path, v.name, c.sha256
        FROM file_version AS v
        JOIN folder  AS f ON f.id = v.folder_id
        JOIN content AS c ON c.id = v.content_id
        WHERE v.inode = ? AND v.mtime_ns = ? AND c.size = ? AND f.root_id = ?
          AND v.removed_in_scan_id IS NULL
        """,
        (inode, mtime_ns, size, root_id),
    )
    return [KnownName(*row) for row in rows]


def sizes_and_times_of_several_contents(db: sqlite3.Connection, root_id: int) -> set[tuple[int, int]]:
    """The (size, modification time) pairs that several different contents have, or had, in this root."""
    rows = db.execute(
        """
        SELECT c.size, v.mtime_ns
        FROM file_version AS v
        JOIN folder  AS f ON f.id = v.folder_id
        JOIN content AS c ON c.id = v.content_id
        WHERE f.root_id = ? AND v.mtime_ns IS NOT NULL
        GROUP BY v.mtime_ns, c.size
        HAVING MIN(v.content_id) != MAX(v.content_id)
        """,
        (root_id,),
    )
    return {(row[0], row[1]) for row in rows}


def times_of_many_contents(db: sqlite3.Connection, root_id: int, min_contents: int) -> set[int]:
    """The modification times that at least so many different contents have, or had, in this root."""
    rows = db.execute(
        """
        SELECT v.mtime_ns
        FROM file_version AS v
        JOIN folder AS f ON f.id = v.folder_id
        WHERE f.root_id = ? AND v.mtime_ns IS NOT NULL
        GROUP BY v.mtime_ns
        HAVING COUNT(DISTINCT v.content_id) >= ?
        """,
        (root_id, min_contents),
    )
    return {row[0] for row in rows}


def names_of_same_files(db: sqlite3.Connection, root_id: int) -> Iterator[tuple[int, int]]:
    """Pairs of current versions (their ids) in this root that are two names of the same file.

    Like in `find_same_file`, that means the same inode, content and modification time. Each
    pair comes twice, once in each order.
    """
    rows = db.execute(
        """
        SELECT one.id, other.id
        FROM folder       AS one_folder
        JOIN file_version AS one          ON one.folder_id = one_folder.id AND one.removed_in_scan_id IS NULL
        JOIN file_version AS other        ON other.inode = one.inode AND other.removed_in_scan_id IS NULL
        JOIN folder       AS other_folder ON other_folder.id = other.folder_id
        WHERE one_folder.root_id = :root_id AND other_folder.root_id = :root_id
          AND other.id != one.id AND other.content_id = one.content_id AND other.mtime_ns = one.mtime_ns
        """,
        {"root_id": root_id},
    )
    return ((row[0], row[1]) for row in rows)
