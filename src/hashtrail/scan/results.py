"""What a scan reports: its counters, its result, and why it may have stopped."""

import shlex
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import PurePath

from hashtrail.catalog.unreadable import UnreadablePath
from hashtrail.errors import HashtrailError
from hashtrail.paths import location
from hashtrail.steps import StopCheck
from hashtrail.units import format_duration, format_size, plural

NAMES_TO_MENTION = 3


@dataclass
class ScanStats:
    """Counters of one scan. They are stored with the scan and logged when it ends."""

    folders: int = 0
    files_seen: int = 0
    unchanged: int = 0  # same size and modification time: not read again
    added: int = 0
    modified: int = 0
    touched: int = 0  # modification time changed, content didn't: no new version
    removed: int = 0
    moved: int = 0  # recognised under a new name; each one is also in `added` and in `removed`
    files_hashed: int = 0
    bytes_hashed: int = 0
    hashes_reused: int = 0  # moved, renamed or hardlinked files, recognised by their inode
    errors: int = 0  # files and folders that couldn't be read
    only_in_cloud: int = 0  # files that weren't read, because that would download them (once part of `errors`)
    vanished: int = 0  # files that weren't there anymore when they should be read
    silent_changes: int = 0  # changed content, same size and modification time. Mostly, only a verify can find that
    # What was left out on purpose: {the pattern, or another reason: [how many folders, how many files]}. Nobody has looked into the folders.
    skipped: dict[str, list[int]] = field(default_factory=dict)

    def note_skipped(self, reason: str, is_folder: bool) -> None:
        self.skipped.setdefault(reason, [0, 0])[0 if is_folder else 1] += 1

    def for_log(self) -> dict[str, int]:
        """The counters, as they are logged. There, `errors` has the name of the entries that it counts.

        These are called "path.unreadable". Whoever saw "errors=3" and searched for that didn't find them.
        """
        counters = {"unreadable" if name == "errors" else name: count for name, count in asdict(self).items() if name != "skipped"}
        folders, files = count_skipped(self.skipped)
        return {**counters, "skipped_folders": folders, "skipped_files": files}

    def describe(self) -> str:
        """The result in words, e.g. "3 new, 1 changed, 120 unchanged files; read 5.6 MB"."""
        counts = {
            "new": self.added - self.moved,
            "changed": self.modified,
            "moved": self.moved,
            "removed": self.removed - self.moved,
            "unchanged": self.unchanged + self.touched,
        }
        parts = [f"{count:,} {word}" for word, count in counts.items() if count]
        if not parts:
            return "no files read" if self.errors or self.only_in_cloud else "no files found"
        text = ", ".join(parts) + (" file" if sum(counts.values()) == 1 else " files")
        return f"{text}; read {format_size(self.bytes_hashed)}" if self.files_hashed else text


def count_skipped(skipped: Mapping[str, Sequence[int]]) -> tuple[int, int]:
    """How many folders and files altogether (see ScanStats.skipped)."""
    return sum(folders for folders, _ in skipped.values()), sum(files for _, files in skipped.values())


def describe_skipped(skipped: Mapping[str, Sequence[int]]) -> str:
    """In words, e.g. "Skipped on purpose: 2 folders and 14 files (.DS_Store, @eaDir)". "" if nothing was skipped."""
    folders, files = count_skipped(skipped)
    counts = [plural(count, word) for count, word in ((folders, "folder"), (files, "file")) if count]
    if not counts:
        return ""
    names = sorted(skipped, key=lambda name: (-sum(skipped[name]), name))
    more = f" and {len(names) - NAMES_TO_MENTION:,} more" if len(names) > NAMES_TO_MENTION else ""
    return f"Skipped on purpose: {' and '.join(counts)} ({', '.join(names[:NAMES_TO_MENTION])}{more})"


@dataclass(frozen=True)
class SilentChange:
    """A file whose content changed without a new modification time (found by a verify)."""

    path: str
    old_sha256: bytes  # copies of this content elsewhere may still be intact
    new_sha256: bytes


@dataclass(frozen=True)
class ScanResult:
    """What came of a scan or an import, for the user."""

    scan_id: int
    root_name: str
    source: str  # the scanned folder, or the imported manifest
    stats: ScanStats
    unreadable: tuple[UnreadablePath, ...] = ()
    silent_changes: tuple[SilentChange, ...] = ()
    notes: tuple[str, ...] = ()  # anything else the user should know, in plain words
    no_longer_readable: int = 0  # how many of `unreadable` an earlier scan could read: maybe the disk is failing
    subtree: str = ""  # the folder in the root that was scanned ("": all of it)

    @property
    def label(self) -> str:
        """What was scanned. If it was only a folder in the root, nobody must think that it was all of it."""
        return location(self.root_name, self.subtree) if self.subtree else self.root_name


class MassRemovalRefused(HashtrailError):
    """The scan would mark suspiciously many files as removed. Nothing was removed."""

    def __init__(self, removal_count: int, known_count: int, message: str = "", command_hint: str = ""):
        self.removal_count = removal_count
        self.known_count = known_count
        super().__init__(
            message
            or f"{removal_count:,} of {known_count:,} files are missing. That looks like a mistake: is the disk "
            "or share connected, and the folder complete? The catalog still has all of these files.",
            command_hint or "If they really are gone, scan again with --allow-mass-removal.",
        )


class DifferentFolder(MassRemovalRefused):
    """The folder is said to be the new place of a root, but most of the root's files aren't there."""

    def __init__(self, removal_count: int, known_count: int):
        super().__init__(
            removal_count,
            known_count,
            f"{removal_count:,} of {known_count:,} files aren't in the new place, so it looks like a different "
            "folder. Nothing was changed in the catalog.",
            "If it is a different one, give it a name of its own, without --moved.\n"
            "If it is the right one, and these files really are gone, scan again with --allow-mass-removal.",
        )


class FolderIsGone(MassRemovalRefused):
    """The folder to scan was deleted or moved away. Nothing was recorded yet."""

    def __init__(self, folder: PurePath, place: str, root_name: str, known_count: int):
        super().__init__(
            known_count,
            known_count,
            f"{folder} doesn't exist anymore, but the catalog still has its {plural(known_count, 'file')}.",
            f"If you deleted it, record that with: hashtrail scan {shlex.quote(place)} --allow-mass-removal\n"
            f"If it is somewhere else now: hashtrail scan NEW_FOLDER --root {shlex.quote(root_name)} --moved",
        )


class FolderDisappeared(HashtrailError):
    """The folder was there when the scan began, but not at its end: probably its disk was unplugged."""

    def __init__(self, source: str):
        super().__init__(
            f"{source} disappeared during the scan. Was the disk or share disconnected? Everything read so far is "
            "kept: scan again to continue."
        )


class NoLongerDue(HashtrailError):
    """An automatic scan isn't wanted anymore. That can change between deciding on it and starting it."""

    def __init__(self, root_name: str):
        super().__init__(
            f"An automatic scan of {root_name} isn't due anymore: another program has scanned it, or it has another "
            "schedule or name now, or was removed."
        )


class ScanCancelled(HashtrailError):
    """The scan was stopped on request, e.g. with the Cancel button of the GUI."""


class TimeIsUp(ScanCancelled):
    """The scan was stopped because the time is over that the user gave it."""


def how_it_goes_on(verify: bool) -> str:
    """What the next scan does after one that was stopped."""
    if verify:  # it reads everything, whatever was read before
        return "The next verify begins from the start. To verify a big root in several parts, do one folder after the other."
    return "The next scan goes on from there."


@contextmanager
def time_limit(seconds: float | None, should_stop: StopCheck = lambda: False, verify: bool = False) -> Iterator[Callable[[], bool]]:
    """Gives a scan so much time, and not more. Yields what to pass as its `should_stop`. None: no limit.

    A scan that is stopped keeps everything it has read, so the next one goes on from there: a big disk can be read in several nights. But
    not if it is a `verify`.
    """
    end = float("inf") if seconds is None else time.monotonic() + seconds
    is_late = False

    def stop() -> bool:
        nonlocal is_late
        is_late = time.monotonic() >= end
        return is_late or should_stop()

    try:
        yield stop
    except ScanCancelled as error:
        if not is_late or isinstance(error, TimeIsUp):
            raise
        raise TimeIsUp(f"Stopped after {format_duration(seconds or 0)}, as you wanted. {how_it_goes_on(verify)}") from error
