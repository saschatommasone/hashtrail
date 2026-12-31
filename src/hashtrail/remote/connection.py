"""Starting the helper on another machine over SSH, and talking with it.

hashtrail runs `ssh HOST python3 -c BOOTSTRAP`, sends helper.py over the connection and
runs it there. The helper lists folders and hashes the files hashtrail asks for; its
description explains the messages. The other machine needs nothing but ssh access and
python3 (3.6 or newer).
"""

import json
import queue
import shlex
import subprocess
import tempfile
import threading
from collections.abc import Iterator, Sequence
from concurrent.futures import Future, InvalidStateError
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

import structlog

from hashtrail.catalog.roots import SSH_HOST_PREFIX
from hashtrail.catalog.sql import to_sqlite_integer
from hashtrail.errors import HashtrailError
from hashtrail.paths import catalog_name, join
from hashtrail.scan.excludes import ExcludeRules
from hashtrail.scan.hashing import HashOutcome
from hashtrail.scan.listing import NO_REAL_FILES, FolderListing, ObservedFile, Skipped, file_on_disk
from hashtrail.scan.results import ScanCancelled
from hashtrail.steps import StopCheck

log = structlog.get_logger(__name__)

HELPER_SOURCE = (Path(__file__).parent / "helper.py").read_bytes()
PROTOCOL = 7  # must match PROTOCOL in helper.py

# What the other machine runs: read the helper's code from stdin (first its length in
# bytes, on a line of its own), then run it. After that, stdin and stdout carry the
# conversation with the helper.
BOOTSTRAP = (
    "import sys; "
    "exec(compile(sys.stdin.buffer.read(int(sys.stdin.buffer.readline())), 'hashtrail-helper', 'exec'))"
)

# Notice within about a minute if the other machine is gone, instead of waiting forever.
# The user's own options come first on the command line, and ssh prefers those.
TIMEOUT_OPTIONS = ("-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4")

SECONDS_TO_WAIT_FOR_END = 5
CHECK_FOR_STOP_EVERY_SECONDS = 0.2

# What ssh says if the other machine accepted no key, e.g. "me@nas: Permission denied (publickey,password)."
KEY_REFUSED = "Permission denied ("

_CONNECTION_LOST = object()  # put into the queues when the helper's output ends


@dataclass(frozen=True)
class SshAddress:
    """A folder on another machine, written as ssh://[USER@]HOST[:PORT]/PATH."""

    netloc: str  # [USER@]HOST[:PORT], as written
    path: str  # the folder on that machine; "~/..." means in the home folder

    @property
    def host_label(self) -> str:
        """How roots on that machine are marked in the catalog: "ssh://[USER@]HOST[:PORT]"."""
        return SSH_HOST_PREFIX + self.netloc

    def ssh_arguments(self) -> list[str]:
        """The machine as arguments of the ssh command: [-p PORT] [USER@]HOST."""
        parts = urlsplit(self.host_label)
        host = self.netloc.rpartition("@")[2]
        if parts.port is not None:
            host = host.rpartition(":")[0]
        host = host.strip("[]")  # URLs write IPv6 addresses in brackets; ssh doesn't want them
        destination = f"{parts.username}@{host}" if parts.username else host
        return (["-p", str(parts.port)] if parts.port is not None else []) + [destination]


@dataclass(frozen=True)
class SshSettings:
    """How to connect to another machine."""

    remote_python: str = "python3"
    options: tuple[str, ...] = ()  # more arguments for the ssh command
    # Whether ssh may ask for a password in the terminal. The GUI has no terminal: there, ssh
    # fails instead of waiting for an answer, and what it says becomes part of the error message.
    has_terminal: bool = True


def is_ssh_address(text: str) -> bool:
    return text.startswith(SSH_HOST_PREFIX)


def parse_ssh_address(text: str) -> SshAddress:
    """ "ssh://nas/volume1/photos" -> SshAddress(netloc="nas", path="/volume1/photos")."""
    problem = f"Not an SSH address: {text!r}. Write it as ssh://HOST/PATH, e.g. ssh://nas/volume1/photos."
    address = text.removeprefix(SSH_HOST_PREFIX)
    kind, is_other_kind, _ = address.partition("://")
    if is_other_kind and "/" not in kind:  # e.g. smb://nas/photos, as the Finder shows it for a network disk
        raise HashtrailError(
            f"{kind}://… is not an SSH address. Write it as ssh://HOST/PATH, where PATH is the folder's place on that "
            "machine, e.g. ssh://nas/volume1/photos."
        )
    # Only the part with the host is read like a URL: in a folder's name, "#" and "?" are normal characters.
    netloc, slash, path = address.partition("/")
    netloc = netloc.removesuffix(":")  # "nas:/photos", as scp writes it: no port, just the end of the host
    path = slash + path
    try:
        parts = urlsplit(SSH_HOST_PREFIX + netloc)
        parts.port  # noqa: B018 (raises ValueError for a port that isn't a number)
    except ValueError:
        raise HashtrailError(problem) from None
    # A user or host that starts with "-" would be taken for an option by the ssh command, also in "ssh://@-x/photos".
    if (
        not is_ssh_address(text)
        or not parts.hostname
        or parts.netloc != netloc
        or any(part.startswith("-") for part in netloc.split("@"))
        or not path
    ):
        raise HashtrailError(problem)
    return SshAddress(netloc, path[1:] if path.startswith("/~") else path)  # ssh://nas/~/photos


def ssh_command(address: SshAddress, remote_command: str, ssh_options: Sequence[str]) -> list[str]:
    """The command line that runs `remote_command` on the other machine. Tests replace it."""
    return ["ssh", *ssh_options, *TIMEOUT_OPTIONS, *address.ssh_arguments(), remote_command]


class RemoteFolderNotFound(HashtrailError):
    """The folder isn't there on the other machine. `is_gone`: it was deleted or moved (see helper.py)."""

    def __init__(self, folder: PurePosixPath, machine: str, is_gone: bool):
        self.folder = folder
        self.is_gone = is_gone
        super().__init__(f"{folder} is not a folder on {machine}.")


class RemoteConnection:
    """The helper, running on another machine. Use it as a context manager:

        with RemoteConnection(address) as remote:
            folder = remote.real_folder(address.path)
            for listing in remote.walk(folder, "", excludes, jobs=4):
                ...
    """

    def __init__(
        self,
        address: SshAddress,
        settings: SshSettings = SshSettings(),
        should_stop: StopCheck = lambda: False,
    ):
        """`should_stop` is asked while waiting for an answer. If it returns True, ScanCancelled is raised."""
        self.address = address
        self._should_stop = should_stop
        self.bytes_read = 0  # by the helper so far, for all files together
        self._send_lock = threading.Lock()
        self._pending_lock = threading.Lock()  # guards the next three fields
        self._pending_hashes: dict[int, Future[HashOutcome]] = {}
        self._next_hash_id = 0
        self._connection_lost = False
        self._replies: queue.Queue = queue.Queue()  # answers to hello, realpath and find_gone
        self._walk_messages: queue.Queue = queue.Queue()  # the folders of a running walk
        # What ssh and the other machine say, if there is no terminal to show it.
        self._error_output = None if settings.has_terminal else tempfile.TemporaryFile()
        self._process = self._start_ssh(settings)
        threading.Thread(target=self._read_messages, name="ssh-reader", daemon=True).start()

        try:
            self._send_raw(f"{len(HELPER_SOURCE)}\n".encode("ascii") + HELPER_SOURCE)
            hello = self._next_reply()
            if hello.get("type") != "hello" or hello.get("protocol") != PROTOCOL:
                raise HashtrailError(f"The helper on {address.netloc} answered unexpectedly: {hello}")
        except BaseException:
            self.close()
            raise
        log.info("remote.connected", host=address.netloc, python=hello.get("python"))

    def __enter__(self) -> "RemoteConnection":
        return self

    def __exit__(self, *exception_info: object) -> None:
        self.close()

    # --- what the helper can do --------------------------------------------------------------

    def real_folder(self, path: str) -> PurePosixPath:
        """The folder's absolute path on the other machine, with symbolic links resolved."""
        about_folder = self._ask_about(path)
        folder = PurePosixPath(about_folder["path"])
        if not about_folder["is_dir"]:
            raise RemoteFolderNotFound(folder, self.address.netloc, about_folder["is_gone"])
        return folder

    def has_content(self, path: str) -> bool:
        """False if the folder isn't there, or is empty (see helper.py)."""
        return self._ask_about(path)["has_content"]

    def find_gone(self, root_folder: PurePosixPath, paths: Sequence[str]) -> list[str]:
        """Which of these files in the root are certainly not there anymore (see helper.py)."""
        self._send({"command": "find_gone", "root": str(root_folder), "paths": list(paths)})
        return self._next_reply()["paths"]

    def _ask_about(self, path: str) -> dict:
        self._send({"command": "realpath", "path": path})
        return self._next_reply()

    def walk(
        self, top: PurePosixPath, top_path: str, excludes: ExcludeRules, jobs: int
    ) -> Iterator[FolderListing | None]:
        """Like walk_folders in scan/walker.py, but on the other machine.

        `top_path` is the catalog path of `top`. `jobs` files are hashed at the same time
        there. Yields None now and then while waiting, so the scan can be stopped.
        """
        depth = len(top_path.split("/")) if top_path else 0
        self._send(
            {"command": "walk", "top": str(top), "depth": depth, "excludes": list(excludes.patterns), "jobs": jobs}
        )
        while True:
            try:
                message = self._walk_messages.get(timeout=CHECK_FOR_STOP_EVERY_SECONDS)
            except queue.Empty:
                yield None
                continue
            if message is _CONNECTION_LOST:
                raise self._connection_lost_error()
            if message["type"] == "walk_done":
                return
            if message["type"] == "walk_failed":
                raise HashtrailError(f"Listing {top} on {self.address.netloc} failed: {message['message']}")
            yield _folder_listing(message, top, top_path, excludes)

    def request_hash(self, file: ObservedFile) -> Future[HashOutcome]:
        """Ask the helper to hash a file from a listing. The future gets its HashOutcome."""
        future: Future[HashOutcome] = Future()
        with self._pending_lock:
            if self._connection_lost:
                future.set_exception(self._connection_lost_error())
                return future
            self._next_hash_id += 1
            hash_id = self._next_hash_id
            self._pending_hashes[hash_id] = future
        self._send({"command": "hash", "id": hash_id, "path": str(file.disk_path)})
        return future

    def hasher(self) -> "RemoteHasher":
        """A hasher for the recorder (see scan/hashing.py) that hashes on the other machine."""
        return RemoteHasher(self)

    def close(self) -> None:
        """Tell the helper to stop, and wait for ssh to end."""
        self._send({"command": "quit"})
        try:
            self._process.stdin.close()
        except OSError:
            pass
        try:
            self._process.wait(timeout=SECONDS_TO_WAIT_FOR_END)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()
        if self._error_output is not None:
            self._error_output.close()

    # --- the ssh process ---------------------------------------------------------------------

    def _start_ssh(self, settings: SshSettings) -> subprocess.Popen:
        remote_command = f"{shlex.quote(settings.remote_python)} -u -c {shlex.quote(BOOTSTRAP)}"
        options = settings.options if settings.has_terminal else (*settings.options, "-o", "BatchMode=yes")
        try:
            return subprocess.Popen(
                ssh_command(self.address, remote_command, options),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self._error_output,  # None: ssh's questions and messages go to the terminal
            )
        except FileNotFoundError:
            raise HashtrailError("The program ssh isn't installed on this computer.") from None

    def _connecting_failed_error(self) -> HashtrailError:
        """Why there was no answer. ssh's exit code tells whether ssh or the other machine failed."""
        try:
            exit_code = self._process.wait(timeout=SECONDS_TO_WAIT_FOR_END)
        except subprocess.TimeoutExpired:
            exit_code = None
        machine = self.address.netloc
        said = self._what_ssh_said()
        if exit_code == 255:
            command = " ".join(["ssh", *self.address.ssh_arguments()])
            hint = f"Check that this works in a terminal: {command}"
            if self._error_output is not None:
                hint += " (without asking for a password, so with an SSH key)"
            if KEY_REFUSED in said:
                # A setting such as SSH_AUTH_SOCK in ~/.zshrc isn't known to an app, nor to a job in the background.
                hint += (
                    ". If it does, your key probably comes from an SSH agent that only the terminal knows, such as gpg-agent. "
                    "Then set IdentityAgent for this machine in ~/.ssh/config: see “Folders on other machines” in the "
                    "documentation of hashtrail."
                )
            return HashtrailError(f"Can't connect to {machine} over SSH.{said} {hint}")
        if exit_code == 127:
            return HashtrailError(f"python3 was not found on {machine}. It is needed there to read the files.{said}")
        return HashtrailError(f"hashtrail's helper on {machine} ended unexpectedly (exit code {exit_code}).{said}")

    def _connection_lost_error(self) -> HashtrailError:
        return HashtrailError(
            f"The connection to {self.address.netloc} was lost. Everything read so far is kept: "
            "scan again to continue."
        )

    def _what_ssh_said(self) -> str:
        """The last lines of ssh's own messages, if they aren't in the terminal anyway."""
        if self._error_output is None:
            return ""
        self._error_output.seek(0)
        lines = self._error_output.read().decode("utf-8", "replace").split("\n")
        said = " ".join(line.strip() for line in lines[-6:] if line.strip())
        return f" It says: {said}" if said else ""

    # --- messages ----------------------------------------------------------------------------

    def _send(self, request: dict) -> None:
        self._send_raw(json.dumps(request, ensure_ascii=True).encode("ascii") + b"\n")

    def _send_raw(self, data: bytes) -> None:
        with self._send_lock:
            try:
                self._process.stdin.write(data)
                self._process.stdin.flush()
            except (OSError, ValueError):  # the connection is gone (ValueError: stream closed)
                pass  # the reader thread notices that, and reports it

    def _next_reply(self) -> dict:
        while True:
            try:
                message = self._replies.get(timeout=CHECK_FOR_STOP_EVERY_SECONDS)
                break
            except queue.Empty:
                if self._should_stop():
                    raise ScanCancelled(f"Stopped while waiting for an answer of {self.address.netloc}.") from None
        if message is _CONNECTION_LOST:
            raise self._connecting_failed_error()
        return message

    def _read_messages(self) -> None:
        """Runs in its own thread: hands each message of the helper to whoever waits for it."""
        try:
            for line in self._process.stdout:
                try:
                    message = json.loads(line)
                    kind = message["type"]
                except (ValueError, TypeError, KeyError):
                    # e.g. a greeting printed by the startup files of the other machine's shell
                    log.info("remote.unexpected_output", line=line[:200].decode("utf-8", "replace").rstrip())
                    continue
                if kind == "hash":
                    self._deliver_hash(message)
                elif kind == "progress":
                    self.bytes_read = message["bytes_read"]
                elif kind in ("folder", "walk_done", "walk_failed"):
                    self._walk_messages.put(message)
                else:
                    self._replies.put(message)
        finally:
            self._fail_pending_hashes()
            self._walk_messages.put(_CONNECTION_LOST)
            self._replies.put(_CONNECTION_LOST)

    def _deliver_hash(self, message: dict) -> None:
        with self._pending_lock:
            future = self._pending_hashes.pop(message["id"], None)
        if future is None:
            return
        sha256, mtime_ns = message.get("sha256"), message.get("mtime_ns")
        outcome = HashOutcome(
            sha256=bytes.fromhex(sha256) if sha256 else None,
            size=message.get("size"),
            mtime_ns=to_sqlite_integer(mtime_ns) if mtime_ns is not None else None,
            error=message.get("error"),
            vanished=message.get("vanished", False),
        )
        try:
            future.set_result(outcome)
        except InvalidStateError:
            pass  # the scan cancelled this file in the meantime

    def _fail_pending_hashes(self) -> None:
        with self._pending_lock:
            self._connection_lost = True
            pending = list(self._pending_hashes.values())
            self._pending_hashes.clear()
        for future in pending:
            try:
                future.set_exception(self._connection_lost_error())
            except InvalidStateError:
                pass


class RemoteHasher:
    """Hashes files on the other machine; the recorder uses it like LocalHasher."""

    def __init__(self, connection: RemoteConnection):
        self._connection = connection

    @property
    def bytes_read(self) -> int:
        return self._connection.bytes_read

    def submit(self, file: ObservedFile) -> Future[HashOutcome]:
        return self._connection.request_hash(file)

    def close(self) -> None:
        pass  # the connection is closed by whoever opened it


def _folder_listing(message: dict, top: PurePosixPath, top_path: str, excludes: ExcludeRules) -> FolderListing:
    """Turn a "folder" message into a FolderListing, as the local walker makes it."""
    relative = message["path"]  # names exactly as on disk, "/"-separated; "" is `top` itself
    folder_path = join(top_path, catalog_name(relative)) if relative else top_path
    if "error" in message:
        return FolderListing(folder_path, error=message["error"])

    folder_on_disk = top / relative if relative else top  # a path on the other machine
    listing = FolderListing(folder_path, disk=message["disk"])
    for name_on_disk, size, mtime_ns, inode, links in message["files"]:
        listing.files.append(file_on_disk(name_on_disk, folder_on_disk, size, mtime_ns, inode, links))
    for name_on_disk, reason in message["unreadable"]:
        listing.unreadable[catalog_name(name_on_disk)] = reason
    for name_on_disk, kind in message["skipped"]:
        listing.skipped.append(Skipped(name_on_disk, kind == "folder", NO_REAL_FILES if kind == "other" else excludes.pattern_for(name_on_disk)))
    return listing
