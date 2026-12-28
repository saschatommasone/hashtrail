"""Asking an open window to do something, e.g. after a click in the menu of the Finder (see finder_actions.py).

Each click starts hashtrail anew. If there is a window for this catalog already, that one should answer, and not a second
one. So the new program writes the request to a small file next to the catalog, and the window looks there twice a second.

Whether there is a window, is told by a lock on another file. The system releases it when the program ends, even if it crashes.
"""

import json
import os
import time
import uuid
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import IO

import structlog
from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from hashtrail.settings import request_file_for, window_lock_file_for

try:
    import fcntl
except ImportError:  # not available on Windows: there, every request opens a window of its own
    fcntl = None

log = structlog.get_logger(__name__)

LOOK_EVERY_MS = 500
SECONDS_TO_ANSWER = 5.0  # else, the window hangs, or waits for an answer of the user

OPEN, WHERE, CHECK, COMPARE, ADD = "open", "where", "check", "compare", "add"


@dataclass(frozen=True)
class Request:
    """What the window should do with some files or folders."""

    action: str  # one of the constants above. OPEN: the same as if they were dropped onto the window
    paths: tuple[str, ...]


def make_request(action: str, paths: Sequence[str]) -> Request:
    return Request(action, tuple(os.path.abspath(path) for path in paths))  # the window is in another folder


def hand_over(catalog: Path, request: Request) -> bool:
    """Let an open window do it. False if there is none, or if it doesn't take the request."""
    if not _has_window(catalog):
        return False
    file, own_id = request_file_for(catalog), uuid.uuid4().hex
    unfinished = file.with_name(f"hashtrail-{own_id}.unfinished")
    give_up_at = time.monotonic() + SECONDS_TO_ANSWER
    try:
        unfinished.write_text(json.dumps({**asdict(request), "id": own_id}), encoding="utf-8")
        while not _put_there(unfinished, file):  # another request is first: somebody has clicked twice
            if time.monotonic() > give_up_at:
                return False
            time.sleep(0.02)
        while _id_of(file) == own_id:  # as soon as it is taken, the next one can be there
            if time.monotonic() > give_up_at:
                file.unlink(missing_ok=True)
                return False
            time.sleep(0.02)
        return True
    except OSError:
        return False
    finally:
        unfinished.unlink(missing_ok=True)


def _put_there(unfinished: Path, file: Path) -> bool:
    """Give a request the name that the window looks for. False if another one has it: that one must not be replaced."""
    try:
        os.link(unfinished, file)
    except FileExistsError:
        return False
    except OSError:  # this disk doesn't know hard links, e.g. exFAT. Then this is nearly as good
        if file.exists():
            return False
        unfinished.replace(file)
    return True


def _id_of(file: Path) -> str | None:
    """Whose request it is. None if there is none."""
    try:
        return json.loads(file.read_text(encoding="utf-8")).get("id")
    except (OSError, ValueError, AttributeError):
        return None


def _has_window(catalog: Path) -> bool:
    """True if a window has the lock."""
    try:
        lock = _take_lock(catalog)
    except BlockingIOError:
        return True
    except OSError:  # nobody can write there, so no window can have it either
        return False
    if lock is not None:
        lock.close()
    return False


def _take_lock(catalog: Path) -> IO | None:
    """The lock of the window for this catalog. BlockingIOError if another one has it. None if there are no locks here."""
    if fcntl is None:
        return None
    file = open(window_lock_file_for(catalog), "w")
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        file.close()
        raise
    return file


class RequestInbox(QObject):
    """Takes the requests for the window. If there are several windows for a catalog, only the first one does."""

    received = pyqtSignal(object)

    def __init__(self, parent: QObject, catalog: Path):
        super().__init__(parent)
        self._file = request_file_for(catalog)
        try:
            self._lock = _take_lock(catalog)
        except OSError:  # there is another window already, or nobody can write there
            self._lock = None
        self._timer = QTimer(self)
        self._timer.setInterval(LOOK_EVERY_MS)
        self._timer.timeout.connect(self.look)
        if self._lock is not None:
            self._file.unlink(missing_ok=True)  # from a time when nobody was there to take it
            self._timer.start()

    def look(self) -> None:
        if not self._file.exists():
            return
        try:
            content = json.loads(self._file.read_text(encoding="utf-8"))
            self._file.unlink()
            request = Request(str(content["action"]), tuple(map(str, content["paths"])))
        except (OSError, ValueError, KeyError, TypeError) as error:
            log.info("gui.request_not_understood", reason=str(error))
            self._file.unlink(missing_ok=True)
            return
        self.received.emit(request)

    def close(self) -> None:
        """Don't take anything anymore: the window is being closed."""
        self._timer.stop()
        if self._lock is not None:
            self._lock.close()
            self._lock = None
