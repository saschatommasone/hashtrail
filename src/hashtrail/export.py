"""Exporting the files of a root as a `sha256sum` manifest.

The catalog only stores changes, but any state can be written out in full again: the
files of a root as they are now, or as they were right after any of its scans.
`sha256sum -c` (or `shasum -a 256 -c` on a Mac) can check such a manifest.
"""

import sqlite3
import uuid
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import TextIO

import structlog

from hashtrail.catalog.roots import Root
from hashtrail.paths import join

log = structlog.get_logger(__name__)


def snapshot_files(
    db: sqlite3.Connection, root: Root, after_scan: int | None = None
) -> Iterator[tuple[str, bytes]]:
    """(path, sha256) of the root's files, sorted by folder and name.

    Without `after_scan` the current files; otherwise the files as they were right after
    that scan.
    """
    if after_scan is None:
        condition, params = "v.removed_in_scan_id IS NULL", ()
    else:
        # Added in or before that scan, and not yet removed by then (see schema.py).
        condition = (
            "v.added_in_scan_id <= ? AND (v.removed_in_scan_id IS NULL OR v.removed_in_scan_id > ?)"
        )
        params = (after_scan, after_scan)
    rows = db.execute(
        f"""
        SELECT f.path AS folder, v.name, c.sha256
        FROM file_version AS v
        JOIN folder  AS f ON f.id = v.folder_id
        JOIN content AS c ON c.id = v.content_id
        WHERE f.root_id = ? AND {condition}
        ORDER BY f.path, v.name
        """,
        (root.id, *params),
    )
    for row in rows:
        yield join(row["folder"], row["name"]), row["sha256"]


def sha256sum_line(sha256: bytes, path: str) -> str:
    """One line in the format of `sha256sum`: "<hash in hex>  <path>".

    Like `sha256sum`, a path containing a backslash or a line break is escaped, and the
    line then starts with a backslash.
    """
    if "\\" in path or "\n" in path:
        escaped = path.replace("\\", "\\\\").replace("\n", "\\n")
        return f"\\{sha256.hex()}  {escaped}"
    return f"{sha256.hex()}  {path}"


def write_manifest(files: Iterable[tuple[str, bytes]], output: TextIO, path_prefix: str = "") -> int:
    """Write one sha256sum line per (path, sha256). Returns the number of lines written."""
    count = 0
    for path, sha256 in files:
        output.write(sha256sum_line(sha256, path_prefix + path) + "\n")
        count += 1
    return count


def write_manifest_file(
    db: sqlite3.Connection, root: Root, output_path: Path, after_scan: int | None = None, path_prefix: str = ""
) -> int:
    """Write the root's files (now, or right after a scan) to a manifest file. Returns the count."""
    files = snapshot_files(db, root, after_scan)
    if output_path.exists() and not output_path.is_file():  # e.g. /dev/stdout
        with open(output_path, "w", encoding="utf-8", newline="\n") as output:
            count = write_manifest(files, output, path_prefix)
    else:
        count = _write_complete_file(files, output_path, path_prefix)
    log.info("export.finished", root=root.name, after_scan=after_scan, files=count, output=str(output_path))
    return count


def _write_complete_file(files: Iterable[tuple[str, bytes]], output_path: Path, path_prefix: str) -> int:
    """Write a manifest that only gets its name when it is complete: half a list would look like a whole one.

    If something goes wrong, a file that was there before stays as it was.
    """
    output_path = output_path.resolve()  # if it is a symbolic link, the file it leads to is written
    # A new name every time, so that two exports to the same file at the same moment don't get mixed up.
    unfinished = output_path.with_name(f"hashtrail-{uuid.uuid4().hex}.unfinished")
    try:
        with open(unfinished, "w", encoding="utf-8", newline="\n") as output:
            count = write_manifest(files, output, path_prefix)
        unfinished.replace(output_path)
    except BaseException as error:
        if isinstance(error, OSError) and error.filename == str(unfinished):
            error.filename = str(output_path)  # the one that the user knows
        unfinished.unlink(missing_ok=True)
        raise
    return count
