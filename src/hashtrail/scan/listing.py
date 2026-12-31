"""What a scan sees: the files of one folder, read from disk or from an imported manifest."""

from dataclasses import dataclass, field
from pathlib import PurePath
from typing import NamedTuple

from hashtrail.catalog.sql import to_sqlite_integer
from hashtrail.paths import catalog_name

# What usually makes two names the same file: inode, size and modification time. (But see scan/known_files.py.)
FileIdentity = tuple[int, int, int]
SizeAndTime = tuple[int, int]


@dataclass(frozen=True, slots=True)
class ObservedFile:
    """A file as seen in a folder listing. A scan can hold very many of these in memory."""

    name: str  # file name as stored in the catalog (see paths.catalog_name)
    size: int | None  # in bytes; None if unknown (imported manifests)
    mtime_ns: int | None  # modification time in nanoseconds; None if unknown
    inode: int | None  # None if unknown
    links: int | None = None  # number of names (hard links) the file has; None if unknown
    folder_on_disk: PurePath | None = None  # where the file is; None for imported manifests
    name_on_disk: str | None = None  # only set if the name on disk is written differently
    sha256: bytes | None = None  # the hash, if it is already known (imported manifests)
    is_in_cloud: bool = False  # it isn't on the disk yet: reading it downloads it, and the user wants that
    touched_ns: int = 0  # when anything about it was changed, also its name, rights or tags. 0 if unknown, or if nobody has asked for it

    @property
    def disk_path(self) -> PurePath:
        """Where to read the file (on the other machine, for a scan over SSH)."""
        return self.folder_on_disk / (self.name_on_disk or self.name)

    @property
    def identity(self) -> FileIdentity:
        return self.inode, self.size, self.mtime_ns

    @property
    def size_and_time(self) -> SizeAndTime:
        return self.size, self.mtime_ns


def file_on_disk(
    name_on_disk: str,
    folder_on_disk: PurePath,
    size: int,
    mtime_ns: int,
    inode: int,
    links: int,
    is_in_cloud: bool = False,
    touched_ns: int = 0,
) -> ObservedFile:
    """A file that was seen on a disk, with all details in the form in which the catalog stores them."""
    name = catalog_name(name_on_disk)
    return ObservedFile(
        name=name,
        size=size,
        mtime_ns=to_sqlite_integer(mtime_ns),
        inode=to_sqlite_integer(inode) or None,  # 0: this disk has no inode numbers
        links=links or None,
        folder_on_disk=folder_on_disk,
        name_on_disk=name_on_disk if name_on_disk != name else None,
        is_in_cloud=is_in_cloud,
        touched_ns=touched_ns,
    )


# Why something is left out, if not because of its name. (If it is, the reason is the pattern, e.g. "@eaDir".)
NO_REAL_FILES = "symbolic links, sockets and the like"
OWN_FILES = "hashtrail's own files"


class Skipped(NamedTuple):
    """Something that a scan leaves out on purpose."""

    name: str  # as it is on the disk
    is_folder: bool  # nobody has looked into it
    reason: str
    size: int = 0  # of a file, if it is known
    disk_path: str = ""  # only if it is on this computer


@dataclass
class FolderListing:
    """The files directly inside one folder."""

    path: str  # relative to the root, "/"-separated; "" is the root folder itself
    files: list[ObservedFile] = field(default_factory=list)
    # Names that exist but can't be read, with the reason. Their catalog entries stay as they are.
    unreadable: dict[str, str] = field(default_factory=dict)
    # Why the folder itself couldn't be listed, if so: its content is unknown, not gone.
    error: str | None = None
    skipped: list[Skipped] = field(default_factory=list)
    # The disk that the files are on: where it is mounted, relative to the root. "" is the root's own disk.
    disk: str = ""
