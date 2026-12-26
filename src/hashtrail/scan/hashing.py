"""Computing SHA-256 hashes of files."""

import hashlib
import os
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from hashtrail.catalog.sql import to_sqlite_integer
from hashtrail.errors import HashtrailError
from hashtrail.scan.listing import ObservedFile
from hashtrail.scan.results import ScanCancelled

CHUNK_SIZE = 1024 * 1024

# The hash of an empty file: the only content whose size follows from its hash.
EMPTY_FILE_SHA256 = hashlib.sha256(b"").digest()


class HashingStopped(Exception):
    """The file wasn't read to its end, because the scan was stopped."""


@dataclass(frozen=True, slots=True)
class HashOutcome:
    """What came out of reading a file: its hash, or why there is none."""

    sha256: bytes | None = None
    size: int | None = None  # size and modification time the file had while it was read;
    mtime_ns: int | None = None  # they may be newer than in the folder listing
    error: str | None = None  # why it couldn't be read
    vanished: bool = False  # it was deleted since the folder was listed (not an error)


def read_and_hash(path: Path, on_chunk: Callable[[int], None] = lambda byte_count: None) -> HashOutcome:
    """Read a whole file and hash it. Problems are returned, not raised.

    `on_chunk` is called with the number of bytes after every chunk that was read. An
    exception raised there, such as HashingStopped, stops the reading.
    """
    try:
        with open(path, "rb", buffering=0) as stream:
            before = os.fstat(stream.fileno())
            digest = hashlib.sha256()
            buffer = bytearray(min(CHUNK_SIZE, before.st_size + 1))
            view = memoryview(buffer)
            bytes_read = 0
            while byte_count := stream.readinto(buffer):
                # Reading and hashing release Python's GIL, so several threads can really
                # work on different files at the same time.
                digest.update(view[:byte_count])
                bytes_read += byte_count
                on_chunk(byte_count)
            after = os.fstat(stream.fileno())
    except FileNotFoundError:
        return HashOutcome(vanished=True)
    except OSError as error:
        return HashOutcome(error=error.strerror or str(error))
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        return HashOutcome(error="changed while it was read")  # the hash would match no real content
    if bytes_read != before.st_size:  # e.g. a disk that is failing: neither would this one
        return HashOutcome(error=f"only {bytes_read:,} of its {before.st_size:,} bytes could be read")
    return HashOutcome(
        sha256=digest.digest(), size=before.st_size, mtime_ns=to_sqlite_integer(before.st_mtime_ns)
    )


def sha256_of_file(path: Path, should_stop: Callable[[], bool] = lambda: False) -> bytes:
    """The SHA-256 hash of a single file (32 raw bytes).

    `should_stop` is asked regularly; if it returns True, ScanCancelled is raised.
    """

    def stop_if_wanted(byte_count: int) -> None:
        if should_stop():
            raise ScanCancelled("Reading the file was cancelled.")

    outcome = read_and_hash(path, on_chunk=stop_if_wanted)
    if outcome.sha256 is None:
        raise HashtrailError(f"{path} can't be read: {outcome.error or 'it does not exist'}.")
    return outcome.sha256


class Hasher(Protocol):
    """Something that hashes the files a scan found, in the background.

    LocalHasher reads files on this computer; remote/connection.py has one that asks the
    helper on another machine.
    """

    bytes_read: int  # so far, including files that are being read right now

    def submit(self, file: ObservedFile) -> Future[HashOutcome]: ...

    def close(self) -> None: ...


class LocalHasher:
    """Hashes files on this computer in worker threads."""

    def __init__(self, jobs: int):
        self.bytes_read = 0
        self._bytes_read_lock = threading.Lock()
        self._stopped = threading.Event()
        self._pool = ThreadPoolExecutor(max_workers=jobs, thread_name_prefix="hash")

    def submit(self, file: ObservedFile) -> Future[HashOutcome]:
        return self._pool.submit(read_and_hash, file.disk_path, self._count)

    def close(self) -> None:
        """Stop reading right away, also in the middle of big files."""
        self._stopped.set()
        self._pool.shutdown(wait=True, cancel_futures=True)

    def _count(self, byte_count: int) -> None:
        if self._stopped.is_set():
            raise HashingStopped
        with self._bytes_read_lock:
            self.bytes_read += byte_count
