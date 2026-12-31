"""What would be marked if the user says that a file, a folder or a hash was discarded on purpose? (See catalog/discards.py.)

A folder that somebody has thrown away is often an old copy: most of its files are also in the sorted folder on the NAS, and there, they
are still wanted. If they were marked, too, nobody would hear of it when the last one gets lost. So normally, only those contents are
marked that exist nowhere else. The others need no mark: nothing is missing as long as there is a copy.

Of what is gone already, only those contents belong to a folder that were seen there last. If a photo was moved from there to the NAS, and
got lost there, that is another story.
"""

import json
import os
import sqlite3
from dataclasses import dataclass

from hashtrail.analysis.backup_checks import find_lost_contents
from hashtrail.analysis.file_history import resolve_content_hash
from hashtrail.catalog.database import about_one_moment
from hashtrail.catalog.discards import Discard, DiscardedContent, add_discard, discarded_hashes
from hashtrail.catalog.files import looks_like_hash
from hashtrail.catalog.roots import Root
from hashtrail.catalog.sql import within_folder
from hashtrail.catalog.unreadable import list_unreadable
from hashtrail.errors import HashtrailError
from hashtrail.paths import is_within, join, location, split
from hashtrail.scan.targets import folder_outside, local_path, resolve_location
from hashtrail.steps import StopCheck
from hashtrail.units import format_size, plural


@dataclass(frozen=True)
class DiscardPlan:
    """What a mark "discarded on purpose" would stand for, before it is made."""

    what: str  # e.g. "usb:Old/2019", or a hash
    contents: tuple[DiscardedContent, ...]  # what will be marked, sorted by place
    still_there: int = 0  # how many of them are still on a disk, as far as the last scans know
    # Contents that also exist somewhere else, and how many of these will be marked nevertheless. And an example: the file, and the other one.
    elsewhere: int = 0
    marks_copies: bool = False
    example: tuple[str, str] = ("", "")
    already: int = 0  # contents that have a mark already
    unknown: int = 0  # files that nobody could read, so they can't be marked

    @property
    def bytes(self) -> int:
        return sum(content.size or 0 for content in self.contents)

    @property
    def verdict(self) -> str:
        """In one sentence."""
        if self.contents:
            return f"{plural(len(self.contents), 'content')} ({format_size(self.bytes)}) of {self.what} will count as discarded on purpose."
        if self.elsewhere:
            return f"There is nothing to mark: everything in {self.what} also exists somewhere else."
        if self.already:
            return f"{self.what} is marked as discarded on purpose already."
        return f"There is nothing in {self.what} that could be marked."

    @property
    def remarks(self) -> list[str]:
        """What the user has to know besides: what isn't marked, and why."""
        remarks = []
        if self.elsewhere:
            file, other = self.example
            remark = (
                f"{plural(self.elsewhere, 'content')} also {'exists' if self.elsewhere == 1 else 'exist'} somewhere else, e.g. {file} in "
                f"{other}."
            )
            if self.marks_copies:
                remark += " You won't hear of it if the last copy gets lost."
            else:
                remark += (
                    f" {'It isn’t' if self.elsewhere == 1 else 'They aren’t'} marked, because you may still want "
                    f"{'that copy' if self.elsewhere == 1 else 'these copies'}."
                )
            remarks.append(remark)
        if self.still_there:
            remarks.append(
                f"{self.still_there:,} of them {'is' if self.still_there == 1 else 'are'} still there. hashtrail deletes nothing, it only "
                "doesn't miss them anymore."
            )
        if self.already and self.contents:
            remarks.append(f"{plural(self.already, 'content has', 'contents have')} a mark already.")
        if self.unknown:
            remarks.append(
                f"{plural(self.unknown, 'file or folder', 'files or folders')} could not be read, so nobody knows what is in there, and it "
                "isn't marked."
            )
        return remarks


@about_one_moment
def plan_discarding(db: sqlite3.Connection, what: str, also_copies: bool = False, should_stop: StopCheck = lambda: False) -> DiscardPlan:
    """What a mark for `what` would stand for: a file or folder (ROOT:PATH, or its path, also if it is gone), or a SHA-256.

    also_copies  also mark contents that exist somewhere else, too. A hash is always marked: it can't be meant for one place only
    """
    if looks_like_hash(what.strip()) and not os.path.exists(local_path(what)):
        return _plan_for_hash(db, resolve_content_hash(db, what, should_stop), what.strip().lower())
    try:
        root, path = resolve_location(db, what)
    except HashtrailError:
        if os.path.isfile(local_path(what)):  # a file that isn't in the catalog
            return _plan_for_hash(db, resolve_content_hash(db, what, should_stop), str(local_path(what)))
        if folder_outside(db, what) is not None:
            raise HashtrailError(f"{what} isn't in the catalog, so nobody knows what is in it. Scan it first.") from None
        raise
    return _plan_for_place(db, root, path, also_copies)


def mark_as_discarded(db: sqlite3.Connection, plan: DiscardPlan, note: str = "") -> Discard:
    if not plan.contents:
        raise HashtrailError(plan.verdict)
    return add_discard(db, plan.what, note, plan.contents)


def _plan_for_hash(db: sqlite3.Connection, sha256: bytes, name: str) -> DiscardPlan:
    """One content, wherever it was. `name` is what the user has called it."""
    row = db.execute("SELECT id, size FROM content WHERE sha256 = ?", (sha256,)).fetchone()
    place = db.execute(
        """
        SELECT r.name, f.path, v.name, v.removed_in_scan_id IS NULL AND v.mtime_ns IS NOT NULL
        FROM file_version AS v JOIN folder AS f ON f.id = v.folder_id JOIN root AS r ON r.id = f.root_id
        WHERE v.content_id = ?
        -- a file rather than an entry of a list
        ORDER BY v.removed_in_scan_id IS NULL DESC, v.mtime_ns IS NOT NULL DESC, v.removed_in_scan_id DESC LIMIT 1
        """,
        (row["id"] if row else None,),
    ).fetchone()
    if row is not None and row["size"] == 0:
        raise HashtrailError("That is the hash of an empty file. There is nothing in it that anybody could miss.")
    if sha256 in discarded_hashes(db):
        return DiscardPlan(name, (), already=1)
    label = location(place[0], join(place[1], place[2])) if place else ""
    what = sha256.hex() if looks_like_hash(name) else name
    return DiscardPlan(what, (DiscardedContent(sha256, row["size"] if row else None, label),), still_there=int(bool(place and place[3])))


def _plan_for_place(db: sqlite3.Connection, root: Root, path: str, also_copies: bool) -> DiscardPlan:
    """What exists only in this file or folder, and what was lost there.

    With `also_copies`, also what exists somewhere else, too.
    """
    folder, name = split(path)
    found: dict[bytes, DiscardedContent] = {}
    # Everything that the catalog lists there. Not `size > 0` alone: it is unknown if only an imported list has the file.
    inside = f"f.root_id = :root_id AND ({within_folder('f.path')} OR (f.path = :parent AND v.name = :name))"
    parameters = {"root_id": root.id, "folder": path, "parent": folder, "name": name}
    rows = db.execute(
        f"""
        SELECT c.id, c.sha256, c.size, f.path, v.name, MAX(v.mtime_ns IS NOT NULL) AS is_there
        FROM file_version AS v JOIN folder AS f ON f.id = v.folder_id JOIN content AS c ON c.id = v.content_id
        WHERE {inside} AND v.removed_in_scan_id IS NULL AND c.size IS NOT 0
        GROUP BY c.id
        """,
        parameters,
    ).fetchall()
    labels = {row["id"]: location(root.name, join(row["path"], row["name"])) for row in rows}
    copies = {
        row["content_id"]: location(row["root_name"], join(row["path"], row["name"]))
        for row in db.execute(
            f"""
            SELECT v.content_id, r.name AS root_name, f.path, v.name, MIN(v.id)
            FROM json_each(:ids) AS it
            JOIN file_version AS v ON v.content_id = it.value AND v.removed_in_scan_id IS NULL AND v.mtime_ns IS NOT NULL
            JOIN folder AS f ON f.id = v.folder_id JOIN root AS r ON r.id = f.root_id
            WHERE NOT ({inside})
            GROUP BY v.content_id
            """,
            {**parameters, "ids": json.dumps(list(labels))},
        )
    }
    there = set()
    for row in rows:
        if also_copies or row["id"] not in copies:
            found[row["sha256"]] = DiscardedContent(row["sha256"], row["size"], labels[row["id"]])
            if row["is_there"]:
                there.add(row["sha256"])
    for lost in find_lost_contents(db, include_changed=True):
        place = lost.last_location
        if place.root_name == root.name and is_within(place.path, path):
            found.setdefault(lost.sha256, DiscardedContent(lost.sha256, lost.size, place.label))
    if not found and not rows and not _was_ever_there(db, inside, parameters):
        raise HashtrailError(f"The catalog doesn't know {location(root.name, path)}. Is it spelled right?")
    marked = discarded_hashes(db)
    contents = sorted((content for sha256, content in found.items() if sha256 not in marked), key=lambda content: content.place)
    first = next(iter(copies), None)
    return DiscardPlan(
        location(root.name, path),
        tuple(contents),
        still_there=sum(content.sha256 in there for content in contents),
        elsewhere=len(copies),
        marks_copies=also_copies,
        example=(labels[first], copies[first]) if first is not None else ("", ""),
        already=len(found) - len(contents),
        unknown=len(list_unreadable(db, root.id, path)),
    )


def _was_ever_there(db: sqlite3.Connection, inside: str, parameters: dict) -> bool:
    query = f"SELECT EXISTS (SELECT 1 FROM file_version AS v JOIN folder AS f ON f.id = v.folder_id WHERE {inside})"
    return bool(db.execute(query, parameters).fetchone()[0])
