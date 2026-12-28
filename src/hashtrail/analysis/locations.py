"""Where a file or folder is: in a root of the catalog, and on disk."""

from dataclasses import dataclass
from pathlib import Path

from hashtrail.paths import location


@dataclass(frozen=True)
class Location:
    """A place in the catalog where a file or folder is, or was: ROOT:PATH."""

    root_name: str
    root_folder: Path  # where the root was last scanned
    path: str  # relative to the root; "" is the root's top folder
    # True if it is only known from an imported manifest: no scan has seen it on a disk.
    only_in_manifest: bool = False
    is_unreadable: bool = False  # True for a file that the last scan couldn't read anymore

    @property
    def label(self) -> str:
        """How it is shown to the user, e.g. "pool:Photos/2019/img.jpg"."""
        return location(self.root_name, self.path)

    @property
    def remark(self) -> str:
        """Why nobody should rely on this file as a copy, or "" if there is no reason."""
        if self.only_in_manifest:
            return "only listed in an imported manifest"
        return "the last scan could not read it" if self.is_unreadable else ""

    @property
    def disk_path(self) -> Path:
        """Where it is on disk, if the root is on this computer."""
        return self.root_folder / self.path if self.path else self.root_folder


class PlaceOutside(Location):
    """A folder that isn't in the catalog, such as a memory card, or a file in it. `root_folder` is that folder."""

    @property
    def label(self) -> str:
        return str(self.disk_path)


@dataclass(frozen=True)
class FileInfo:
    """A file in a report."""

    location: Location
    size: int | None  # None if unknown (imported manifests)
    note: str = ""  # anything special about this file, in plain words
