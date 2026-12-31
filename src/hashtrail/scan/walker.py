"""Listing a folder tree on disk, one folder at a time.

A network disk answers each question slowly, but many at the same time. So there, several folders are listed ahead, and on a Mac,
the details of all files in a folder are asked for at once (see bulk_listing.py). The order of the folders stays the same.
"""

import os
from collections.abc import Callable, Collection, Iterable, Iterator
from concurrent.futures import Future
from pathlib import Path

import structlog

from hashtrail.catalog.unreadable import ONLY_A_PLACEHOLDER, ONLY_IN_CLOUD
from hashtrail.mounted_disks import is_on_network_disk
from hashtrail.paths import catalog_name, join
from hashtrail.remote.helper import InodeNumbers, is_placeholder  # so both judge alike, here and on other machines
from hashtrail.scan.bulk_listing import Entry, NotPossible, list_at_once
from hashtrail.scan.excludes import ExcludeRules, why_not_only_clutter
from hashtrail.scan.listing import NO_REAL_FILES, OWN_FILES, FolderListing, Skipped, file_on_disk
from hashtrail.scan.workers import Workers

# A flag of macOS: the file is only in the cloud (in iCloud, or another one such as Dropbox). Reading it would
# download it.
SF_DATALESS = 0x40000000

FOLDERS_AHEAD = 8  # on a network disk: so many are listed at the same time
FOLDERS_TO_COMPARE = 5  # with files in them, before `list_at_once` is trusted

log = structlog.get_logger(__name__)


def walk_folders(
    top: Path,
    top_path: str,
    excludes: ExcludeRules,
    skip_files: Collection[str] = (),
    include_cloud: bool = False,
    before_deleting: bool = False,
) -> Iterator[FolderListing]:
    """Yield a listing for `top` and for every folder below it.

    `top_path` is the catalog path of `top` ("" when a whole root is scanned).
    Folders come depth-first in alphabetical order. Symbolic links, special files
    (sockets, devices, ...), excluded names and `skip_files` (full paths) are left out.
    A folder that can't be read is yielded with an `error`: its content is unknown, not gone.
    Files that are only in the cloud count as unreadable, because reading them would download them. With
    `include_cloud`, they are listed as files, and marked.
    `before_deleting`: somebody wants to know whether the folder can be deleted. So also note when each file was touched (see
    ObservedFile), and which folders are skipped although they aren't only clutter: as unreadable ones, because nobody knows what is in them.
    """
    depth = len(top_path.split("/")) if top_path else 0
    inode_numbers = InodeNumbers(root_folder=str(top.parents[depth - 1] if depth else top))
    is_slow = is_on_network_disk(top)
    ask = _Asker() if is_slow else _ask_one_by_one

    def look_into(folder_on_disk: Path, folder_path: str) -> tuple[FolderListing, list[tuple[Path, str]]]:
        listing = FolderListing(folder_path)
        try:
            entries = ask(folder_on_disk)
            return listing, _list_folder(folder_on_disk, listing, entries, excludes, skip_files, inode_numbers, include_cloud, before_deleting)
        except OSError as error:
            return FolderListing(folder_path, error=error.strerror or str(error)), []

    if is_slow:
        yield from _walk_ahead(top, top_path, look_into)
        return
    # (folder on disk, its catalog path); a stack instead of recursion, so deep trees are fine
    folders_to_visit = [(top, top_path)]
    while folders_to_visit:
        listing, subfolders = look_into(*folders_to_visit.pop())
        yield listing
        # Reversed, so that taking them from the end of the stack goes alphabetically.
        folders_to_visit.extend(reversed(subfolders))


def _walk_ahead(top: Path, top_path: str, look_into: Callable[[Path, str], tuple[FolderListing, list[tuple[Path, str]]]]) -> Iterator[FolderListing]:
    """The same, in the same order, but the folders that come next are listed already, several at the same time."""
    workers = Workers(FOLDERS_AHEAD, "list")
    folders_to_visit: list[tuple[tuple[Path, str], Future | None]] = [((top, top_path), None)]
    try:
        while folders_to_visit:
            for place in range(len(folders_to_visit) - 1, max(len(folders_to_visit) - 1 - FOLDERS_AHEAD, -1), -1):
                folder, answer = folders_to_visit[place]
                if answer is None:
                    folders_to_visit[place] = folder, workers.submit(look_into, *folder)
            _, answer = folders_to_visit.pop()
            listing, subfolders = answer.result()
            yield listing
            folders_to_visit.extend((folder, None) for folder in reversed(subfolders))
    finally:
        workers.close(wait=False)


def _ask_one_by_one(folder: Path) -> Iterable[Entry]:
    """What is in a folder, as every system can tell."""
    with os.scandir(folder) as entries:
        for entry in entries:
            yield _entry_from(entry)


def _entry_from(entry: os.DirEntry) -> Entry:
    try:
        if entry.is_symlink():
            return Entry(entry.name, False, False, *_NOTHING_KNOWN)
        if entry.is_dir(follow_symlinks=False):
            return Entry(entry.name, True, False, *_NOTHING_KNOWN)
        is_file = entry.is_file(follow_symlinks=False)
        stat = entry.stat(follow_symlinks=False)  # an error if it can't be found. Then it isn't a file for Python, whatever it is
        if not is_file:
            return Entry(entry.name, False, False, *_NOTHING_KNOWN)  # socket, named pipe, device, ...
    except OSError as error:
        return Entry(entry.name, False, False, error.errno or -1, *_NOTHING_KNOWN[1:])
    flags = getattr(stat, "st_flags", 0)
    return Entry(entry.name, False, True, 0, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_nlink, flags, stat.st_ctime_ns)


_NOTHING_KNOWN = (0, 0, 0, 0, 0, 0, 0)  # error, and what os.stat would say


class _Asker:
    """Asks for everything in a folder at once, if this disk gives the right answers to that.

    Several threads use it at the same time. So each folder is compared until enough comparisons are done, and not only begun.
    """

    def __init__(self) -> None:
        self._is_possible = True
        self._right_answers = 0

    def __call__(self, folder: Path) -> Iterable[Entry]:
        if not self._is_possible:
            return _ask_one_by_one(folder)
        try:
            entries = list_at_once(str(folder))
        except NotPossible as reason:
            self._give_up(folder, str(reason))
            return _ask_one_by_one(folder)
        if self._right_answers < FOLDERS_TO_COMPARE:
            usual = list(_ask_one_by_one(folder))
            if _what_matters(usual) != _what_matters(entries):
                self._give_up(folder, "other answers than usual")
            elif any(entry.is_file for entry in usual):
                self._right_answers += 1
            return usual
        return entries

    def _give_up(self, folder: Path, reason: str) -> None:
        if self._is_possible:
            self._is_possible = False
            log.info("listing.one_by_one", folder=str(folder), reason=reason)


def _what_matters(entries: Iterable[Entry]) -> list[tuple]:
    """Of folders and links, only the kind counts. A file that is being written right now can differ, which does no harm.

    When a file was touched isn't compared: a network disk may round that in another way, and a scan doesn't need it.
    """
    return sorted(tuple(entry[:-1]) if entry.is_file else (entry.name, entry.is_folder, False, bool(entry.error)) for entry in entries)


def _list_folder(
    folder_on_disk: Path,
    listing: FolderListing,
    entries: Iterable[Entry],
    excludes: ExcludeRules,
    skip_files: Collection[str],
    inode_numbers: InodeNumbers,
    include_cloud: bool,
    before_deleting: bool,
) -> list[tuple[Path, str]]:
    """Put the files of one folder into `listing`. Returns its subfolders, to visit later."""
    subfolders = []
    for entry in sorted(entries, key=lambda entry: entry.name):
        path = os.path.join(folder_on_disk, entry.name)
        if excludes.matches(entry.name) or path in skip_files:
            reason_to_skip = OWN_FILES if path in skip_files else excludes.pattern_for(entry.name)
            listing.skipped.append(Skipped(entry.name, entry.is_folder, reason_to_skip, 0 if entry.is_folder else entry.st_size, path))
            if before_deleting and entry.is_folder and (reason := why_not_only_clutter(path, skip_files)):
                listing.unreadable[catalog_name(entry.name)] = reason
            continue
        name = catalog_name(entry.name)
        if entry.error:
            listing.unreadable[name] = os.strerror(entry.error) if entry.error > 0 else "it can't be looked at"
            continue
        if entry.is_folder:
            subfolders.append((Path(path), join(listing.path, name)))
            continue
        if not entry.is_file:
            listing.skipped.append(Skipped(entry.name, False, NO_REAL_FILES, 0, path))
            continue  # symbolic link, socket, named pipe, device, ...
        if is_placeholder(entry.name, entry.st_size):
            listing.unreadable[name] = f"{ONLY_IN_CLOUD}, {ONLY_A_PLACEHOLDER}"
            continue
        is_in_cloud = bool(entry.st_flags & SF_DATALESS)
        if is_in_cloud and not include_cloud:
            listing.unreadable[name] = f"{ONLY_IN_CLOUD}, not on this Mac"
            continue
        inode = inode_numbers.unique(entry, str(folder_on_disk))
        listing.disk = inode_numbers.place_of_disk(entry, str(folder_on_disk))
        touched_ns = entry.st_ctime_ns if before_deleting else 0
        listing.files.append(
            file_on_disk(entry.name, folder_on_disk, entry.st_size, entry.st_mtime_ns, inode, entry.st_nlink, is_in_cloud, touched_ns)
        )
    return subfolders
