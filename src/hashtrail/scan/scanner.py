"""Scanning a folder: on this computer (the walker feeds the recorder), or over SSH."""

import os
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path, PurePath, PurePosixPath

import structlog

from hashtrail.catalog.database import about_one_moment
from hashtrail.catalog.files import count_current_files
from hashtrail.catalog.lock import catalog_lock
from hashtrail.catalog.lookalikes import find_lookalike_roots
from hashtrail.catalog.roots import (
    Root,
    extend_root,
    get_root,
    is_connected,
    is_gone,
    list_roots,
    relocate_root,
    require_root,
)
from hashtrail.catalog.scans import latest_scan_start
from hashtrail.catalog.unreadable import known_but_unreadable
from hashtrail.errors import HashtrailError
from hashtrail.paths import location
from hashtrail.remote.connection import (
    RemoteConnection,
    RemoteFolderNotFound,
    SshSettings,
    is_ssh_address,
    parse_ssh_address,
)
from hashtrail.remote.helper import find_gone, folder_is_gone, has_content
from hashtrail.scan.excludes import own_files, rules_for_root
from hashtrail.scan.recorder import ProgressCallback, record_snapshot
from hashtrail.scan.results import FolderIsGone, NoLongerDue, ScanResult
from hashtrail.scan.schedule import is_due, last_try
from hashtrail.scan.targets import (
    FolderNotFound,
    ScanTarget,
    find_root_containing,
    local_path,
    path_as_on_disk,
    path_in_root,
    resolve_scan_target,
)
from hashtrail.scan.walker import walk_folders
from hashtrail.steps import StopCheck

log = structlog.get_logger(__name__)


def scan_address(
    db: sqlite3.Connection,
    address: str,
    *,
    root_name: str | None = None,
    allow_relocation: bool = False,
    also_exclude: Sequence[str] = (),
    use_default_excludes: bool | None = None,
    jobs: int = 4,
    verify: bool = False,
    allow_mass_removal: bool = False,
    root_must_exist: bool = False,
    is_automatic: bool = False,
    download: bool = False,
    on_progress: ProgressCallback | None = None,
    should_stop: StopCheck | None = None,
    ssh: SshSettings = SshSettings(),
) -> ScanResult:
    """Scan a folder on this computer, or one on another machine given as ssh://HOST/PATH.

    The root is found or created as described in `resolve_scan_target`. If a folder that was
    scanned before has been deleted, `allow_mass_removal` records that all of its files are gone.
    `also_exclude` are more patterns of names to skip in this root, and
    `use_default_excludes` switches the default patterns on or off. Both are remembered
    for all later scans of the root.
    `root_must_exist` is for scanning the root `root_name` again: if it was removed in the meantime, e.g. by
    another program, that is an error. Otherwise, it would come back as a new one.
    `download` also reads files that are only in the cloud, so macOS downloads them. That is only possible on this computer.
    `is_automatic` is for a root that is due. If it isn't anymore, that is the error NoLongerDue.
    For the other options see `record_snapshot`. `ssh` is only used for ssh:// addresses.
    """
    record_options = {
        "kind": "verify" if verify else "scan",
        "jobs": jobs,
        "verify": verify,
        "allow_mass_removal": allow_mass_removal,
        "is_automatic": is_automatic,
        "on_progress": on_progress,
        "should_stop": should_stop,
    }
    with catalog_lock(db):
        if is_automatic:
            _refuse_if_not_due(db, root_name or "")
        elif root_must_exist:
            require_root(db, root_name or "")
        if not is_ssh_address(address):
            folder = path_as_on_disk(local_path(address))
            if not os.path.isdir(folder):
                error = FolderNotFound(folder, _root_at(db, folder))
                return _record_deleted_folder(
                    db, folder, None, root_name, str(folder), folder_is_gone(str(folder)), error, record_options
                )
            target = resolve_scan_target(db, folder, root_name, allow_relocation)
            excludes = rules_for_root(db, target.root, also_exclude, use_default_excludes)
            listings = walk_folders(folder, target.subtree, excludes, skip_files=own_files(db), include_cloud=download)
            is_first_scan = _was_never_scanned(db, target.root)
            unreadable_before = known_but_unreadable(db, target.root.id)
            left_behind = _folder_left_behind(db, target)
            result = record_snapshot(
                db,
                target.root,
                target.subtree,
                listings,
                source=str(folder),
                excludes=excludes,
                before_reading=lambda: _store_new_place(db, target),
                is_new_place=target.is_relocated,
                former_folder=target.former_folder,
                is_still_there=lambda: has_content(folder),
                find_gone=lambda paths: find_gone(str(target.root.path), paths),
                download_to=folder if download else None,
                **record_options,
            )
            if left_behind is not None:
                result = replace(result, notes=(*result.notes, _left_behind_note(target.root.name, left_behind)))
        elif download:
            raise HashtrailError("Files in the cloud can only be downloaded on this computer, not on another machine.")
        else:
            ssh_address = parse_ssh_address(address)
            with RemoteConnection(ssh_address, ssh, should_stop or (lambda: False)) as remote:
                try:
                    folder = remote.real_folder(ssh_address.path)
                except RemoteFolderNotFound as error:
                    host = ssh_address.host_label
                    return _record_deleted_folder(
                        db, error.folder, host, root_name, f"{host}{error.folder}", error.is_gone, error, record_options
                    )
                target = resolve_scan_target(db, folder, root_name, allow_relocation, host=ssh_address.host_label)
                excludes = rules_for_root(db, target.root, also_exclude, use_default_excludes)
                is_first_scan = _was_never_scanned(db, target.root)
                unreadable_before = known_but_unreadable(db, target.root.id)
                result = record_snapshot(
                    db,
                    target.root,
                    target.subtree,
                    remote.walk(PurePosixPath(folder), target.subtree, excludes, jobs),
                    source=f"{ssh_address.host_label}{folder}",
                    hasher=remote.hasher(),
                    excludes=excludes,
                    before_reading=lambda: _store_new_place(db, target),
                    is_new_place=target.is_relocated,
                    former_folder=target.former_folder,
                    is_still_there=lambda: remote.has_content(ssh_address.path),
                    find_gone=lambda paths: remote.find_gone(target.root.path, paths),
                    **record_options,
                )
        no_longer_readable = known_but_unreadable(db, target.root.id) - unreadable_before
        result = replace(result, no_longer_readable=len(no_longer_readable))
        if is_first_scan:
            lookalikes = find_lookalike_roots(db, target.root)
            result = replace(result, notes=(*result.notes, *map(_lookalike_note, lookalikes)))
        return result


def _refuse_if_not_due(db: sqlite3.Connection, root_name: str) -> None:
    """Raise an error if the root isn't there anymore, or isn't due. To be called while the catalog is locked."""
    root = next((root for root in list_roots(db) if root.name == root_name), None)
    if root is None or not is_due(db, root):
        raise NoLongerDue(root_name)


def _folder_left_behind(db: sqlite3.Connection, target: ScanTarget) -> Path | None:
    """If a root is said to be in a new place: its folder so far, if that is still there.

    Then the new one is probably a copy, and not the same folder in another place.
    """
    if not target.is_relocated or target.former_folder:
        return None
    former_root = require_root(db, target.root.name)  # the new place isn't stored yet
    if not is_connected(former_root) or not has_content(former_root.path):
        return None
    return None if os.path.samefile(former_root.path, target.folder) else former_root.path


def _left_behind_note(root_name: str, folder: Path) -> str:
    return (
        f"{folder}, where {root_name} was before, is still there. If that is another copy, it isn't in the catalog "
        "anymore: scan it again, under a name of its own."
    )


def _root_at(db: sqlite3.Connection, folder: PurePath) -> Root | None:
    """The root whose own folder is `folder`."""
    root = find_root_containing(db, folder)
    return root if root is not None and path_in_root(folder, root.path) == "" else None


def _record_deleted_folder(
    db: sqlite3.Connection,
    folder: PurePath,
    host: str | None,
    root_name: str | None,
    source: str,
    folder_is_gone: bool,
    not_found: HashtrailError,
    record_options: dict,
) -> ScanResult:
    """Record that a whole folder of a root, or the root's own folder, was deleted: all of its files are gone.

    Without that, they would count as copies of other files forever. As nothing is left to look at, the
    user has to confirm it (`allow_mass_removal`). If it isn't sure that the folder was deleted, or if
    the catalog doesn't know any files in it, that is the error `not_found`.
    """
    root = find_root_containing(db, folder, host)
    is_other_root = root_name is not None and get_root(db, root_name) != root
    if root is None or is_other_root or not folder_is_gone:
        raise not_found
    subtree = path_in_root(folder, root.path)
    known_count = count_current_files(db, root.id, subtree)
    if known_count == 0:
        raise not_found
    if not record_options["allow_mass_removal"]:
        raise FolderIsGone(folder, location(root.name, subtree) if subtree else root.name, root.name, known_count)
    return record_snapshot(db, root, subtree, [], source=source, **record_options)


@dataclass(frozen=True)
class RootsToScan:
    """All scanned roots, by whether they can be scanned again now."""

    connected: list[Root]  # also those on other machines: only trying it can tell
    not_connected: list[Root]  # their disk isn't connected
    gone: list[Root]  # their folder was deleted or moved away, and that isn't recorded yet

    @property
    def are_none(self) -> bool:
        return not (self.connected or self.not_connected or self.gone)


@about_one_moment
def roots_to_scan_again(db: sqlite3.Connection, only_due: bool = False) -> RootsToScan:
    """`only_due`: only those that are due, according to their schedules (see scan/schedule.py).

    Those come first whose last try is the longest time ago. Otherwise, a root whose scan takes so long that
    it is interrupted every day would keep all others from being scanned.
    """
    roots = RootsToScan([], [], [])
    for root in list_roots(db):
        if only_due and not is_due(db, root):
            continue
        if root.is_remote or is_connected(root):
            roots.connected.append(root)
        elif is_gone(root):
            if count_current_files(db, root.id) > 0:
                roots.gone.append(root)
        elif not root.is_imported:
            roots.not_connected.append(root)
    if only_due:
        roots.connected.sort(key=lambda root: last_try(db, root))
    return roots


def _was_never_scanned(db: sqlite3.Connection, root: Root) -> bool:
    """True if no scan of the root got to its end yet."""
    return latest_scan_start(db, root.id, only_complete=True) is None


def _store_new_place(db: sqlite3.Connection, target: ScanTarget) -> None:
    """Remember where a relocated root is now.

    Only done when the scan has looked at the new folder and found the root's files there.
    If most of them are missing, it is probably the wrong folder, and the root stays where it was.
    """
    root = target.root
    if target.former_folder:
        extend_root(db, root, root.path, root.host, target.former_folder)
        log.info("root.extended", root=root.name, new_folder=root.address, former_folder=target.former_folder)
    elif target.is_relocated:
        relocate_root(db, root, root.path, root.host)
        log.info("root.relocated", root=root.name, new_folder=root.address)


def _lookalike_note(name: str) -> str:
    return (
        f"This looks like the same folder as root {name!r}, reached in another way. If it is, every file "
        "would count as its own backup: remove one of the two roots from the catalog. (If it is a cloned "
        "disk, all is well: its files count as copies as long as both disks are connected.)"
    )

