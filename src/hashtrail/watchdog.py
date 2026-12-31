"""Noticing that a scan hangs, although nobody is watching it.

If a network disk disappears during a scan, macOS can let the scan wait for days. In the window, the user sees that.
In the background, nobody does, and meanwhile nobody else can scan anything, because the catalog is locked.
"""

import threading
import time
from collections.abc import Callable

from hashtrail.scan.progress import ScanProgress


class Watchdog:
    """During the `with` block, calls `give_up` in another thread if there is no progress for some `seconds`.

    Give `note` to the scan as `on_progress`. (The time during which a Mac sleeps doesn't count.)
    """

    def __init__(self, seconds: float, give_up: Callable[[], None]):
        self._seconds = seconds
        self._give_up = give_up
        self._progress: tuple = ()
        self._last_progress_at = time.monotonic()
        self._is_over = threading.Event()

    def __enter__(self) -> "Watchdog":
        threading.Thread(target=self._watch, name="watchdog", daemon=True).start()
        return self

    def __exit__(self, *exception_info: object) -> None:
        self._is_over.set()

    def note(self, progress: ScanProgress) -> None:
        """Called several times per second, also if nothing has happened since."""
        progress_now = (progress.files_seen, progress.files_read, progress.bytes_read)
        if progress_now != self._progress:
            self._progress, self._last_progress_at = progress_now, time.monotonic()

    def _watch(self) -> None:
        while not self._is_over.wait(self._seconds / 60):
            if time.monotonic() - self._last_progress_at > self._seconds:
                self._give_up()
                return
