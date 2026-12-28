"""On what kind of disk a folder is: the computer's own, one that is connected to it, or a network disk."""

import os
import re
import subprocess
import time
from pathlib import Path

NETWORK_FILE_SYSTEMS = {
    "smbfs", "cifs", "smb2", "smb3", "nfs", "nfs4", "afpfs", "webdav", "davfs", "ftp", "9p",
    "fuse.sshfs", "macfuse", "osxfuse",
}  # fmt: skip

# File systems on disks that are connected to this computer. Not in this list: those that show the files of
# other disks once more, such as mergerfs.
LOCAL_FILE_SYSTEMS = {
    "apfs", "hfs", "exfat", "msdos", "vfat", "ntfs", "ntfs3", "fuseblk", "ext2", "ext3", "ext4", "xfs", "btrfs",
    "zfs", "ufs",
}  # fmt: skip

# The backup check asks for each file on a cloned disk. Asking the system takes some milliseconds, so 100,000 files would take
# many minutes. Nobody connects disks that fast.
SECONDS_TO_REMEMBER = 1.0

_LINUX_LIST = Path("/proc/self/mounts")
_MOUNT_LINE = re.compile(r".+? on (?P<place>/.*) \((?P<kind>[^,)]+).*\)")  # as the `mount` command of a Mac prints it


def is_on_network_disk(folder: Path) -> bool:
    """True if the folder is on a disk of another machine, e.g. a share of a NAS. False if that can't be found out."""
    _, kind = _disk_of(folder)
    return kind in NETWORK_FILE_SYSTEMS


def is_on_system_disk(folder: Path) -> bool:
    """True if the folder is on the disk that the computer starts from. False if that can't be found out.

    Other disks can be unplugged, and appear in another place the next time. This one can't.
    """
    place, _ = _disk_of(folder)
    return place == "/"


def are_different_disks(one: Path, other: Path) -> bool:
    """True if two files or folders are certainly on different disks. False if nobody can be sure.

    A network share can be mounted twice, under two names, so two network disks can be the same one.
    """
    try:
        if os.stat(one).st_dev == os.stat(other).st_dev:
            return False
    except OSError:
        return False
    return all(_disk_of(place)[1] in LOCAL_FILE_SYSTEMS for place in (one, other))


def number_of_disk(folder: str) -> int | None:
    """What the system calls the disk that a folder is on right now. None if the folder isn't there."""
    try:
        return os.stat(folder).st_dev
    except OSError:
        return None


def _disk_of(folder: Path) -> tuple[str, str]:
    """The disk that a folder is on: (where it is mounted, kind of file system). ("", "") if that isn't known."""
    real_folder = Path(os.path.realpath(folder))
    disks_around = [(place, kind) for place, kind in _mounted_disks() if real_folder.is_relative_to(place)]
    return max(disks_around, key=lambda disk: len(Path(disk[0]).parts), default=("", ""))  # the innermost one


_remembered: tuple[float, list[tuple[str, str]]] = (float("-inf"), [])  # when the system was asked, and its answer


def _mounted_disks() -> list[tuple[str, str]]:
    """(folder where it is mounted, kind of file system) for every disk, as it was a moment ago at most."""
    global _remembered
    if time.monotonic() - _remembered[0] >= SECONDS_TO_REMEMBER:
        _remembered = time.monotonic(), _ask_for_disks()
    return _remembered[1]


def _ask_for_disks() -> list[tuple[str, str]]:
    if _LINUX_LIST.exists():
        lines = [line.split(" ") for line in _LINUX_LIST.read_text(errors="surrogateescape").splitlines()]
        return [(_unescape(place), kind) for _, place, kind, *_ in lines]
    try:
        output = subprocess.run(["mount"], capture_output=True, text=True, errors="surrogateescape", timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    matches = map(_MOUNT_LINE.fullmatch, output.splitlines())
    return [(match["place"], match["kind"]) for match in matches if match]


def _unescape(place: str) -> str:
    """Linux writes a space as "\\\\040", and other special characters in the same way."""
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), place)
