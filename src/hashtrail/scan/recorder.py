"""Recording a scan (or an import) in the catalog: the heart of the differential storage.

A snapshot of a folder tree, read from disk or from an imported manifest, is recorded in
three steps:

1. Look: every folder is compared with what the catalog knows about it. Unchanged files
   (same size and modification time) are done with that. New and changed files go on a
   to-do list, and files that are gone are noted. If suspiciously many are gone, the scan
   stops here, before anything is read or changed in the catalog (see MASS_REMOVAL_* below).
2. Read: the files on the to-do list are hashed in the background, and stored as new
   versions. This is committed every few seconds, so a scan that is stopped loses almost
   nothing: the next one only reads what is still missing.
   Files that may be duplicates come first: those whose size occurs more than once. On a slow
   network disk, the first scan of the others can take many hours more.
   Moved files are recognised by their inode and don't have to be read (see known_files.py), and
   a file with several names (hard links) is read only once. The inode also tells if a file was
   replaced by another one with the same size and modification time.
   A file that isn't there anymore when it should be read was deleted in the meantime. But if its folder still lists it, it is
   tried once more, and then counts as unreadable: some network disks list files that they can't open.
3. Finish: the files that are gone are marked as removed. For a moved file, that is done as soon as its new place is stored: if the
   scan was stopped before the end, it would be in both places, like two copies. If only a part of the root is scanned, a file can
   have come from another part. Then the disk is asked whether it is still there.

With `verify`, every file goes on the to-do list. A file whose content changed although
its size and modification time didn't is a "silent change": nobody saved it, so it may be
damaged (bit rot, a failing disk), or a program kept the old modification time on purpose.

What a scan couldn't read is tried again by every scan after it, also if it looks unchanged. Otherwise, an ordinary scan would
forget that a verify couldn't read a file, and it would count as an intact copy again.

Files that are only in the cloud are left alone, because reading them would download them. If the user wants that
(`download_to`), all of them go on the to-do list, too.
"""

import shutil
import sqlite3
import time
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import Future
from dataclasses import asdict, dataclass, field, replace
from itertools import chain
from pathlib import Path

import structlog

from hashtrail.catalog import files as catalog_files
from hashtrail.catalog import scans
from hashtrail.catalog.roots import Root
from hashtrail.catalog.unreadable import (
    NOT_FOUND,
    ONLY_IN_CLOUD,
    SAME_NAME_REASON,
    UnreadablePath,
    is_only_in_cloud,
    list_unreadable,
    record_unreadable,
)
from hashtrail.errors import HashtrailError
from hashtrail.paths import is_within, join, path_inside, put_into
from hashtrail.scan.compare import FileToCheck, compare_folder
from hashtrail.scan.excludes import ExcludeRules
from hashtrail.scan.hashing import Hasher, HashOutcome, LocalHasher
from hashtrail.scan.known_files import FEW_FILES, KnownFile, KnownFiles
from hashtrail.scan.listing import FileIdentity, FolderListing, ObservedFile
from hashtrail.scan.progress import ScanProgress
from hashtrail.scan.results import (
    DifferentFolder,
    FolderDisappeared,
    MassRemovalRefused,
    ScanCancelled,
    ScanResult,
    ScanStats,
    SilentChange,
)
from hashtrail.steps import StopCheck
from hashtrail.timestamps import utc_now
from hashtrail.units import format_size, plural

log = structlog.get_logger(__name__)

COMMIT_EVERY_SECONDS = 2.0
LOG_PROGRESS_EVERY_SECONDS = 15.0
REPORT_PROGRESS_EVERY_SECONDS = 0.2  # to the `on_progress` callback
QUEUED_FILES_PER_JOB = 4  # files waiting per worker thread: enough to keep each one busy

# A scan refuses to record that many files are gone, unless the user allows it: a share
# that isn't mounted looks like an empty folder, and that is no reason to record that
# everything was deleted. Removals count as "many" when they exceed both limits, or when not
# a single file is left.
MASS_REMOVAL_MIN_FILES = 100
MASS_REMOVAL_MIN_FRACTION = 0.10  # of the files the catalog knew in the scanned folder

SPACE_TO_LEAVE = 5_000_000_000  # bytes on the disk, when files are downloaded from the cloud: a Mac needs some to work

ProgressCallback = Callable[[ScanProgress], None]


def record_snapshot(
    db: sqlite3.Connection,
    root: Root,
    subtree: str,
    folder_listings: Iterable[FolderListing | None],
    *,
    kind: str,
    source: str,
    started_at: str | None = None,
    jobs: int = 4,
    hasher: Hasher | None = None,
    verify: bool = False,
    excludes: ExcludeRules | None = None,
    allow_mass_removal: bool = False,
    is_automatic: bool = False,
    on_progress: ProgressCallback | None = None,
    should_stop: StopCheck | None = None,
    before_reading: Callable[[], None] = lambda: None,
    is_new_place: bool = False,
    former_folder: str = "",
    is_still_there: Callable[[], bool] = lambda: True,
    find_gone: Callable[[Sequence[str]], Iterable[str]] = lambda paths: (),
    download_to: Path | None = None,
) -> ScanResult:
    """Record a snapshot of `subtree` of `root` ("" = all of it) as a new scan.

    `folder_listings` must describe every folder of the subtree: a folder that is missing
    counts as deleted (unless it lies below a folder that couldn't be read). A None among
    the listings means "still waiting for the next one": a chance to stop the scan.
    `kind` is "scan", "verify" or "import", and `source` says where the snapshot came from.
    Files are hashed by `hasher`, by default in `jobs` threads on this computer.
    `verify` reads every file again (see the module description).
    `excludes` are the rules the listings were made with: files that are only missing
    because they are skipped now are no reason to suspect a mistake.
    `is_automatic` says that nobody has started this scan, so nobody may notice what it does. Then it is
    suspicious if most files are missing, however few there are: another disk can have the same name.
    `on_progress` is called several times per second. If `should_stop` returns True, the
    scan stops at once and is recorded as aborted.
    `before_reading` is called once all folders were looked at and nothing seems wrong.
    `is_new_place` says that the root was in another folder before. If most of its files aren't in
    the new one, that is suspicious, however few there are: it is probably the wrong folder.
    `former_folder` is where the root's folder so far lies in the new one, if the root is extended to
    a bigger folder. Until `before_reading` is called, the catalog's paths are still relative to it.
    `is_still_there` is asked at the end if files have disappeared or couldn't be read: whether the
    folder itself still exists. If it doesn't, its disk was probably unplugged, and the scan fails.
    `find_gone` says which files of the root (their paths) are certainly not there anymore. It is asked about some outside of
    `subtree` that seem to have been moved into it, and about those that weren't there anymore when they should be read.
    `download_to` is the folder, if there can be files in the listings that are only in the cloud. Reading them
    downloads them, so there has to be enough space.

    The caller must hold the catalog's lock (see catalog/lock.py).
    """
    scans.abort_interrupted_scans(db, root.id)
    scan_id = scans.start_scan(db, root.id, subtree, kind, source, started_at or utc_now())
    recorder = SnapshotRecorder(
        db,
        root,
        scan_id,
        subtree,
        hasher=hasher or LocalHasher(jobs),
        max_files_waiting=jobs * QUEUED_FILES_PER_JOB,
        verify=verify,
        excludes=excludes or ExcludeRules(),
        allow_mass_removal=allow_mass_removal,
        is_automatic=is_automatic,
        is_new_place=is_new_place,
        former_folder=former_folder,
        find_gone=find_gone,
        on_progress=on_progress,
        should_stop=should_stop,
    )
    with structlog.contextvars.bound_contextvars(scan_id=scan_id, root=root.name):
        log.info("scan.started", kind=kind, source=source, subtree=subtree)
        started = time.monotonic()
        try:
            recorder.look(folder_listings)
            if download_to is not None:
                recorder.refuse_full_disk(download_to)
            before_reading()
            recorder.read()
            for next_step in (recorder.read_what_is_still_listed, recorder.finish):
                if (recorder.stats.vanished or recorder.unreadable) and not is_still_there():
                    raise FolderDisappeared(source)
                next_step()
        except BaseException as error:  # BaseException: also Ctrl-C (KeyboardInterrupt)
            reason = error.message if isinstance(error, HashtrailError) else str(error) or type(error).__name__
            if isinstance(error, sqlite3.Error):
                recorder.give_up(reason)
            else:
                recorder.abort(reason, was_cancelled=isinstance(error, (ScanCancelled, KeyboardInterrupt)))
            log.info("scan.aborted", reason=reason, **recorder.stats.for_log())
            raise
        seconds = round(time.monotonic() - started, 1)
        log.info("scan.finished", duration_s=seconds, **recorder.stats.for_log())
        if recorder.stats.skipped:  # else, somebody whose NAS counts more files has to believe that this was on purpose
            left_out = [f"{name}: {plural(folders, 'folder')}, {plural(files, 'file')}" for name, (folders, files) in recorder.stats.skipped.items()]
            log.info("scan.left_out", what="; ".join(left_out))
    return ScanResult(
        scan_id,
        root.name,
        source,
        recorder.stats,
        tuple(recorder.unreadable),
        tuple(recorder.silent_changes),
        notes=tuple(filter(None, (_vanished_note(recorder.stats.vanished), recorder.describe_downloads()))),
        subtree=subtree,
    )


def _vanished_note(count: int) -> str:
    if not count:
        return ""
    return (
        f"{plural(count, 'file')} disappeared while the scan was running, so {'it was' if count == 1 else 'they were'} "
        "not read. Scan again to be up to date."
    )


@dataclass(frozen=True, slots=True)
class _FileToStore:
    """An entry of the to-do list."""

    folder_path: str
    check: FileToCheck
    known_sha256: bytes | None = None  # if the file doesn't have to be read
    other_names: Sequence[catalog_files.KnownName] = ()  # files in the catalog that seem to be this one, moved
    expected_sha256: bytes | None = None  # when verifying a file that was moved: its hash so far

    @property
    def path(self) -> str:
        return join(self.folder_path, self.check.observed.name)


@dataclass
class _DiskFindings:
    """What looking has found on one disk. (Other disks can be mounted inside of the root.)"""

    to_check: list[_FileToStore] = field(default_factory=list)  # new or changed files, or all if verifying
    unchanged_count: int = 0
    # Unchanged files whose inode or number of hard links is different now.
    new_details: list[_FileToStore] = field(default_factory=list)

    def has_reliable_inodes(self) -> bool:
        """False if most files have another inode than before, although they look unchanged.

        Then everything was copied to another disk, or the disk gives its files other numbers each time it
        is mounted. In both cases, the numbers in the catalog are worthless. (A few files are no proof of
        that. They are read, to be sure.)
        """
        look_unchanged = [item.check for item in self.to_check if item.check.looks_unchanged]  # if verifying
        new_inodes = sum(check.has_new_inode for check in look_unchanged)
        new_inodes += sum(item.check.has_new_inode for item in self.new_details)
        return new_inodes <= max(FEW_FILES, (self.unchanged_count + len(look_unchanged)) / 2)

    def doubt_replaced_files(self) -> int:
        """Put unchanged files that have a new inode on the list of files to check. Returns how many.

        They were replaced by other files, by a program that keeps size and modification time.
        """
        replaced = [item for item in self.new_details if item.check.has_new_inode]
        self.new_details = [item for item in self.new_details if not item.check.has_new_inode]
        self.to_check += replaced
        return len(replaced)


class _Interval:
    """Tells when a periodic action is due: `if interval.is_due(): ...`."""

    def __init__(self, seconds: float):
        self.seconds = seconds
        self._last = time.monotonic()

    def is_due(self) -> bool:
        now = time.monotonic()
        if now - self._last < self.seconds:
            return False
        self._last = now
        return True


class SnapshotRecorder:
    """Compares folder listings with the catalog and stores the differences.

    Use it through `record_snapshot`, which also creates the scan and handles errors.
    """

    def __init__(
        self,
        db: sqlite3.Connection,
        root: Root,
        scan_id: int,
        subtree: str,
        *,
        hasher: Hasher,
        max_files_waiting: int,
        verify: bool,
        excludes: ExcludeRules,
        allow_mass_removal: bool,
        is_automatic: bool,
        is_new_place: bool,
        former_folder: str,
        find_gone: Callable[[Sequence[str]], Iterable[str]],
        on_progress: ProgressCallback | None,
        should_stop: StopCheck | None,
    ):
        self.stats = ScanStats()
        self.unreadable: list[UnreadablePath] = []
        self.silent_changes: list[SilentChange] = []
        self._db = db
        self._root = root
        self._scan_id = scan_id
        self._subtree = subtree
        self._verify = verify
        self._excludes = excludes
        self._allow_mass_removal = allow_mass_removal
        self._is_automatic = is_automatic
        self._is_new_place = is_new_place
        self._former_folder = former_folder
        self._find_gone = find_gone
        self._on_progress = on_progress
        self._should_stop = should_stop

        # Filled while looking:
        self._known_files = KnownFiles(db, root.id)
        self._findings: dict[str, _DiskFindings] = defaultdict(_DiskFindings)  # by FolderListing.disk
        self._files_known_before = catalog_files.count_current_files(db, root.id, subtree)
        # What the last scan couldn't read (paths as they are in the catalog so far). In all of the root: a file can be moved from another part of it.
        self._not_readable_before = {
            problem.path
            for problem in list_unreadable(db, root.id)
            if problem.reason != SAME_NAME_REASON and not is_only_in_cloud(problem.reason)
        }
        self._visited_folders: set[str] = set()
        self._unreadable_paths: set[str] = set()  # files, and folders whose content is unknown
        self._to_do: deque[_FileToStore] = deque()
        self._to_do_later: deque[_FileToStore] = deque()  # files of a size that nothing else has, so they can't be duplicates
        self._are_duplicates_read: bool | None = None  # None: it doesn't matter, because all files are read in one go
        # Files with several names (hard links): the first name is on the to-do list, and the
        # other names wait here for its hash.
        self._other_names: dict[FileIdentity, list[_FileToStore]] = {}
        self._files_to_read = 0
        self._bytes_to_read = 0
        self._files_to_download = self._bytes_to_download = 0  # of those that have to be read
        self._files_downloaded = self._bytes_downloaded = 0
        self._removed_version_ids: list[int] = []
        # Of those, the ones that are no reason to worry: skipped now, or found under a new name.
        self._explained_version_ids: set[int] = set()
        self._maybe_renamed_ids: set[int] = set()  # the same, but the new name can also be that of another file (see known_files.py)

        # For each file that was found under a new name: the versions with its former names.
        self._found_again: list[set[int]] = []
        self._known_to_be_gone: set[int] = set()  # versions, also outside of the subtree; complete after looking
        self._moved_away: set[int] = set()  # those of them that are marked as removed already

        # Used while reading: files being hashed, in the order in which they are stored.
        self._hasher = hasher
        self._waiting: deque[tuple[_FileToStore, Future[HashOutcome]]] = deque()
        self._max_files_waiting = max_files_waiting
        self._not_there: list[_FileToStore] = []  # when they should be read
        self._is_second_try = False  # for these
        self._files_read = 0
        self._reading_since: float | None = None

        self._folder_ids: dict[str, int] = {}  # folder path -> id, to look each up only once
        self._commit_interval = _Interval(COMMIT_EVERY_SECONDS)
        self._log_interval = _Interval(LOG_PROGRESS_EVERY_SECONDS)
        self._report_interval = _Interval(REPORT_PROGRESS_EVERY_SECONDS)

    # --- step 1: look ------------------------------------------------------------------------

    def look(self, folder_listings: Iterable[FolderListing | None]) -> None:
        """Compare every folder with the catalog, and note what has to be done."""
        for listing in folder_listings:
            if listing is not None:
                self._look_at_folder(listing)
            self._keep_going()
        self._plan_reading()
        self._note_vanished_folders()
        self._refuse_mass_removal()
        self._known_to_be_gone.update(self._removed_version_ids)

    def _look_at_folder(self, listing: FolderListing) -> None:
        """Compare one folder with the catalog, and note what has to be read or stored."""
        if listing.error is not None:
            if listing.path == self._subtree:
                raise HashtrailError(f"The folder can't be read: {listing.error}.")
            # We can't know what's in there, so the catalog's knowledge of it stays as it is.
            self._unreadable_paths.add(listing.path)
            self._note_unreadable(listing.path, listing.error)
            return
        if listing.path in self._visited_folders:
            self._note_unreadable(listing.path, SAME_NAME_REASON)
            return
        self._visited_folders.add(listing.path)
        self.stats.folders += 1
        self.stats.files_seen += len(listing.files)
        for left_out in listing.skipped:
            self.stats.note_skipped(left_out.reason, left_out.is_folder)
        for name, reason in listing.unreadable.items():
            # Some disks can't even tell whether this is a file or a folder.
            self._unreadable_paths.add(join(listing.path, name))
            self._note_unreadable(join(listing.path, name), reason)

        known_path = path_inside(self._former_folder, listing.path)  # None: the root didn't reach that far
        folder_id = None if known_path is None else catalog_files.find_folder_id(self._db, self._root.id, known_path)
        known_files = {} if folder_id is None else catalog_files.current_files_in_folder(self._db, folder_id)
        not_readable = []
        if self._not_readable_before:
            not_readable = [name for name in known_files if join(known_path or "", name) in self._not_readable_before]
        comparison = compare_folder(listing, known_files, self._verify, not_readable)

        self.stats.unchanged += comparison.unchanged_count
        findings = self._findings[listing.disk]
        findings.unchanged_count += comparison.unchanged_count
        findings.new_details += [_FileToStore(listing.path, check) for check in comparison.new_details]
        findings.to_check += [
            _FileToStore(listing.path, check, known_sha256=check.observed.sha256) for check in comparison.to_check
        ]
        for check in comparison.unchanged_links:
            self._known_files.note_still_there(check.observed, check.previous)
        for name in comparison.name_clashes:
            self._note_unreadable(join(listing.path, name), SAME_NAME_REASON)
        for gone in comparison.removed:
            log.debug("file.removed", path=join(listing.path, gone.name))
            self._removed_version_ids.append(gone.version_id)
            if self._excludes.matches(gone.name):
                self._explained_version_ids.add(gone.version_id)

    def _plan_reading(self) -> None:
        """Make the to-do list. Only now is it known which files are still where they were."""
        for findings in self._findings.values():
            if findings.has_reliable_inodes():
                self.stats.unchanged -= findings.doubt_replaced_files()
                self._recognise_moved_files(findings.to_check)
            for item in findings.to_check:
                self._add_to_do(item)
        if not self._verify:
            self._put_likely_duplicates_first()

    def _put_likely_duplicates_first(self) -> None:
        """Split the to-do list, if there are both kinds of files on it. What doesn't have to be read stays in front."""
        sizes = Counter(item.check.observed.size for item in self._to_do if item.known_sha256 is None)
        rare = {size for size, count in sizes.items() if count == 1 and size}
        rare -= self._sizes_in_catalog(rare)
        later = deque(item for item in self._to_do if item.known_sha256 is None and item.check.observed.size in rare)
        if not later or len(later) == self._files_to_read:
            return
        self._to_do = deque(item for item in self._to_do if item.known_sha256 is not None or item.check.observed.size not in rare)
        self._to_do_later = later
        self._are_duplicates_read = False

    def _sizes_in_catalog(self, sizes: set[int]) -> set[int]:
        """Which of these sizes files have that the catalog knows."""
        return {row[0] for row in self._db.execute("SELECT DISTINCT size FROM content") if row[0] in sizes} if sizes else set()

    def _recognise_moved_files(self, to_check: list[_FileToStore]) -> None:
        """Find the files that the catalog knows under other names, because they were moved or hard-linked."""
        places = [
            place
            for place, item in enumerate(to_check)
            if item.known_sha256 is None and not item.check.is_still_there  # (it is, if it is only verified)
        ]
        known_files = self._known_files.recognise([to_check[place].check.observed for place in places], self._keep_going)
        self._look_for_them_elsewhere(known_files.values())
        for index, known_file in known_files.items():
            place = places[index]
            explained = self._maybe_renamed_ids if known_file.can_be_chance else self._explained_version_ids
            explained.update(name.version_id for name in known_file.other_names)
            # Verifying means reading every file, also moved ones. And only reading a file downloads it. If it couldn't be read before, there or
            # here, it probably still can't, and nobody would notice that.
            places_so_far = {to_check[place].path, *(name.path for name in known_file.other_names)}
            was_not_readable = not places_so_far.isdisjoint(self._not_readable_before)
            has_to_be_read = self._verify or was_not_readable or to_check[place].check.observed.is_in_cloud
            what_for = "expected_sha256" if has_to_be_read else "known_sha256"
            to_check[place] = replace(
                to_check[place], other_names=known_file.other_names, **{what_for: known_file.sha256}
            )

    def _look_for_them_elsewhere(self, known_files: Iterable[KnownFile]) -> None:
        """Find out which files were moved from another part of the root into the scanned one. Hard links are still there, too."""
        names = (name for known_file in known_files for name in known_file.other_names)
        outside = {name.path: name.version_id for name in names if not is_within(name.folder, self._subtree)}
        if outside:
            self._known_to_be_gone.update(outside[path] for path in self._find_gone(sorted(outside)))

    def _add_to_do(self, item: _FileToStore) -> None:
        observed = item.check.observed
        if item.known_sha256 is None:
            if observed.inode and observed.links and observed.links > 1:
                if observed.identity in self._other_names:
                    self._other_names[observed.identity].append(item)
                    return
                self._other_names[observed.identity] = []
            self._files_to_read += 1
            self._bytes_to_read += observed.size
            if observed.is_in_cloud:
                self._files_to_download += 1
                self._bytes_to_download += observed.size
        elif observed.sha256 is None:  # not from an imported manifest
            self.stats.hashes_reused += 1
        self._to_do.append(item)

    def refuse_full_disk(self, folder: Path) -> None:
        """Raise an error if the files that are only in the cloud don't fit on the disk. Then none of them is downloaded."""
        free = shutil.disk_usage(folder).free
        if self._files_to_download and free < self._bytes_to_download + SPACE_TO_LEAVE:
            raise HashtrailError(
                f"{plural(self._files_to_download, 'file that is', 'files that are')} only in the cloud "
                f"{'needs' if self._files_to_download == 1 else 'need'} {format_size(self._bytes_to_download)}, but only "
                f"{format_size(free)} are free on this disk ({format_size(SPACE_TO_LEAVE)} should stay free). So nothing was "
                "downloaded. You can do it for one subfolder after the other."
            )

    def describe_downloads(self) -> str:
        """In a sentence, or "" if there were none."""
        if not self._files_downloaded:
            return ""
        count, one = self._files_downloaded, self._files_downloaded == 1
        return (
            f"{plural(count, 'file')} ({format_size(self._bytes_downloaded)}) {'was' if one else 'were'} only in the cloud, and "
            f"{'was' if one else 'were'} downloaded to be read. On this Mac, {'it takes' if one else 'they take'} space now."
        )

    def _note_vanished_folders(self) -> None:
        """Files in folders of the subtree that this scan didn't see (deleted, or skipped now) are gone."""
        for known_path in catalog_files.current_file_count_by_folder(self._db, self._root.id):
            folder_path = put_into(self._former_folder, known_path)
            if (
                not is_within(folder_path, self._subtree)
                or folder_path in self._visited_folders
                or self._lies_in_unreadable_folder(folder_path)
            ):
                continue
            version_ids = catalog_files.current_version_ids_in_folder(self._db, self._root.id, known_path)
            log.debug("folder.vanished", folder=folder_path, files=len(version_ids))
            self._removed_version_ids.extend(version_ids)
            if self._excludes.matches_any_part(folder_path):
                self._explained_version_ids.update(version_ids)

    def _lies_in_unreadable_folder(self, path: str) -> bool:
        while path:
            if path in self._unreadable_paths:
                return True
            path = path.rpartition("/")[0]  # the folder above
        return False

    def _refuse_mass_removal(self) -> None:
        if self._allow_mass_removal:
            return
        removed = set(self._removed_version_ids)
        missing = removed - self._explained_version_ids
        # Somebody can have renamed some photos of a burst. But if most files are missing, or only seem to have another name, this is
        # probably another disk.
        if not self._are_most(missing):
            missing -= self._maybe_renamed_ids
        if self._are_suspiciously_many(missing):
            # Moved files are no reason to worry, also if an earlier scan has recorded their new
            # names already, but was stopped before it could record that the old names are gone.
            missing -= {
                old_name
                for old_name, new_name in catalog_files.names_of_same_files(self._db, self._root.id)
                if new_name not in removed
            }
        if self._looks_like_a_different_folder(missing) and not self._former_folder:
            raise DifferentFolder(len(missing), self._files_known_before)
        if self._are_suspiciously_many(missing):
            raise MassRemovalRefused(len(missing), self._files_known_before)

    def _looks_like_a_different_folder(self, missing: set[int]) -> bool:
        """True if the root is said to be here now, but most of its files aren't, however few there are."""
        return self._is_new_place and self._are_most(missing)

    def _are_most(self, missing: set[int]) -> bool:
        return len(missing) > self._files_known_before / 2

    def _are_suspiciously_many(self, missing: set[int]) -> bool:
        if missing and self.stats.files_seen == 0:
            return True  # an empty folder: that's what is left of a disk that isn't mounted
        if self._looks_like_a_different_folder(missing) or (self._is_automatic and self._are_most(missing)):
            return True
        return (
            len(missing) >= MASS_REMOVAL_MIN_FILES
            and len(missing) > MASS_REMOVAL_MIN_FRACTION * self._files_known_before
        )

    # --- step 2: read ------------------------------------------------------------------------

    def read(self) -> None:
        """Work through the to-do list: hash the files in the background, and store the results."""
        for item in chain.from_iterable(findings.new_details for findings in self._findings.values()):
            self._update_details(item.check.previous.version_id, item.check.observed)
            self._keep_going()
        self._findings.clear()  # it isn't needed anymore, and can be very big
        self._reading_since = time.monotonic()
        self._work_off_list()
        if self._to_do_later:
            self._db.commit()  # so that others can see all duplicates now
            log.info("scan.duplicates_read", files_read=self._files_read, files_left=len(self._to_do_later))
            self._are_duplicates_read = True
            self._to_do, self._to_do_later = self._to_do_later, deque()
            if self._on_progress is not None:
                self._on_progress(self._progress())
            self._work_off_list()

    def read_what_is_still_listed(self) -> None:
        """Try those files once more that weren't there when they should be read, although their folder still lists them.

        Many programs save a file by deleting it, and giving another one its name. Then it is there again a moment later. But a
        network disk can also list files that it can't open, e.g. if an umlaut in the name was written in another way on the NAS.
        Nobody knows what is in them, and that has to be said.
        """
        if not self._not_there:
            return
        gone = set(self._find_gone([item.path for item in self._not_there]))
        still_listed = [item for item in self._not_there if item.path not in gone]
        self.stats.vanished -= len(still_listed)
        self._files_to_read += len(still_listed)
        self._to_do.extend(still_listed)
        self._is_second_try = True
        self._work_off_list()

    def _work_off_list(self) -> None:
        while self._to_do or self._waiting:
            if self._to_do and len(self._waiting) < self._max_files_waiting:
                self._start_next_file()
            else:
                self._store_oldest_result()
            self._keep_going()

    def _start_next_file(self) -> None:
        item = self._to_do.popleft()
        if item.known_sha256 is not None:
            self._store(item, item.known_sha256)
        else:
            self._waiting.append((item, self._hasher.submit(item.check.observed)))

    def _store_oldest_result(self) -> None:
        item, future = self._waiting[0]
        outcome = self._wait_for(future)
        self._waiting.popleft()
        self._store_outcome(item, outcome)

    def _wait_for(self, future: Future[HashOutcome]) -> HashOutcome:
        while True:
            try:
                return future.result(timeout=REPORT_PROGRESS_EVERY_SECONDS)
            except TimeoutError:
                # A big file is being read. Meanwhile, don't keep the catalog locked for others.
                self._db.commit()
                self._keep_going()

    def _store_outcome(self, item: _FileToStore, outcome: HashOutcome) -> None:
        """Store what was found out about a file by reading it, also for its other names (hard links)."""
        self._files_read += 1
        observed = item.check.observed
        other_names = self._other_names.pop(observed.identity, [])
        was_saved_since = (outcome.size, outcome.mtime_ns) != (observed.size, observed.mtime_ns)
        if other_names and outcome.error is None and was_saved_since:
            # Since the folder was listed, this name was deleted, or given to a new file. That says
            # nothing about the other names, so they have to be read themselves.
            self._to_do.extend(other_names)
            other_names = []
        if outcome.vanished and self._is_second_try:
            self._note_unreadable(item.path, NOT_FOUND)
            return
        if outcome.vanished:
            # Probably deleted since the folder was listed: the next scan records that.
            log.debug("file.vanished", path=item.path)
            self.stats.vanished += 1
            self._not_there.append(item)
            return
        if outcome.error is not None:
            reason = f"{ONLY_IN_CLOUD}, and can't be downloaded: {outcome.error}" if observed.is_in_cloud else outcome.error
            for name in (item, *other_names):
                self._note_unreadable(name.path, reason)
            return
        self.stats.files_hashed += 1
        self.stats.bytes_hashed += outcome.size
        if observed.is_in_cloud:
            self._files_downloaded += 1
            self._bytes_downloaded += outcome.size
        self.stats.hashes_reused += len(other_names)
        for name in (item, *other_names):
            if was_saved_since:
                fresh = replace(name.check.observed, size=outcome.size, mtime_ns=outcome.mtime_ns)
                name = replace(name, check=replace(name.check, observed=fresh), expected_sha256=None)
            self._store(name, outcome.sha256)

    def _store(self, item: _FileToStore, sha256: bytes) -> None:
        """Store what we learned about a file, now that its hash is known."""
        observed, previous = item.check.observed, item.check.previous
        content_id = catalog_files.get_or_create_content_id(self._db, sha256, observed.size)
        if self._verify or observed.is_in_cloud or item.check.is_still_there:  # the last one: it couldn't be read before
            expected_sha256 = item.expected_sha256
            if item.check.looks_unchanged and previous.sha256 != sha256:
                # A file that was damaged before and has its old content again was repaired, and not damaged once more.
                expected_sha256 = catalog_files.sha256_before_damage(self._db, previous.version_id)
            if expected_sha256 not in (None, sha256):
                self._note_silent_change(item.path, expected_sha256, sha256)

        if previous is None:
            self._add_version(item.folder_path, observed, content_id)
            self.stats.added += 1
            former_names = {known.version_id for known in item.other_names if known.sha256 == sha256}
            if former_names:
                self._found_again.append(former_names)
            log.debug("file.added", path=item.path)
        elif previous.content_id == content_id:
            # Same content: no new version, but maybe a new modification time.
            if observed.mtime_ns == previous.mtime_ns:
                self.stats.unchanged += 1  # it was read for a verify, or because it was replaced
            else:
                self.stats.touched += 1
            self._update_details(previous.version_id, observed)
        else:
            catalog_files.mark_versions_removed(self._db, [previous.version_id], self._scan_id)
            self._add_version(item.folder_path, observed, content_id)
            self.stats.modified += 1
            log.debug("file.modified", path=item.path)
        old_places = {known.version_id for known in item.other_names if known.sha256 == sha256} & self._known_to_be_gone
        if old_places:
            catalog_files.mark_versions_removed(self._db, old_places, self._scan_id)
            self._moved_away |= old_places

    def _add_version(self, folder_path: str, observed: ObservedFile, content_id: int) -> None:
        if folder_path not in self._folder_ids:
            self._folder_ids[folder_path] = catalog_files.get_or_create_folder_id(
                self._db, self._root.id, folder_path
            )
        catalog_files.add_file_version(
            self._db,
            self._folder_ids[folder_path],
            observed.name,
            content_id,
            observed.mtime_ns,
            observed.inode,
            observed.links,
            self._scan_id,
        )

    def _update_details(self, version_id: int, observed: ObservedFile) -> None:
        catalog_files.update_version_metadata(
            self._db, version_id, observed.mtime_ns, observed.inode, observed.links
        )

    # --- step 3: finish, or stop early -------------------------------------------------------

    def finish(self) -> None:
        """Record the removals and mark the scan as complete."""
        self._hasher.close()
        catalog_files.mark_versions_removed(self._db, self._removed_version_ids, self._scan_id)
        self._count_removed({*self._removed_version_ids, *self._moved_away})
        record_unreadable(self._db, self._root.id, self._subtree, self.unreadable, complete=True)
        own_patterns = list(self._excludes.own_patterns)  # names this scan has skipped, although they may matter
        self._finish_scan(scans.COMPLETE, {**asdict(self.stats), "own_patterns": own_patterns})

    def _finish_scan(self, status: str, stats: dict) -> None:
        origin = {"is_automatic": True} if self._is_automatic else {}
        scans.finish_scan(self._db, self._scan_id, status, {**stats, **origin})

    def _count_removed(self, removed: set[int]) -> None:
        """Note how many files are gone, and how many of these were found again in another place."""
        self.stats.removed = len(removed)
        self.stats.moved = 0
        for former_names in self._found_again:
            old_name = next((version_id for version_id in former_names if version_id in removed), None)
            if old_name is not None:
                removed.remove(old_name)  # each old name explains only one new name
                self.stats.moved += 1

    def abort(self, reason: str, was_cancelled: bool) -> None:
        """End the scan early, because something went wrong, or because somebody wanted that (`was_cancelled`).

        Everything stored so far is kept, because it is all true. But no more removals are
        recorded: a moved file could still be on the to-do list, and look lost.
        """
        self._hasher.close()
        for item, future in self._waiting:
            try:
                outcome = future.result(timeout=0)
            except Exception:
                continue  # not read, or not to its end
            self._store_outcome(item, outcome)
        self._waiting.clear()
        self._count_removed(set(self._moved_away))
        # If the root was said to be in a new place, it only is there as soon as something is read. Until then, it can be the
        # wrong folder: what is in there has nothing to do with the root.
        if not self._is_new_place or self._reading_since is not None:
            record_unreadable(self._db, self._root.id, self._subtree, self.unreadable, complete=False)
        self._finish_scan(scans.ABORTED, {**asdict(self.stats), "reason": reason, "was_cancelled": was_cancelled})

    def give_up(self, reason: str) -> None:
        """End the scan early because the catalog itself can't be written, e.g. on a full disk.

        What was stored since the last commit is lost then, and with it folders whose ids are
        remembered here. So nothing more may be stored: a file could end up in the wrong folder.
        """
        self._hasher.close()
        try:
            self._db.rollback()
            self._finish_scan(scans.ABORTED, {"reason": reason})  # the counters aren't true
        except sqlite3.Error:
            pass  # still not possible: then the next scan marks this one as aborted

    # --- notes, progress ---------------------------------------------------------------------

    def _note_unreadable(self, path: str, reason: str) -> None:
        if is_only_in_cloud(reason):
            self.stats.only_in_cloud += 1
        else:
            self.stats.errors += 1
        self.unreadable.append(UnreadablePath(path, reason))
        log.info("path.unreadable", path=path, reason=reason)

    def _note_silent_change(self, path: str, old_sha256: bytes, new_sha256: bytes) -> None:
        """Content changed, but size and modification time didn't (see module description).

        The new content is recorded like any change, since it is what the file holds now.
        The old version stays in the catalog, so copies of the old content can be found.
        """
        self.stats.silent_changes += 1
        self.silent_changes.append(SilentChange(path, old_sha256, new_sha256))
        log.info("file.silent_change", path=path, old_sha256=old_sha256.hex(), new_sha256=new_sha256.hex())

    def _keep_going(self) -> None:
        """Called all the time: stop if asked to, and save and report progress when it's time."""
        if self._should_stop is not None and self._should_stop():
            raise ScanCancelled("The scan was cancelled.")
        if self._commit_interval.is_due():
            self._db.commit()
        if self._log_interval.is_due():
            log.info("scan.progress", files_to_read=self._files_to_read, **self.stats.for_log())
        if self._on_progress is not None and self._report_interval.is_due():
            self._on_progress(self._progress())

    def _progress(self) -> ScanProgress:
        if self._reading_since is None:
            return ScanProgress(self.stats.files_seen, self._files_known_before)
        return ScanProgress(
            files_seen=self.stats.files_seen,
            files_expected=self._files_known_before,
            is_reading=True,
            files_to_read=self._files_to_read,
            bytes_to_read=self._bytes_to_read,
            files_read=self._files_read,
            bytes_read=self._hasher.bytes_read,
            seconds_reading=time.monotonic() - self._reading_since,
            current_file=self._waiting[0][0].path if self._waiting else None,
            are_duplicates_read=self._are_duplicates_read,
        )
