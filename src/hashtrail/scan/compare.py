"""Comparing one folder's listing with what the catalog knows about that folder.

Pure logic without database access, so it is easy to test and to reason about.
"""

from collections.abc import Collection
from dataclasses import dataclass, field

from hashtrail.catalog.files import CatalogFile
from hashtrail.scan.listing import FolderListing, ObservedFile


@dataclass(frozen=True, slots=True)
class FileToCheck:
    """A file whose hash is needed to know whether (and how) it changed."""

    observed: ObservedFile
    previous: CatalogFile | None  # the catalog's current version at this path, if any

    @property
    def looks_unchanged(self) -> bool:
        """True if the file has the same size and modification time as before."""
        return self.previous is not None and looks_unchanged(self.observed, self.previous)

    @property
    def is_still_there(self) -> bool:
        """True if this seems to be the very file that was at this path before, unchanged."""
        return self.looks_unchanged and not self.has_new_inode

    @property
    def has_new_inode(self) -> bool:
        """True if there is another file at this path than before, even if size and time are the same.

        Or its disk doesn't give its files fixed numbers. For an empty file it doesn't matter.
        """
        if self.previous is None or self.previous.inode is None or self.observed.inode is None:
            return False
        return self.previous.inode != self.observed.inode and self.observed.size != 0


@dataclass
class FolderComparison:
    """What is different in one folder, compared with the catalog."""

    unchanged_count: int = 0
    # Unchanged files whose inode or number of hard links is different now.
    new_details: list[FileToCheck] = field(default_factory=list)
    unchanged_links: list[FileToCheck] = field(default_factory=list)  # unchanged files with several names
    to_check: list[FileToCheck] = field(default_factory=list)  # new, or possibly changed
    removed: list[CatalogFile] = field(default_factory=list)  # no longer in the folder
    # Two names on disk that are the same in the catalog (they differ only in how an umlaut
    # is written): the first one is recorded, the others are listed here.
    name_clashes: list[str] = field(default_factory=list)


def compare_folder(
    listing: FolderListing, catalog_files: dict[str, CatalogFile], verify: bool = False, not_readable: Collection[str] = ()
) -> FolderComparison:
    """Sort the files of a folder listing into unchanged, to check, and removed.

    With `verify`, no file counts as unchanged: every file is checked by its hash. So is one that is only in the cloud, if
    the user wants to download those: that happens when it is read. And so are those with the names `not_readable`: the last scan
    couldn't read them, and only reading them can tell whether that is over.
    """
    result = FolderComparison()
    not_seen_yet = dict(catalog_files)
    names_seen = set()
    for observed in listing.files:
        if observed.name in names_seen:
            result.name_clashes.append(observed.name)
            continue
        names_seen.add(observed.name)
        previous = not_seen_yet.pop(observed.name, None)
        has_to_be_read = verify or observed.is_in_cloud or observed.name in not_readable
        if previous is None or has_to_be_read or not looks_unchanged(observed, previous):
            result.to_check.append(FileToCheck(observed, previous))
            continue
        result.unchanged_count += 1
        if observed.inode is not None and (observed.inode, observed.links) != (previous.inode, previous.links):
            result.new_details.append(FileToCheck(observed, previous))
        if observed.links is not None and observed.links > 1:
            result.unchanged_links.append(FileToCheck(observed, previous))

    # A file we saw but can't read is not removed; we just don't know its state.
    for name in listing.unreadable:
        not_seen_yet.pop(name, None)
    result.removed = list(not_seen_yet.values())
    return result


def looks_unchanged(observed: ObservedFile, previous: CatalogFile) -> bool:
    if observed.sha256 is not None:
        # The hash is already known (imported manifest): compare it directly.
        return observed.sha256 == previous.sha256
    # Read from disk: like rsync and backup tools, trust size and modification time.
    # An unknown mtime (e.g. the file was imported earlier) means the file must be hashed.
    return (
        previous.mtime_ns is not None
        and observed.mtime_ns == previous.mtime_ns
        and observed.size == previous.size
    )
