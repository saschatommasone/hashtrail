"""hashtrail's helper for scanning a folder on another machine, over SSH.

hashtrail sends this file to the other machine and runs it there with its python3
(version 3.6 or newer); nothing gets installed. It only uses Python's standard library,
and it only reads files: it never changes or deletes anything.

It talks with hashtrail over stdin and stdout, one JSON object per line. hashtrail asks:

    {"command": "realpath", "path": "/volume1/photos"}
    {"command": "walk", "top": "/volume1/photos", "depth": 0, "excludes": ["@eaDir", ...], "jobs": 4}
    {"command": "hash", "id": 7, "path": "/volume1/photos/a.jpg"}
    {"command": "find_gone", "root": "/volume1/photos", "paths": ["old/a.jpg", ...]}
    {"command": "quit"}

and the helper answers:

    {"type": "hello", "protocol": 7, "python": "3.11.2"}           when it starts
    {"type": "realpath", "path": "/volume1/photos", "is_dir": true, "is_gone": false, "has_content": true}
    {"type": "folder", "path": "2019", "files": [["a.jpg", 123, 456, 789, 1], ...], "disk": "",
     "unreadable": [["b.jpg", "Permission denied"], ...],
     "skipped": [["@eaDir", "folder"], [".DS_Store", "file"], ["link", "other"], ...]}   one per folder, then
    {"type": "walk_done"}                                           (or "walk_failed")
    {"type": "hash", "id": 7, "sha256": "ab12...", "size": 123, "mtime_ns": 456}
    {"type": "progress", "bytes_read": 1234567}                     now and then
    {"type": "gone", "paths": ["old/a.jpg"]}                        those that a scan wouldn't find anymore

Folder paths are relative to "top" and use "/". "top" lies "depth" folders below the folder of its
root (0: it is the root's folder). A file is [name, size, modification time in nanoseconds, inode
(see InodeNumbers), number of hard links]. "disk" is where the disk of the files is mounted,
relative to the root ("": the disk of the root's folder). A folder that can't be listed has an "error"
instead of files. "skipped" is what was left out because of its name, and what is no real file ("other").
A file that can't be hashed has an "error", or "vanished": true if it was deleted since its folder was
listed. The walk and the hashing run in threads of their own, so big files don't hold up the conversation.

This file must stay compatible with Python 3.6: no newer syntax or library functions. (Hints in quotes can be newer: Python doesn't look at them.)
"""

import fnmatch
import hashlib
import json
import os
import re
import sys
import threading
import time
import typing
import unicodedata
from concurrent.futures import ThreadPoolExecutor

PROTOCOL = 7  # must match PROTOCOL in connection.py
CHUNK_SIZE = 1024 * 1024
REPORT_EVERY_SECONDS = 0.25
# Folders in which disks appear when they are connected, and disappear again afterwards.
PLACES_OF_DISKS = ("/Volumes", "/media", "/run/media", "/mnt", "/net")
LIST_OF_MOUNTS = "/proc/self/mountinfo"  # only on Linux
KINDS_OF_DISKS_WITHOUT_NUMBERS = ("vfat", "msdos", "exfat")  # on Linux; a Mac makes fixed numbers for them
SF_DATALESS = 0x40000000  # on a Mac: the file is only in the cloud, e.g. iCloud; reading it would download it


def is_placeholder(name: str, size: int) -> bool:
    """True if a file only stands for one in a cloud that isn't here: its content says nothing about the real one.

    iCloud Drive did that before macOS 14: ".photo.jpg.icloud". Nextcloud and ownCloud do it on Linux: "photo.jpg.nextcloud". Somebody can
    also have copied them to a NAS, together with the real files. Also used on hashtrail's own computer (scan/walker.py).
    """
    if name.startswith(".") and name.endswith(".icloud"):
        return size < 10000
    return name.endswith((".nextcloud", ".owncloud")) and size <= 1


class Output:
    """Writes the answers to stdout. Several threads write, one message at a time."""

    def __init__(self, stream: "typing.BinaryIO"):
        self._stream = stream
        self._lock = threading.Lock()

    def send(self, message: dict) -> None:
        # ASCII only: names that aren't valid UTF-8 travel as \\udcXX escapes and come back intact.
        line = json.dumps(message, ensure_ascii=True).encode("ascii") + b"\n"
        with self._lock:
            self._stream.write(line)
            self._stream.flush()


class ReadCounter:
    """Counts the bytes that all threads have read, and reports the total now and then."""

    def __init__(self, output: Output):
        self._output = output
        self._lock = threading.Lock()
        self._bytes_read = 0
        self._last_report = time.monotonic()

    def add(self, byte_count: int) -> None:
        with self._lock:
            self._bytes_read += byte_count
            bytes_read = self._bytes_read
            now = time.monotonic()
            if now - self._last_report < REPORT_EVERY_SECONDS:
                return
            self._last_report = now
        self._output.send({"type": "progress", "bytes_read": bytes_read})


def main() -> None:
    """Answers one request after the other, until hashtrail says "quit" or the connection ends."""
    output = Output(sys.stdout.buffer)
    counter = ReadCounter(output)
    output.send({"type": "hello", "protocol": PROTOCOL, "python": sys.version.split()[0]})
    hash_workers = None
    for line in sys.stdin.buffer:
        request = json.loads(line.decode("ascii"))
        command = request["command"]
        if command == "realpath":
            path = os.path.realpath(os.path.expanduser(request["path"]))
            output.send(
                {
                    "type": "realpath",
                    "path": path,
                    "is_dir": os.path.isdir(path),
                    "is_gone": folder_is_gone(path),
                    "has_content": has_content(path),
                }
            )
        elif command == "walk":
            hash_workers = hash_workers or ThreadPoolExecutor(max_workers=request.get("jobs", 4))
            walker = threading.Thread(target=walk, args=(request["top"], request["depth"], request["excludes"], output))
            walker.daemon = True
            walker.start()
        elif command == "hash":
            hash_workers = hash_workers or ThreadPoolExecutor(max_workers=4)
            hash_workers.submit(send_hash, request, output, counter)
        elif command == "find_gone":
            output.send({"type": "gone", "paths": find_gone(request["root"], request["paths"])})
        elif command == "quit":
            break
    # Stop right away, even if files are still being read: nothing is ever written, so that's safe.
    sys.stdout.flush()
    os._exit(0)


def folder_is_gone(path: str) -> bool:
    """True if a folder was deleted or moved away. False if it exists, or if its disk may just not be connected.

    A disk that is unplugged takes the folders above along, up to a place where disks appear, such as
    /Volumes, or to an empty folder, where it was mounted. If anything else is left above the folder,
    only the folder itself has disappeared.

    Also used for the folders on hashtrail's own computer (catalog/roots.py).
    """
    if os.path.lexists(path):
        return False
    above = os.path.dirname(path)
    # Some Linux systems only make /run/media when a disk is connected, so such a place doesn't have to exist.
    while not os.path.isdir(above) and above not in PLACES_OF_DISKS and above != os.path.dirname(above):
        above = os.path.dirname(above)
    if above in PLACES_OF_DISKS or os.path.dirname(above) in ("/media", "/run/media"):  # /media/USER/DISK
        return False
    try:
        return os.path.ismount(above) or bool(os.listdir(above))
    except OSError:
        return False


def find_gone(root_folder: str, paths: "typing.Sequence[str]") -> "list[str]":
    """Which of these files (paths as in the catalog) a scan of the root certainly wouldn't find anymore.

    It looks at the names that are really in the folders, and doesn't follow symbolic links, like a scan. So a file is also gone if
    only the case of a letter in its path was changed, or if it is only reached through a link, because its folder was moved.

    Also used for the folders on hashtrail's own computer (scan/scanner.py).
    """
    known = {}  # path of a folder -> its subfolders {name: place on the disk}, and the names of its files. None: nobody knows

    def look_into(folder: str) -> "typing.Optional[tuple[dict[str, str], set[str]]]":
        if folder not in known:
            place = root_folder
            if folder:
                above, _, name = folder.rpartition("/")
                around = look_into(above)
                place = around and around[0].get(name)
                if place is None:
                    known[folder] = around and ({}, set())  # it isn't there
                    return known[folder]
            known[folder] = names_in(place)
        return known[folder]

    gone = []
    for path in paths:
        folder, _, name = path.rpartition("/")
        found = look_into(folder)
        if found is not None and name not in found[1]:
            gone.append(path)
    # If the disk was unplugged in the meantime, everything seems to be gone.
    return gone if has_content(root_folder) else []


def names_in(folder: str) -> "typing.Optional[tuple[dict[str, str], set[str]]]":
    """The subfolders {name: place on the disk} and the names of the files in a folder. Names are written as in the catalog.

    None if the folder can't be opened.
    """
    subfolders, files = {}, set()
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                name = unicodedata.normalize("NFC", entry.name).encode("utf-8", "backslashreplace").decode("utf-8")
                if entry.is_dir(follow_symlinks=False):
                    subfolders[name] = entry.path
                elif entry.is_file(follow_symlinks=False) or cannot_be_found(entry):
                    files.add(name)
    except (FileNotFoundError, NotADirectoryError):
        return {}, set()
    except OSError:
        return None
    return subfolders, files


def cannot_be_found(entry: os.DirEntry) -> bool:
    """True if a folder lists something that the system can't find then. Some network disks do that with odd names."""
    try:
        entry.stat(follow_symlinks=False)
    except OSError:
        return True
    return False


def has_content(folder: "typing.Union[str, os.PathLike]") -> bool:
    """False if the folder doesn't exist, or is empty: when a disk is unplugged, the folder it was mounted at can stay.

    Also used for the folders on hashtrail's own computer (scan/scanner.py).
    """
    try:
        return bool(os.listdir(folder))
    except OSError:
        return False


def disks_with_invented_numbers(list_of_mounts: str = LIST_OF_MOUNTS) -> "set[int]":
    """The disks (as in st_dev) that have no inode numbers, so that Linux invents them. Empty on other systems.

    It can give a file another number at any time, e.g. after it has forgotten about the file for a while.
    """
    disks = set()
    try:
        with open(list_of_mounts, encoding="utf-8", errors="surrogateescape") as lines:
            for line in lines:  # e.g. "36 35 8:17 / /media/usb rw,noatime shared:1 - vfat /dev/sdb1 rw"
                fields = line.split()
                major, minor = fields[2].split(":")
                if fields[fields.index("-") + 1] in KINDS_OF_DISKS_WITHOUT_NUMBERS:
                    disks.add(os.makedev(int(major), int(minor)))
    except (OSError, ValueError, IndexError):
        pass
    return disks


class InodeNumbers:
    """Gives every file in a root its own inode number, also if there are several disks below its folder.

    Every disk counts its inodes on its own. So if another disk is mounted somewhere below the
    root's folder, two different files can have the same number (on a clone of a disk, all of them).
    hashtrail would take them for the same file, and never read one of them. For the root's own disk
    the numbers stay as they are; for others they are mixed with the place where the disk is mounted.

    A file on a disk that has no real inode numbers gets 0, which means that it has none.

    The scanner on this computer uses this class, too (scan/walker.py), so that a file gets the same
    number both ways.
    """

    def __init__(self, root_folder: str):
        self._root_folder = root_folder
        self._mounted_at = {self._device(root_folder): ""}  # disk -> its place, relative to the root
        self._disks_with_invented_numbers = disks_with_invented_numbers()

    def place_of_disk(self, info: os.stat_result, folder: str) -> str:
        """Where the disk of a file in `folder` is mounted, relative to the root's folder. For `info` see `unique`."""
        if info.st_dev not in self._mounted_at:
            self._mounted_at[info.st_dev] = self._mount_point(folder, info.st_dev)
        return self._mounted_at[info.st_dev]

    def unique(self, info: os.stat_result, folder: str) -> int:
        """The number for a file in `folder`. `info` is what os.stat says about it, or an `Entry` (scan/bulk_listing.py), which has the same names."""
        if info.st_dev in self._disks_with_invented_numbers:
            return 0
        place = self.place_of_disk(info, folder)
        if not place or not info.st_ino:
            return info.st_ino
        text = "{}/{}".format(unicodedata.normalize("NFC", place), info.st_ino)
        return int.from_bytes(hashlib.sha256(text.encode("utf-8", "backslashreplace")).digest()[:8], "big")

    def _mount_point(self, folder: str, device: int) -> str:
        """The highest folder above `folder` that is on this disk, relative to the root's folder."""
        while folder != self._root_folder and self._device(os.path.dirname(folder)) == device:
            folder = os.path.dirname(folder)
        return "" if folder == self._root_folder else os.path.relpath(folder, self._root_folder)

    def _device(self, folder: str) -> "typing.Optional[int]":
        try:
            return os.stat(folder).st_dev
        except OSError:  # the walk notices that the folder can't be read, and reports it
            return None


def walk(top: str, depth: int, exclude_patterns: "list[str]", output: Output) -> None:
    """List `top` and every folder below it, depth-first; one message per folder."""
    try:
        combined = "|".join(fnmatch.translate(pattern) for pattern in exclude_patterns) or "(?!)"
        excluded_names = re.compile(combined, re.IGNORECASE)

        def is_excluded(name: str) -> bool:  # the patterns have their umlauts in the form NFC
            return bool(excluded_names.match(unicodedata.normalize("NFC", name)))

        root_folder = top
        for _ in range(depth):
            root_folder = os.path.dirname(root_folder)
        inode_numbers = InodeNumbers(root_folder)
        folders_to_visit = [("", top)]  # (path relative to top, path on disk)
        while folders_to_visit:
            relative, absolute = folders_to_visit.pop()
            try:
                files, disk, unreadable, subfolders, skipped = list_folder(absolute, is_excluded, inode_numbers)
            except OSError as error:
                output.send({"type": "folder", "path": relative, "error": describe(error)})
                continue
            output.send(
                {"type": "folder", "path": relative, "files": files, "disk": disk, "unreadable": unreadable, "skipped": skipped}
            )
            for name in reversed(subfolders):  # reversed: taken from the end, they go alphabetically
                child = relative + "/" + name if relative else name
                folders_to_visit.append((child, os.path.join(absolute, name)))
        output.send({"type": "walk_done"})
    except Exception as error:  # unexpected: report it instead of leaving hashtrail waiting
        output.send({"type": "walk_failed", "message": "{}: {}".format(type(error).__name__, error)})


def list_folder(folder: str, is_excluded: "typing.Callable[[str], bool]", inode_numbers: InodeNumbers) -> "tuple[list, str, list, list[str], list]":
    """The files of a folder, the disk they are on, unreadable names, subfolders, and what was skipped, also links and special files."""
    files, disk, unreadable, subfolders, skipped = [], "", [], [], []
    with os.scandir(folder) as entries:
        for entry in sorted(entries, key=lambda entry: entry.name):
            if is_excluded(entry.name):
                skipped.append([entry.name, "folder" if is_folder(entry) else "file"])
                continue
            try:
                if entry.is_symlink():
                    skipped.append([entry.name, "other"])
                    continue
                if entry.is_dir(follow_symlinks=False):
                    subfolders.append(entry.name)
                    continue
                is_file = entry.is_file(follow_symlinks=False)
                info = entry.stat(follow_symlinks=False)  # an error if it can't be found. Then it isn't a file for Python
                if not is_file:
                    skipped.append([entry.name, "other"])
                    continue  # socket, named pipe, device, ...
            except OSError as error:
                unreadable.append([entry.name, describe(error)])
                continue
            if getattr(info, "st_flags", 0) & SF_DATALESS:
                unreadable.append([entry.name, "only in the cloud, not on that Mac"])  # see catalog/unreadable.py
                continue
            if is_placeholder(entry.name, info.st_size):
                unreadable.append([entry.name, "only in the cloud, there is only a placeholder"])
                continue
            inode = inode_numbers.unique(info, folder)
            disk = inode_numbers.place_of_disk(info, folder)
            files.append([entry.name, info.st_size, info.st_mtime_ns, inode, info.st_nlink])
    return files, disk, unreadable, subfolders, skipped


def is_folder(entry: os.DirEntry) -> bool:
    """False also if nobody can tell."""
    try:
        return entry.is_dir(follow_symlinks=False)
    except OSError:
        return False


def send_hash(request: dict, output: Output, counter: ReadCounter) -> None:
    """Hash one file and send the result, whatever it is."""
    answer = {"type": "hash", "id": request["id"]}
    try:
        answer.update(hash_file(request["path"], counter))
    except Exception as error:  # unexpected: report it instead of leaving hashtrail waiting
        answer["error"] = describe(error)
    output.send(answer)


def hash_file(path: str, counter: ReadCounter) -> dict:
    """The file's hash, and the size and modification time it had while it was read."""
    digest = hashlib.sha256()
    bytes_read = 0
    try:
        with open(path, "rb", buffering=0) as stream:
            before = os.fstat(stream.fileno())
            for chunk in iter(lambda: stream.read(CHUNK_SIZE), b""):
                digest.update(chunk)
                bytes_read += len(chunk)
                counter.add(len(chunk))
            after = os.fstat(stream.fileno())
    except FileNotFoundError:
        return {"vanished": True}
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        return {"error": "changed while it was read"}
    if bytes_read != before.st_size:  # e.g. a disk that is failing: the hash would match no real content
        return {"error": "only {:,} of its {:,} bytes could be read".format(bytes_read, before.st_size)}
    return {"sha256": digest.hexdigest(), "size": before.st_size, "mtime_ns": before.st_mtime_ns}


def describe(error: Exception) -> str:
    """ "Permission denied" instead of "[Errno 13] Permission denied: '/volume1/photos/a.jpg'"."""
    return getattr(error, "strerror", None) or "{}: {}".format(type(error).__name__, error)


if __name__ == "__main__":
    main()
