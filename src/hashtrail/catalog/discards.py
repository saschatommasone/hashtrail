"""What the user has discarded on purpose: contents that nobody has to miss.

A mark is about contents (hashes), and not about places. So hashtrail recognises them wherever they turn up again: under another name, in
half a folder, or mixed with other files. For a folder, all of its contents are remembered. A single hash for a whole folder would be of no
use: it would be another one as soon as one file is missing or new.

A mark that is taken back stays in the catalog, with the date, like everything else.
"""

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass

import structlog

from hashtrail.catalog.roots import MAX_NOTE
from hashtrail.errors import HashtrailError
from hashtrail.paths import without_surrogates
from hashtrail.timestamps import format_day, utc_now

log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class Discard:
    """One mark: a file, a folder with all that was in it, or a single hash."""

    id: int
    discarded_at: str
    what: str  # where it was, e.g. "usb:Old/2019", or the hash
    note: str  # what the user has written about it
    contents: int
    bytes: int
    still_there: int  # how many of its contents the last scans have found somewhere

    @property
    def label(self) -> str:
        """For a sentence, e.g. "2026-12-29, usb:Old/2019, “all blurred”"."""
        return f"{format_day(self.discarded_at)}, {self.what}{f', “{self.note}”' if self.note else ''}"


@dataclass(frozen=True)
class DiscardedContent:
    """One content that nobody has to miss."""

    sha256: bytes
    size: int | None
    place: str  # where the file was at that time (ROOT:PATH). "" if only its hash was known


def add_discard(db: sqlite3.Connection, what: str, note: str, contents: Iterable[DiscardedContent]) -> Discard:
    """Remember that these contents were discarded on purpose."""
    text = " ".join(without_surrogates(note).split())
    if len(text) > MAX_NOTE:
        raise HashtrailError(f"A note can have {MAX_NOTE} characters, but this one has {len(text)}.")
    discard_id = db.execute("INSERT INTO discard (discarded_at, what, note) VALUES (?, ?, ?)", (utc_now(), what, text or None)).lastrowid
    db.executemany(
        "INSERT INTO discarded_content (discard_id, sha256, size, place) VALUES (?, ?, ?, ?)",
        ((discard_id, content.sha256, content.size, content.place) for content in contents),
    )
    db.commit()
    discard = next(discard for discard in list_discards(db) if discard.id == discard_id)
    log.info("discard.marked", discard_id=discard.id, what=what, contents=discard.contents, bytes=discard.bytes, note=text)
    return discard


def take_back(db: sqlite3.Connection, discard_id: int) -> Discard:
    """From now on, its contents matter again."""
    discard = require_discard(db, discard_id)
    db.execute("UPDATE discard SET taken_back_at = ? WHERE id = ?", (utc_now(), discard_id))
    db.commit()
    log.info("discard.taken_back", discard_id=discard.id, what=discard.what, contents=discard.contents)
    return discard


def list_discards(db: sqlite3.Connection) -> list[Discard]:
    """All marks that count, the newest first."""
    rows = db.execute(
        """
        SELECT d.id, d.discarded_at, d.what, COALESCE(d.note, '') AS note, COUNT(it.sha256) AS contents, COALESCE(SUM(it.size), 0) AS bytes,
               COUNT(CASE WHEN EXISTS (
                   SELECT 1 FROM content AS c JOIN file_version AS v ON v.content_id = c.id
                   WHERE c.sha256 = it.sha256 AND v.removed_in_scan_id IS NULL AND v.mtime_ns IS NOT NULL
               ) THEN 1 END) AS still_there
        FROM discard AS d LEFT JOIN discarded_content AS it ON it.discard_id = d.id
        WHERE d.taken_back_at IS NULL
        GROUP BY d.id ORDER BY d.id DESC
        """
    )
    return [Discard(**dict(row)) for row in rows]


def require_discard(db: sqlite3.Connection, discard_id: int) -> Discard:
    discard = next((discard for discard in list_discards(db) if discard.id == discard_id), None)
    if discard is None:
        raise HashtrailError(f"There is no mark with the number {discard_id}, or it was taken back already.")
    return discard


def contents_of(db: sqlite3.Connection, discard_id: int) -> list[DiscardedContent]:
    rows = db.execute("SELECT sha256, size, place FROM discarded_content WHERE discard_id = ? ORDER BY place, sha256", (discard_id,))
    return [DiscardedContent(*row) for row in rows]


def discarded_hashes(db: sqlite3.Connection) -> dict[bytes, int]:
    """{hash of everything that was discarded on purpose: the number of the mark}. If there are several, the first one."""
    rows = db.execute(
        "SELECT it.sha256, MIN(it.discard_id) FROM discarded_content AS it JOIN discard AS d ON d.id = it.discard_id WHERE "
        "d.taken_back_at IS NULL GROUP BY 1"
    )
    return dict(map(tuple, rows))


def discarded_content_ids(db: sqlite3.Connection) -> list[int]:
    """The same, as ids of contents, for those that the catalog knows."""
    rows = db.execute(
        """
        SELECT DISTINCT c.id FROM discard AS d JOIN discarded_content AS it ON it.discard_id = d.id JOIN content AS c ON c.sha256 = it.sha256
        WHERE d.taken_back_at IS NULL
        """
    )
    return [content_id for (content_id,) in rows]


def describe_mark(db: sqlite3.Connection, sha256: bytes) -> str:
    """If this content was discarded on purpose: a sentence that says when. Else ""."""
    discard_id = discarded_hashes(db).get(sha256)
    return f"You have discarded this content on purpose: {require_discard(db, discard_id).label}." if discard_id is not None else ""


def state_of_discards(db: sqlite3.Connection) -> tuple[int, int]:
    """Something that is different after every mark, and after one was taken back."""
    return tuple(db.execute("SELECT COUNT(*), COUNT(taken_back_at) FROM discard").fetchone())
