"""Folders that a cloud keeps the same on several computers, e.g. Dropbox and iCloud Drive.

What somebody deletes in there is deleted on the other computers, too, some seconds later. So before deleting a file, one in the same place of the
same cloud on another computer is no copy that anybody can rely on. If a disk breaks, it is one: then nothing is deleted.

Only the names of the folders tell where a cloud is. Somebody can also have copied the whole folder to a NAS once. So all this is only a doubt.
"""

import os
import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path

from hashtrail.analysis.locations import Location
from hashtrail.catalog.roots import Root, is_connected, list_roots
from hashtrail.mounted_disks import is_on_network_disk
from hashtrail.paths import split

# How the programs call their folders, on the computers and on the NAS that keeps the files. Some add the name of an account or of a company.
_CLOUDS = {
    "iCloud Drive": ("Library/Mobile Documents(?:/com~apple~CloudDocs)?", "iCloud ?Drive"),
    "Dropbox": ("Library/CloudStorage/Dropbox[^/]*", r"Dropbox(?: \([^/]*\))?"),
    "OneDrive": ("Library/CloudStorage/OneDrive[^/]*", "OneDrive(?: ?- ?[^/]*)?"),
    "Google Drive": ("Library/CloudStorage/GoogleDrive[^/]*(?:/My Drive)?", "Google ?Drive(?:/My Drive)?"),
    "Nextcloud": ("Library/CloudStorage/Nextcloud[^/]*", "nextcloud/(?:data/)?[^/]+/files", "Nextcloud"),
    "ownCloud": ("Library/CloudStorage/ownCloud[^/]*", "owncloud/(?:data/)?[^/]+/files", "ownCloud"),
    "Synology Drive": ("Library/CloudStorage/SynologyDrive[^/]*", "Synology ?Drive", "homes/[^/]+/Drive", "CloudStation"),
    "Qsync": (r"\.?Qsync",),
    "Proton Drive": ("Library/CloudStorage/ProtonDrive[^/]*", "Proton ?Drive"),
    "Box": ("Library/CloudStorage/Box-[^/]*", "Box Sync"),
    "MEGA": ("MEGA(?:sync)?",),
    "pCloud": ("pCloud ?(?:Drive|Sync)",),
}
_NAMES = list(_CLOUDS)
_ANY_CLOUD = re.compile(f"/(?:{'|'.join(f'({chr(124).join(patterns)})' for patterns in _CLOUDS.values())})(?:/(.*))?$", re.IGNORECASE)


def place_in_cloud(folder: str) -> tuple[str, str] | None:
    """(name of the cloud, path within its folder). None if this folder on a disk doesn't look as if it was in a cloud."""
    match = _ANY_CLOUD.search(folder)
    if match is None:
        return None
    *clouds, path = match.groups()
    return next(name for name, matched in zip(_NAMES, clouds, strict=True) if matched is not None), path or ""


# Files that a program only makes so that a double-click opens a document in the browser: of Google Docs and the like, and of Dropbox Paper.
_LINKS = frozenset(".gdoc .gsheet .gslides .gdraw .gform .gmap .gsite .gjam .gscript .gtable .glink .paper".split())


def is_link_to_document(file: Location) -> bool:
    """True if a file in the folder of a cloud is only a link to a document that is online. If the file is deleted there, the document is gone, too.

    So a copy of the link on another disk is no copy of the document. Without the cloud, it is only a dead link that nobody will miss.
    """
    return os.path.splitext(file.path)[1].lower() in _LINKS and place_in_cloud(file.disk_path.parent.as_posix()) is not None


class SyncedFolders:
    """Knows which roots can be on different computers. On one computer, a cloud has only one folder."""

    def __init__(self, db: sqlite3.Connection):
        self._db = db
        self._computers: dict[str, str] | None = None  # only found out if there is such a folder at all
        self._places: dict[tuple[Path, str], tuple[str, str] | None] = {}  # (folder of the root, folder in it) -> see `place_in_cloud`

    def cloud_of_both(self, one: Location, other: Location) -> str:
        """If one of these files may be deleted as soon as somebody deletes the other one: the cloud that does that. Else ""."""
        place = self._place_of(one)
        if place is None or place != self._place_of(other):
            return ""
        return place[0] if self._computer_of(one.root_name) != self._computer_of(other.root_name) else ""

    def kept_the_same(self, files: Iterable[Location]) -> set[Location]:
        """Those of the files that another one of them may be deleted together with."""
        by_place = defaultdict(list)
        for file in files:
            if place := self._place_of(file):
                by_place[place].append(file)
        return {file for group in by_place.values() if len({self._computer_of(place.root_name) for place in group}) > 1 for file in group}

    def _place_of(self, file: Location) -> tuple[str, str, str] | None:
        """The cloud, the folder in it, and the name. None if the file isn't in one."""
        folder, name = split(file.path)
        key = file.root_folder, folder
        if key not in self._places:
            self._places[key] = place_in_cloud((file.root_folder / folder).as_posix())
        place = self._places[key]
        return (*place, name) if place else None

    def _computer_of(self, root_name: str) -> str:
        """What `_computer_behind` says. A folder that isn't in the catalog can be looked at, so it is on this computer, mostly."""
        if self._computers is None:
            self._computers = {root.name: _computer_behind(root) for root in list_roots(self._db)}
        return self._computers.get(root_name, "")


def _computer_behind(root: Root) -> str:
    """The same text for all roots on disks of this computer: ""."""
    if root.is_remote:
        return root.host or ""
    # If the disk isn't connected, nobody knows. But then the answer isn't good anyway.
    return f"network disk {root.name}" if is_connected(root) and is_on_network_disk(root.path) else ""
