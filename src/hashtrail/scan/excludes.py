"""Which files and folders are skipped.

Patterns are matched against single names (not whole paths), with shell wildcards
(`*`, `?`, `[abc]`), ignoring upper/lower case: "Thumbs.db" also matches "thumbs.db".
An excluded folder is skipped together with everything inside it. It also doesn't matter how
umlauts are written (see paths.catalog_name).

Every root remembers its rules in the catalog, so all scans of it skip the same names.
"""

import fnmatch
import json
import os
import re
import sqlite3
import unicodedata
from collections.abc import Collection, Iterable
from functools import cached_property

from hashtrail.catalog.database import catalog_file
from hashtrail.catalog.lock import lock_file_for
from hashtrail.catalog.roots import Root, set_root_excludes
from hashtrail.scan.targets import path_as_on_disk
from hashtrail.settings import (
    background_error_file_for,
    background_status_file_for,
    backup_folders_next_to,
    backup_status_file_for,
    log_file_for,
    notification_file_for,
    request_file_for,
    window_lock_file_for,
)

DEFAULT_EXCLUDE_PATTERNS = (
    # NAS housekeeping: thumbnails, recycle bins, snapshots
    ".@__thumb",  # QNAP thumbnails
    "@Recycle",  # QNAP recycle bin
    "@Recently-Snapshot",  # QNAP snapshots
    "#recycle",  # Synology recycle bin
    "#snapshot",  # Synology snapshots
    "@eaDir",  # Synology thumbnails and metadata
    ".zfs",  # ZFS snapshots, if made visible
    # macOS
    ".DS_Store",
    ".Trash",
    "._*",  # AppleDouble files that carry Mac metadata on non-Mac disks
    ".Spotlight-V100",
    ".Trashes",
    ".fseventsd",
    ".TemporaryItems",
    ".DocumentRevisions-V100",
    # Windows
    "Thumbs.db",
    "desktop.ini",
    "$RECYCLE.BIN",
    "System Volume Information",
    # Linux
    ".Trash-*",
    "lost+found",
    # hashtrail's own catalog
    ".hashtrail",
)


# Whatever is in one of these folders can be gone tomorrow, so it is no backup: somebody empties the recycle bin, old snapshots and versions are
# deleted, and a system cleans up its caches.
FOLDERS_THAT_DO_NOT_LAST = (
    # recycle bins: of a Mac, Linux, Windows, QNAP, Synology, Samba (e.g. on TrueNAS), Unraid, Buffalo, Nextcloud
    ".Trash", ".Trashes", ".Trash-*", ".local/share/Trash", "$RECYCLE.BIN", "RECYCLER", "RECYCLED", "@Recycle", "#recycle", ".recycle",
    ".Recycle.Bin", "trashbox", "files_trashbin",
    # snapshots: of QNAP, Synology, ZFS, Btrfs, NetApp, and of old Macs
    "@Recently-Snapshot", "#snapshot", ".zfs", ".snapshots", ".snapshot", "~snapshot", ".MobileBackups",
    # former versions: of Syncthing, Resilio Sync, Nextcloud
    ".stversions", ".sync/Archive", "files_versions",
    # caches
    "Library/Caches", ".cache", ".dropbox.cache",
)  # fmt: skip


# Scans skip these, too. But there can be something in them that nobody wants to lose, so whoever is about to delete a folder has to know.
_NOT_ONLY_CLUTTER = {
    ".hashtrail": "it belongs to another hashtrail, e.g. of a former computer, and has its whole history. Scans skip it, so look at it yourself",
    "lost+found": "Linux has put files there that it has found after a crash. Scans skip them, so look at them yourself",
}


def why_not_only_clutter(folder: str, own_files: Collection[str]) -> str:
    """Why nobody should delete this folder (its path) without having a look, although scans skip it. "" if there is no reason.

    Not if it has files of this hashtrail (see `own_files`): whoever asks has to know about those anyway.
    """
    reason = _NOT_ONLY_CLUTTER.get(os.path.basename(folder).lower(), "")
    if not reason or any(file.startswith(f"{folder}/") for file in own_files):
        return ""
    try:
        return reason if os.listdir(folder) else ""
    except OSError:  # on every disk of Linux, there is a folder "lost+found", which only root can read. Mostly, it is empty
        return ""


def _somewhere_in_path(*patterns: str) -> re.Pattern[str]:
    names = "|".join(re.escape(pattern).replace(r"\*", "[^/]*") for pattern in patterns)
    return re.compile(f"(?:^|/)(?:{names})(?:/|$)", re.IGNORECASE)


_DOES_NOT_LAST = _somewhere_in_path(*FOLDERS_THAT_DO_NOT_LAST)
_TIME_MACHINE = re.compile(
    r"(?:^|/)(?:[^/]+\.backupdb|\.timemachine|\d{4}-\d\d-\d\d-\d{6}\.(?:backup|previous|interrupted|inprogress))(?:/|$)", re.IGNORECASE
)


def can_be_gone_tomorrow(folder: str) -> bool:
    """True if a folder (its path, separated by "/") is a recycle bin, a snapshot, a cache or the like, or lies in one.

    Usually, scans skip the most common ones. But the user can have switched that off, or have scanned a recycle bin as a root.
    """
    return _DOES_NOT_LAST.search(folder) is not None


def is_in_time_machine(folder: str) -> bool:
    """True if a folder lies in a backup that Time Machine has made.

    That is a good backup of what is on the Mac. But it deletes the oldest ones by itself when its disk is full. So what was deleted
    from the Mac is gone there some day, too, and nobody notices.
    """
    return _TIME_MACHINE.search(folder) is not None


class ExcludeRules:
    """Which names to skip: the default patterns (unless switched off), plus own patterns."""

    def __init__(self, own_patterns: Iterable[str] = (), use_defaults: bool = True):
        self.own_patterns = tuple(dict.fromkeys(own_patterns))  # without repetitions
        self.use_defaults = use_defaults
        patterns = (*(DEFAULT_EXCLUDE_PATTERNS if use_defaults else ()), *self.own_patterns)
        self.patterns = tuple(unicodedata.normalize("NFC", pattern) for pattern in patterns)
        # One combined regular expression is much faster than testing each pattern.
        # "(?!)" never matches: that's what an empty list of patterns should do.
        combined = "|".join(fnmatch.translate(pattern) for pattern in self.patterns) or "(?!)"
        self._regex = re.compile(combined, re.IGNORECASE)

    def matches(self, name: str) -> bool:
        """True if a file or folder with this name is skipped."""
        return self._regex.match(unicodedata.normalize("NFC", name)) is not None

    def pattern_for(self, name: str) -> str:
        """The pattern because of which this name is skipped. "" if it isn't."""
        normal_name = unicodedata.normalize("NFC", name)
        if self._regex.match(normal_name) is None:
            return ""
        return next(pattern for pattern, regex in self._one_by_one if regex.match(normal_name))

    @cached_property
    def _one_by_one(self) -> list[tuple[str, re.Pattern[str]]]:
        return [(pattern, re.compile(fnmatch.translate(pattern), re.IGNORECASE)) for pattern in self.patterns]

    def matches_any_part(self, path: str) -> bool:
        """True if any part of a "/"-separated path is skipped (the file or a folder above it)."""
        return any(self.matches(part) for part in path.split("/"))

    def changed(self, also_exclude: Iterable[str] = (), use_defaults: bool | None = None) -> "ExcludeRules":
        """These rules with more own patterns, and with the defaults switched on or off (None: as they are)."""
        return ExcludeRules(
            (*self.own_patterns, *also_exclude), self.use_defaults if use_defaults is None else use_defaults
        )

    def to_text(self) -> str | None:
        """The rules as text, to store them with a root. None if they are just the defaults."""
        if self.use_defaults and not self.own_patterns:
            return None
        return json.dumps({"own_patterns": self.own_patterns, "use_defaults": self.use_defaults})

    @classmethod
    def from_text(cls, text: str | None) -> "ExcludeRules":
        return cls(**json.loads(text)) if text else cls()


def rules_for_root(
    db: sqlite3.Connection,
    root: Root,
    also_exclude: Iterable[str] = (),
    use_defaults: bool | None = None,
) -> ExcludeRules:
    """The root's rules, after making the requested changes to them (see ExcludeRules.changed).

    The changes are remembered in the catalog, for all later scans of the root.
    """
    remembered = ExcludeRules.from_text(root.excludes)
    rules = remembered.changed(also_exclude, use_defaults)
    if rules.to_text() != remembered.to_text():
        set_root_excludes(db, root, rules.to_text())
    return rules


def own_files(db: sqlite3.Connection) -> set[str]:
    """The paths of hashtrail's own files, and of its folders with backups. They change by themselves, so scans skip them."""
    catalog = path_as_on_disk(catalog_file(db))
    files = [catalog, lock_file_for(catalog), log_file_for(catalog)]
    files += [background_status_file_for(catalog), background_error_file_for(catalog)]
    files += [backup_status_file_for(catalog), *backup_folders_next_to(catalog), notification_file_for(catalog)]
    files += [request_file_for(catalog), window_lock_file_for(catalog)]
    files += [catalog.with_name(catalog.name + suffix) for suffix in ("-wal", "-shm")]  # SQLite's helpers
    return {str(file) for file in files}
