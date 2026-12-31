"""Listing a folder on a Mac with all details of its files at once.

Usually, a program asks for the names in a folder, and then for the size and date of each file. On a network disk, each of these
questions can take a millisecond or more, so a million files take a quarter of an hour, in every scan. macOS has a call that gives
everything together, for many files at a time: getattrlistbulk. (See `man getattrlistbulk`.)

Not every disk supports it, and nobody can test all of them. So walker.py compares its answers with the usual ones, and only
uses it if they are the same.
"""

import ctypes
import os
import struct
import sys
from typing import NamedTuple

_BUFFER_SIZE = 256 * 1024

# What to ask for (from sys/attr.h). The answers come in this order, except for the error, which comes first.
_RETURNED_ATTRIBUTES, _ERROR = 0x80000000, 0x20000000
_NAME, _DEVICE, _KIND, _MODIFIED, _TOUCHED, _FLAGS, _FILE_ID = 0x1, 0x2, 0x8, 0x400, 0x800, 0x40000, 0x2000000
_LINKS, _SIZE = 0x1, 0x200
_FOR_ALL = _NAME | _DEVICE | _KIND | _MODIFIED | _FLAGS | _FILE_ID  # and _TOUCHED, but not every disk has to know that
_FOR_FILES = _LINKS | _SIZE
_FILL_GAPS = 0x8  # FSOPT_PACK_INVAL: also leave room for what the disk doesn't know, so that everything has its place

_HEADER = struct.Struct("=IIIIIII")  # length of the entry, five sets of attributes that it has, error number
_POSITION_OF_NAME = struct.Struct("=iI")
# device, kind, seconds and nanoseconds of the date, the same for when the file was touched, flags, file id, links, size
_DETAILS = struct.Struct("=iIqqqqIQIq")
_REGULAR_FILE, _FOLDER, _LINK = 1, 2, 5  # kinds, from sys/vnode.h


class NotPossible(Exception):
    """This disk doesn't answer in the way that is needed here."""


class _Question(ctypes.Structure):
    """Which details macOS shall tell: "struct attrlist" in sys/attr.h, whose names these are."""

    _fields_ = [
        ("bitmapcount", ctypes.c_ushort),
        ("reserved", ctypes.c_uint16),
        ("commonattr", ctypes.c_uint32),
        ("volattr", ctypes.c_uint32),
        ("dirattr", ctypes.c_uint32),
        ("fileattr", ctypes.c_uint32),
        ("forkattr", ctypes.c_uint32),
    ]


class Entry(NamedTuple):
    """A file or folder, with what os.stat would say about it. The names are those of os.stat_result."""

    name: str
    is_folder: bool
    is_file: bool  # False: a folder, a symbolic link, a socket, ...
    error: int  # why nothing else is known about it; 0 if all is well
    st_dev: int
    st_ino: int
    st_size: int
    st_mtime_ns: int
    st_nlink: int
    st_flags: int
    st_ctime_ns: int = 0  # when anything about the file was changed, also its name or a tag; 0 if the disk doesn't know that


def list_at_once(folder: str) -> list[Entry]:
    """Everything in a folder, in any order. An OSError means the same as for os.scandir. Else, NotPossible is raised."""
    if sys.platform != "darwin":
        raise NotPossible("only a Mac can do that")
    system = ctypes.CDLL(None, use_errno=True)
    question = _Question(5, 0, _RETURNED_ATTRIBUTES | _ERROR | _FOR_ALL | _TOUCHED, 0, 0, _FOR_FILES, 0)
    buffer = ctypes.create_string_buffer(_BUFFER_SIZE)
    entries: list[Entry] = []
    descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        while True:
            count = system.getattrlistbulk(descriptor, ctypes.byref(question), buffer, len(buffer), ctypes.c_uint64(_FILL_GAPS))
            if count < 0:
                raise NotPossible(os.strerror(ctypes.get_errno()))
            if count == 0:
                return entries
            entries += _read_answer(buffer.raw, count)
    finally:
        os.close(descriptor)


def _read_answer(answer: bytes, count: int) -> list[Entry]:
    entries, start = [], 0
    for _ in range(count):
        length, for_all, _, _, for_files, _, error = _HEADER.unpack_from(answer, start)
        place = start + _HEADER.size
        offset, name_length = _POSITION_OF_NAME.unpack_from(answer, place)
        name = os.fsdecode(answer[place + offset : place + offset + name_length - 1])  # without the zero at its end
        device, kind, seconds, nanoseconds, touched_seconds, touched_nanoseconds, flags, file_id, links, size = _DETAILS.unpack_from(
            answer, place + _POSITION_OF_NAME.size
        )
        if not error and (for_all & _FOR_ALL != _FOR_ALL or (kind == _REGULAR_FILE and for_files & _FOR_FILES != _FOR_FILES)):
            raise NotPossible("something is missing in the answer")
        moment = seconds * 10**9 + nanoseconds
        touched = touched_seconds * 10**9 + touched_nanoseconds if for_all & _TOUCHED else 0
        entries.append(Entry(name, kind == _FOLDER, kind == _REGULAR_FILE, error, device, file_id, size, moment, links, flags, touched))
        start += length
    return entries
