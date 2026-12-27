"""Listing a folder tree on disk, one folder at a time."""

import os
from collections.abc import Collection, Iterator
from pathlib import Path

from hashtrail.catalog.unreadable import ONLY_IN_CLOUD
from hashtrail.paths import catalog_name, join
from hashtrail.remote.helper import InodeNumbers  # so both count alike, here and on other machines
from hashtrail.scan.excludes import ExcludeRules
from hashtrail.scan.listing import FolderListing, file_on_disk

# A flag of macOS: the file is only in the cloud (in iCloud, or another one such as Dropbox). Reading it would
# download it.
SF_DATALESS = 0x40000000


def walk_folders(
    top: Path, top_path: str, excludes: ExcludeRules, skip_files: Collection[str] = (), include_cloud: bool = False
) -> Iterator[FolderListing]:
    """Yield a listing for `top` and for every folder below it.

    `top_path` is the catalog path of `top` ("" when a whole root is scanned).
    Folders come depth-first in alphabetical order. Symbolic links, special files
    (sockets, devices, ...), excluded names and `skip_files` (full paths) are left out.
    A folder that can't be read is yielded with an `error`: its content is unknown, not gone.
    Files that are only in the cloud count as unreadable, because reading them would download them. With
    `include_cloud`, they are listed as files, and marked.
    """
    depth = len(top_path.split("/")) if top_path else 0
    inode_numbers = InodeNumbers(root_folder=str(top.parents[depth - 1] if depth else top))
    # (folder on disk, its catalog path); a stack instead of recursion, so deep trees are fine
    folders_to_visit = [(top, top_path)]
    while folders_to_visit:
        folder_on_disk, folder_path = folders_to_visit.pop()
        listing = FolderListing(folder_path)
        try:
            subfolders = _list_folder(folder_on_disk, listing, excludes, skip_files, inode_numbers, include_cloud)
        except OSError as error:
            yield FolderListing(folder_path, error=error.strerror or str(error))
            continue
        yield listing
        # Reversed, so that taking them from the end of the stack goes alphabetically.
        folders_to_visit.extend(reversed(subfolders))


def _list_folder(
    folder_on_disk: Path,
    listing: FolderListing,
    excludes: ExcludeRules,
    skip_files: Collection[str],
    inode_numbers: InodeNumbers,
    include_cloud: bool,
) -> list[tuple[Path, str]]:
    """Put the files of one folder into `listing`. Returns its subfolders, to visit later."""
    subfolders = []
    with os.scandir(folder_on_disk) as entries:
        for entry in sorted(entries, key=lambda entry: entry.name):
            if excludes.matches(entry.name) or entry.path in skip_files:
                continue
            name = catalog_name(entry.name)
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    subfolders.append((Path(entry.path), join(listing.path, name)))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue  # socket, named pipe, device, ...
                stat = entry.stat(follow_symlinks=False)
            except OSError as error:
                listing.unreadable[name] = error.strerror or str(error)
                continue
            is_in_cloud = bool(getattr(stat, "st_flags", 0) & SF_DATALESS)
            if is_in_cloud and not include_cloud:
                listing.unreadable[name] = f"{ONLY_IN_CLOUD}, not on this Mac"
                continue
            inode = inode_numbers.unique(stat, str(folder_on_disk))
            listing.disk = inode_numbers.place_of_disk(stat, str(folder_on_disk))
            listing.files.append(
                file_on_disk(
                    entry.name, folder_on_disk, stat.st_size, stat.st_mtime_ns, inode, stat.st_nlink, is_in_cloud
                )
            )
    return subfolders
