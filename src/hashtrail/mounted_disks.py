"""On what kind of disk a folder is: the computer's own, one that is connected to it, or a network disk. And on which one."""

import os
import plistlib
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from hashtrail.remote.helper import PLACES_OF_DISKS
from hashtrail.units import format_size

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
_MOUNT_LINE = re.compile(r"(?P<source>.+?) on (?P<place>/.*) \((?P<kind>[^,)]+).*\)")  # as the `mount` command of a Mac prints it
_LINUX_DEVICES = Path("/sys/class/block")
_LINUX_DETAILS = Path("/run/udev/data")

# What systems put on a disk for themselves. Nobody misses that.
_PARTITIONS_OF_SYSTEMS = {
    "EFI", "Apple_APFS", "Apple_Boot", "Apple_APFS_ISC", "Apple_APFS_Recovery", "Apple_partition_map", "Apple_Free", "Apple_KernelCoreDump",
    "Microsoft Reserved", "Bios Boot Partition", "Linux Swap",
}  # fmt: skip  # (the volumes in a partition Apple_APFS are listed on their own)
_VOLUMES_OF_SYSTEMS = {"EFI", "Preboot", "Recovery", "VM", "Update", "xART", "Hardware", "iSCPreboot"}
_PARTITION_TYPES_OF_SYSTEMS = {
    "c12a7328-f81f-11d2-ba4b-00a0c93ec93b", "0xef",  # EFI
    "e3c9e316-0b5c-4db8-817d-f92df00215ae",  # reserved by Windows
    "21686148-6449-6e6f-744e-656564454649",  # for the BIOS
}  # fmt: skip
_PLACES_WITH_USERS = ("/media", "/run/media")  # /media/USER/DISK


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


@dataclass(frozen=True)
class DiskBehind:
    """What would have to break so that a folder is gone: a disk with everything on it, or a whole NAS."""

    key: str  # the same for all folders on it
    name: str  # for people: "usb-disk", "nas"
    is_this_computer: bool = False
    is_machine: bool = False  # another one: a NAS or a server


def disk_behind(folder: Path, is_there: bool) -> DiskBehind:
    """The disk that a folder is on, as far as that can be found out.

    Several volumes of one disk belong together, and so do all shares of a NAS. `is_there`: the folder can be looked at right now.
    If not, only its path tells, e.g. "/Volumes/usb/Photos": then its disk may be the same as another one, and nobody knows.
    A disk image is a file, so what is in it is on the disk where this file is.
    """
    place_in_name = _place_of_removable_disk(folder)
    mounts = _mounts()
    real_folder = Path(os.path.realpath(folder)) if is_there else folder
    source, place, kind = _mount_around(real_folder, mounts)
    if place_in_name is not None and not is_there and not Path(place).is_relative_to(place_in_name):
        return DiskBehind(f"volume:{place_in_name}", place_in_name.name)
    if not place:
        number = number_of_disk(str(folder)) if is_there else None
        return DiskBehind(f"path:{folder}" if number is None else f"number:{number}", folder.name or str(folder))
    image = _image_file(source)
    if image is not None:
        is_there = True  # its volume is mounted
        for _ in range(5):  # an image can be in an image
            source, place, kind = _mount_around(image, mounts)
            image = _image_file(source)
            if image is None:
                break
    if kind in NETWORK_FILE_SYSTEMS:
        host = machine_name(source)
        return DiskBehind(f"machine:{host}", host, is_machine=True)
    disk = _physical_disk(source)
    if disk == _physical_disk(next((source for source, place, _ in mounts if place == "/"), "")):
        if not is_there:  # what is on this computer is always there. So its disk has another place, and is missing
            return DiskBehind(f"path:{folder}", folder.name or str(folder))
        return DiskBehind(f"disk:{disk}", "this computer", is_this_computer=True)
    return DiskBehind(f"disk:{disk}", Path(place).name)


def _mount_around(folder: Path, mounts: list[tuple[str, str, str]]) -> tuple[str, str, str]:
    """The innermost mounted disk that a folder is on, see `_mounts`. Empty texts if there is none."""
    around = [mount for mount in mounts if folder.is_relative_to(mount[1])]
    return max(around, key=lambda mount: len(Path(mount[1]).parts), default=("", "", ""))


def volumes_on(disk: DiskBehind) -> list[Path]:
    """Where the volumes of a disk are mounted, or the shares of another machine, as far as they are connected right now."""
    places = [Path(place) for _, place, kind in _mounts() if kind in LOCAL_FILE_SYSTEMS | NETWORK_FILE_SYSTEMS]
    return sorted(place for place in places if disk_behind(place, is_there=False).key == disk.key)


def volumes_not_mounted_on(disk: DiskBehind) -> list[str]:
    """What else is on a disk, but can't be looked at right now: name and size of each volume. Not those that systems make for themselves.

    A volume isn't mounted e.g. if it is encrypted, if somebody has ejected only this one, or if it belongs to another system.
    """
    if not disk.key.startswith("disk:"):
        return []
    name = disk.key.removeprefix("disk:")
    return _not_mounted_on_mac(name) if sys.platform == "darwin" else _not_mounted_on_linux(name)


def _not_mounted_on_mac(disk: str) -> list[str]:
    containers, found = _physical_disks_of_containers(), []
    for one in _all_disks_of_a_mac():
        identifier = one.get("DeviceIdentifier", "")
        if containers.get(identifier, identifier) != disk:
            continue
        for part in (*(one.get("Partitions") or ()), *(one.get("APFSVolumes") or ())):
            kind, name = part.get("Content", ""), part.get("VolumeName", "")
            if part.get("MountPoint") or kind in _PARTITIONS_OF_SYSTEMS or name in _VOLUMES_OF_SYSTEMS:
                continue
            found.append(f"{name or kind or part.get('DeviceIdentifier', '?')} ({format_size(part.get('CapacityInUse', part.get('Size', 0)))})")
    return found


def _not_mounted_on_linux(disk: str) -> list[str]:
    mounted = {os.path.basename(os.path.realpath(source)) for source, _, _ in _mounts() if source.startswith("/dev/")}
    found = []
    for part in sorted(place.parent for place in (_LINUX_DEVICES / disk).glob("*/partition")):
        try:
            is_in_use = part.name in mounted or any((part / "holders").iterdir())  # encrypted, or a part of LVM or RAID
            details = (_LINUX_DETAILS / f"b{(part / 'dev').read_text().strip()}").read_text(errors="replace")
            size = int((part / "size").read_text()) * 512
        except (OSError, ValueError):
            continue
        facts = dict(line.removeprefix("E:").partition("=")[::2] for line in details.splitlines() if line.startswith("E:"))
        kind = facts.get("ID_FS_TYPE", "")
        if is_in_use or kind == "swap" or facts.get("ID_PART_ENTRY_TYPE", "").lower() in _PARTITION_TYPES_OF_SYSTEMS:
            continue
        found.append(f"{facts.get('ID_FS_LABEL') or kind or part.name} ({format_size(size)})")
    return found


def machine_name(address: str) -> str:
    """The name of the machine in the address of a share, or in ssh://USER@HOST:PORT. One machine can have several names, though."""
    if "//" in address:
        host = address.partition("//")[2].partition("/")[0].rpartition("@")[2]
        host = host[: host.index("]") + 1] if host.startswith("[") and "]" in host else host.partition(":")[0]
    else:  # nas:/volume1/photos
        host = address.partition(":")[0].rpartition("@")[2]
    return re.sub(r"(\._\w+\._tcp)?(\.local)?\.?$", "", host.lower()) or address


def _place_of_removable_disk(folder: Path) -> Path | None:
    """ "/Volumes/usb/Photos" -> "/Volumes/usb". None for folders that aren't in a place where disks appear."""
    for top in map(Path, PLACES_OF_DISKS):
        if folder.is_relative_to(top):
            depth = len(top.parts) + (2 if str(top) in _PLACES_WITH_USERS and len(folder.parts) > len(top.parts) + 1 else 1)
            return Path(*folder.parts[:depth]) if len(folder.parts) >= depth else None
    return None


def _physical_disk(device: str) -> str:
    """The disk that a device belongs to: "/dev/disk4s2" -> "disk4". Two volumes on it break together."""
    if "@/dev/" in device:  # a state that Time Machine has saved: com.apple.TimeMachine.2026-12-24-120000.backup@/dev/disk4s2
        device = device.rpartition("@")[2]
    if not device.startswith("/dev/"):
        return device.partition("/")[0] or device  # e.g. the name of a ZFS pool
    if sys.platform == "darwin":
        whole = re.sub(r"^/dev/(disk\d+).*", r"\1", device)
        return _physical_disks_of_containers().get(whole, whole)
    name = os.path.basename(os.path.realpath(device))
    for _ in range(10):  # an encrypted disk, or one of LVM or RAID, lies on another one
        below = sorted(path.name for path in (_LINUX_DEVICES / name / "slaves").glob("*"))
        if not below:
            break
        name = below[0]
    place = Path(os.path.realpath(_LINUX_DEVICES / name))
    return place.parent.name if (place / "partition").exists() else name


def _image_file(device: str) -> Path | None:
    """If this device isn't a disk, but the content of a disk image: the file of the image."""
    if "/dev/" not in device:
        return None
    disk = _physical_disk(device)
    if sys.platform == "darwin":
        return _files_of_images().get(disk)
    try:
        return Path((_LINUX_DEVICES / disk / "loop/backing_file").read_text(errors="surrogateescape").rstrip("\n"))
    except (OSError, ValueError):
        return None


def _files_of_images() -> dict[str, Path]:
    """The disk images that are open on a Mac right now, e.g. {"disk8": Path("/Users/me/Backup.sparsebundle")}."""
    return _ask_hdiutil(int(time.monotonic() // 60))


@lru_cache(maxsize=1)
def _ask_hdiutil(minute: int) -> dict[str, Path]:
    """`minute`: the answer is remembered for a minute."""
    try:
        output = subprocess.run(["hdiutil", "info", "-plist"], capture_output=True, timeout=10, check=True).stdout
        images = plistlib.loads(output)["images"]
        return {
            re.sub(r"^/dev/(disk\d+).*", r"\1", part["dev-entry"]): Path(image["image-path"])
            for image in images for part in image["system-entities"] if "dev-entry" in part
        }  # fmt: skip
    except (OSError, subprocess.SubprocessError, plistlib.InvalidFileException, KeyError, ValueError):
        return {}


def _physical_disks_of_containers() -> dict[str, str]:
    """On a Mac, the volumes of APFS are on a disk that only seems to exist, e.g. "disk3". Which real one is it on?"""
    stores = {disk["DeviceIdentifier"]: disk.get("APFSPhysicalStores") for disk in _all_disks_of_a_mac()}
    return {name: re.sub(r"s\d+$", "", store[0]["DeviceIdentifier"]) for name, store in stores.items() if store}


def _all_disks_of_a_mac() -> list[dict]:
    """What `diskutil` says about each disk: its partitions and volumes, also those that aren't mounted."""
    return _ask_diskutil(int(time.monotonic() // 60))


@lru_cache(maxsize=1)
def _ask_diskutil(minute: int) -> list[dict]:
    """`minute`: the answer is remembered for a minute."""
    try:
        output = subprocess.run(["diskutil", "list", "-plist"], capture_output=True, timeout=10, check=True).stdout
        return [disk for disk in plistlib.loads(output)["AllDisksAndPartitions"] if "DeviceIdentifier" in disk]
    except (OSError, subprocess.SubprocessError, plistlib.InvalidFileException, KeyError, ValueError):
        return []


def _disk_of(folder: Path) -> tuple[str, str]:
    """The disk that a folder is on: (where it is mounted, kind of file system). ("", "") if that isn't known."""
    real_folder = Path(os.path.realpath(folder))
    disks_around = [(place, kind) for place, kind in _mounted_disks() if real_folder.is_relative_to(place)]
    return max(disks_around, key=lambda disk: len(Path(disk[0]).parts), default=("", ""))  # the innermost one


_remembered: tuple[float, list[tuple[str, str, str]]] = (float("-inf"), [])  # when the system was asked, and its answer


def _mounted_disks() -> list[tuple[str, str]]:
    """(folder where it is mounted, kind of file system) for every disk, as it was a moment ago at most."""
    return [(place, kind) for _, place, kind in _mounts()]


def _mounts() -> list[tuple[str, str, str]]:
    """(device or share, folder where it is mounted, kind of file system)."""
    global _remembered
    if time.monotonic() - _remembered[0] >= SECONDS_TO_REMEMBER:
        _remembered = time.monotonic(), _ask_for_disks()
    return _remembered[1]


def _ask_for_disks() -> list[tuple[str, str, str]]:
    if _LINUX_LIST.exists():
        lines = [line.split(" ") for line in _LINUX_LIST.read_text(errors="surrogateescape").splitlines()]
        return [(_unescape(source), _unescape(place), kind) for source, place, kind, *_ in lines]
    try:
        output = subprocess.run(["mount"], capture_output=True, text=True, errors="surrogateescape", timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    matches = map(_MOUNT_LINE.fullmatch, output.splitlines())
    return [(match["source"], match["place"], match["kind"]) for match in matches if match]


def _unescape(place: str) -> str:
    """Linux writes a space as "\\\\040", and other special characters in the same way."""
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), place)
