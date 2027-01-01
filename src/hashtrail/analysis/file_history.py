"""The past of single files: every version of a path, and every place where a content was."""

import os
import re
import sqlite3
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace

from hashtrail.analysis.blind_spots import doubts_about_places, doubts_about_same_folders
from hashtrail.analysis.disk_check import Copy, DiskCheck, details_of
from hashtrail.analysis.locations import Location
from hashtrail.analysis.synced_folders import SyncedFolders
from hashtrail.analysis.touched_files import CHANGED_WITH_OLD_DATE, TOO_BIG, TouchedFiles
from hashtrail.catalog.database import about_one_moment
from hashtrail.catalog.files import contents_by_hash, looks_like_hash
from hashtrail.catalog.roots import is_connected, is_gone, list_roots
from hashtrail.catalog.unreadable import unreadable_version_ids
from hashtrail.errors import HashtrailError
from hashtrail.paths import join, location, split
from hashtrail.scan.excludes import can_be_gone_tomorrow
from hashtrail.scan.hashing import sha256_of_file
from hashtrail.scan.results import ScanCancelled
from hashtrail.scan.targets import local_path, resolve_location
from hashtrail.steps import StopCheck
from hashtrail.units import plural

_HEX_SHA256 = re.compile(r"[0-9a-fA-F]{64}")


@dataclass(frozen=True)
class FileVersion:
    """One version of a file: its content, and from which scan until which scan it was there."""

    sha256: bytes
    size: int | None
    added_in_scan: int
    added_at: str  # when that scan started
    removed_in_scan: int | None  # None: still there
    removed_at: str | None


# Is a content still in a place where the catalog has seen it?
THERE = "there"  # it was seen there just now
IN_BIN = "there, but in a recycle bin or the like"  # or in a snapshot or a cache: it can be gone tomorrow
MAYBE_CHANGED = "there, but maybe changed"  # it was touched since hashtrail has read it, and is too big to read it now (see touched_files.py)
IN_SAME_CLOUD = "there, but maybe kept the same by a cloud"  # e.g. by Dropbox, on another computer: deleted in one place, it is gone in both
SAME_FILE = "the same file"  # as in another one of these places, only reached in another way, e.g. through a link: no copy
LAST_SEEN = "there at the last scan"  # its disk isn't connected, or it is on another machine
IN_MANIFEST = "in a manifest"  # no scan has ever seen it there, only an imported list says so
IN_CLOUD = "only in the cloud"
UNREADABLE = "can't be read"  # neither could the last scan
CHANGED = "gone or changed"  # since the last scan
GONE = "gone"  # a scan has recorded that


@dataclass(frozen=True)
class Sighting:
    """A place where a content is now, or was before."""

    location: Location
    state: str  # one of the constants above
    added_at: str  # first seen there
    removed_at: str | None  # when a scan found it gone; None as long as the catalog lists it
    note: str = ""  # what the user has written about the root, if nobody can look there right now: maybe where its disk is


def versions_of_file(db: sqlite3.Connection, root_id: int, path: str) -> list[FileVersion]:
    """Every version the catalog has of the file at `path` in the root, oldest first."""
    folder, name = split(path)
    rows = db.execute(
        """
        SELECT c.sha256, c.size,
               v.added_in_scan_id, added.started_at AS added_at,
               v.removed_in_scan_id, removed.started_at AS removed_at
        FROM file_version AS v
        JOIN folder    AS f     ON f.id = v.folder_id
        JOIN content   AS c     ON c.id = v.content_id
        JOIN scan      AS added ON added.id = v.added_in_scan_id
        LEFT JOIN scan AS removed ON removed.id = v.removed_in_scan_id
        WHERE f.root_id = ? AND f.path = ? AND v.name = ?
        ORDER BY v.added_in_scan_id
        """,
        (root_id, folder, name),
    )
    return [
        FileVersion(
            sha256=row["sha256"],
            size=row["size"],
            added_in_scan=row["added_in_scan_id"],
            added_at=row["added_at"],
            removed_in_scan=row["removed_in_scan_id"],
            removed_at=row["removed_at"],
        )
        for row in rows
    ]


@about_one_moment
def sightings_of_content(
    db: sqlite3.Connection,
    sha256: bytes,
    should_stop: StopCheck = lambda: False,
    read_again: bool = False,
    places: "PlacesNow | None" = None,
) -> list[Sighting]:
    """Every place where the content is now or was before: the current places first.

    As people delete files because of the answer, the places are looked at right now, if their disks are
    connected. `should_stop` is asked for each place; if it returns True, ScanCancelled is raised.
    With `read_again`, files that were touched since hashtrail has read them are read once more.
    Whoever asks for many contents gives the same `places` each time, so that nothing is looked up twice.
    """
    rows = db.execute(
        """
        SELECT v.id, f.root_id, f.path AS folder, v.name, c.size, v.mtime_ns, v.inode, v.added_in_scan_id,
               added.started_at AS added_at, removed.started_at AS removed_at
        FROM content AS c
        JOIN file_version AS v     ON v.content_id = c.id
        JOIN folder       AS f     ON f.id = v.folder_id
        JOIN root         AS r     ON r.id = f.root_id
        JOIN scan         AS added ON added.id = v.added_in_scan_id
        LEFT JOIN scan    AS removed ON removed.id = v.removed_in_scan_id
        WHERE c.sha256 = ?
        ORDER BY v.removed_in_scan_id IS NOT NULL, r.name, f.path, v.name, v.added_in_scan_id
        """,
        (sha256,),
    ).fetchall()
    places, touched = places or PlacesNow(db), TouchedFiles(db, should_stop)
    sightings = []
    for row in rows:
        if should_stop():
            raise ScanCancelled("The search was cancelled.")
        root = places.roots.get(row["root_id"])
        if root is None:  # another program has added it after `places` was made, or has just removed it
            continue
        location = Location(root.name, root.path, join(row["folder"], row["name"]), row["mtime_ns"] is None)
        copy = Copy(row["id"], root, location, row["size"], row["mtime_ns"], row["inode"], row["added_at"])
        state = places.state_of(copy) if row["removed_at"] is None else GONE
        if state == THERE and read_again:
            place = places.place_of(location)
            details = details_of(place)
            if details and touched.is_touched(root.id, row["folder"], row["id"], row["added_in_scan_id"], details.st_size, details.st_ctime_ns):
                problem = touched.problem_with(place, details.st_size, sha256, location)
                state = {"": THERE, TOO_BIG: MAYBE_CHANGED, CHANGED_WITH_OLD_DATE: CHANGED}.get(problem, UNREADABLE)
        if state == THERE and can_be_gone_tomorrow(location.disk_path.parent.as_posix()):
            state = IN_BIN
        note = (root.note or "") if state == LAST_SEEN else ""
        sightings.append(Sighting(location, state, row["added_at"], row["removed_at"], note))
    same_files = places.find_same_files(sighting.location for sighting in sightings if sighting.state in (THERE, IN_BIN))
    sightings = [replace(sighting, state=SAME_FILE) if sighting.location in same_files else sighting for sighting in sightings]
    in_same_cloud = SyncedFolders(db).kept_the_same(sighting.location for sighting in sightings if sighting.state == THERE)
    return [replace(sighting, state=IN_SAME_CLOUD) if sighting.location in in_same_cloud else sighting for sighting in sightings]


def doubts_about_sightings(db: sqlite3.Connection, sightings: Sequence[Sighting]) -> list[str]:
    """Why the content may not be in all of these places (see blind_spots.py)."""
    seen_now = {sighting.location.root_name for sighting in sightings if sighting.state == THERE}
    seen_before = {sighting.location.root_name for sighting in sightings if sighting.state == LAST_SEEN}
    doubts = doubts_about_same_folders(db, sorted(seen_now | seen_before)) if seen_before else []
    return doubts + (doubts_about_places(db, sorted(seen_before)) if seen_before else [])


class PlacesNow:
    """Finds out whether files that the catalog lists are still there."""

    def __init__(self, db: sqlite3.Connection):
        self.roots = {root.id: root for root in list_roots(db)}
        self.connected = {root.id for root in self.roots.values() if is_connected(root)}
        self._gone = {root.id for root in self.roots.values() if is_gone(root)}
        self._unreadable_ids = unreadable_version_ids(db)
        self.disk = DiskCheck(db, checked_folder=None)
        self.find_same_files, self.place_of = self.disk.find_same_places, self.disk.place_of

    def state_of(self, file: Copy) -> str:
        if file.mtime_ns is None:
            return IN_MANIFEST
        if file.root.id in self.connected:
            problem = self.disk.problem_with(file)
            if problem:
                return IN_CLOUD if problem == DiskCheck.ONLY_IN_CLOUD else CHANGED
        elif file.root.id in self._gone:
            return CHANGED
        if file.version_id in self._unreadable_ids:
            return UNREADABLE
        return THERE if file.root.id in self.connected else LAST_SEEN


def describe_sightings(sightings: Sequence[Sighting]) -> str:
    """In how many places a content is and was, in one sentence."""
    if not sightings:
        return "The catalog has never seen this content."
    counts = Counter(sighting.state for sighting in sightings)
    former_count = counts[GONE] + counts[CHANGED]
    current_count = len(sightings) - former_count - counts[SAME_FILE]
    if current_count == 0:
        return f"This content exists nowhere anymore. It was in {plural(former_count, 'place')}."
    remarks = [
        f"{counts[state]:,} of them {remark}"
        for state, remark in (
            (IN_BIN, "in a recycle bin, a snapshot or a cache"),
            (MAYBE_CHANGED, "maybe changed since it was read, although the date is the same"),
            (IN_SAME_CLOUD, "in the same place of a cloud, so if you delete one, the others may be gone, too"),
            (LAST_SEEN, "only according to the last scan"),
            (IN_MANIFEST, "only according to an imported manifest"),
            (IN_CLOUD, "only in the cloud"),
            (UNREADABLE, "can't be read"),
        )
        if counts[state]
    ]
    text = f"This content is in {'only 1 place' if current_count == 1 else plural(current_count, 'place')} now"
    if remarks:
        text += f" ({', '.join(remarks)})"
    if former_count:
        text += f", and was in {plural(former_count, 'other place')} before"
    if counts[SAME_FILE]:
        text += f". {plural(counts[SAME_FILE], 'more is no copy, but', 'more are no copies, but')} the same file, reached in another way"
    return f"{text}."


def describe_copies(sightings: Sequence[Sighting]) -> str:
    """From where a content could be restored, e.g. "pool:a.jpg, usb:a.jpg (there at the last scan)", or "none"."""
    copies = []
    for sighting in sightings:
        if sighting.state == THERE:
            copies.append(sighting.location.label)
        elif sighting.state == IN_SAME_CLOUD:  # nobody wants to delete anything here
            copies.append(sighting.location.label)
        elif sighting.state in (IN_BIN, MAYBE_CHANGED, LAST_SEEN, IN_MANIFEST, IN_CLOUD):
            copies.append(f"{sighting.location.label} ({sighting.state})")
    return ", ".join(copies) or "none"


def latest_hash_of_file(db: sqlite3.Connection, root_id: int, path: str) -> bytes | None:
    """The hash of the file's latest version, even if it is gone now. None if there never was one."""
    folder, name = split(path)
    row = db.execute(
        """
        SELECT c.sha256
        FROM file_version AS v
        JOIN folder  AS f ON f.id = v.folder_id
        JOIN content AS c ON c.id = v.content_id
        WHERE f.root_id = ? AND f.path = ? AND v.name = ?
        ORDER BY v.added_in_scan_id DESC
        LIMIT 1
        """,
        (root_id, folder, name),
    ).fetchone()
    return row["sha256"] if row else None


def resolve_content_hash(
    db: sqlite3.Connection, what: str, should_stop: StopCheck = lambda: False
) -> bytes:
    """The SHA-256 meant by `what`: a hash, a file on this computer, or a file in the catalog.

    A file on this computer is read to compute its hash. A file in the catalog is written
    as ROOT:PATH, or as the path where it was; it may be gone by now. Of a hash, the beginning
    is enough if the catalog knows only one content that begins like that.

    `should_stop` is asked while a file is read; if it returns True, ScanCancelled is raised.
    """
    if _HEX_SHA256.fullmatch(what.strip()):
        return bytes.fromhex(what.strip())
    # Here, spaces at the end stay: "a.txt " and "a.txt" can be two files.
    local_file = local_path(what)
    if os.path.isfile(local_file):
        return sha256_of_file(local_file, should_stop)
    if os.path.isdir(local_file):
        raise HashtrailError(f"{what} is a folder. Choose a single file.")
    if looks_like_hash(what.strip()):
        hashes = list(contents_by_hash(db, what.strip()).values())
        if len(hashes) == 1:
            return hashes[0]
        if hashes:
            raise HashtrailError(f"{len(hashes):,} contents have a hash that begins with {what.strip()}. Please give more of its digits.")
        other_kinds = " hashtrail doesn't know other kinds of hashes, such as MD5 and SHA-1." if len(what.strip()) in (32, 40) else ""
        raise HashtrailError(f"The catalog knows no content whose SHA-256 begins with {what.strip()}.{other_kinds}")
    root, path = resolve_location(db, what)
    sha256 = latest_hash_of_file(db, root.id, path)
    if sha256 is None:
        raise HashtrailError(f"The catalog doesn't know a file {location(root.name, path)}.")
    return sha256
