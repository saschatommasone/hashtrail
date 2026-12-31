"""Showing how far a scan is, and stopping it with Ctrl-C."""

import signal
import sys
from types import FrameType

from rich.console import Console
from rich.progress import BarColumn, Progress, TaskProgressColumn, TextColumn

from hashtrail.scan.progress import ScanProgress


class ScanDisplay:
    """A progress bar for a scan. Use it as a context manager:

        with ScanDisplay() as display:
            scan_address(db, folder, on_progress=display.show, should_stop=display.should_stop)

    The first Ctrl-C lets the scan stop in good order; the second one ends it at once.
    """

    def __init__(self, verbose: bool = False):
        self._stop_requested = False
        self._progress = Progress(
            TextColumn("{task.description}"),
            BarColumn(bar_width=30),
            TaskProgressColumn(),
            TextColumn("{task.fields[details]}"),
            console=Console(stderr=True),
            transient=True,  # the bar disappears when the scan is done
            # Between log lines (--verbose) or in a file, a moving bar would only be clutter.
            disable=verbose or not sys.stderr.isatty(),
        )
        self._task = self._progress.add_task("Looking for changes", total=None, details="")

    def __enter__(self) -> "ScanDisplay":
        self._previous_handler = signal.signal(signal.SIGINT, self._on_ctrl_c)
        self._progress.start()
        return self

    def __exit__(self, *exception_info: object) -> None:
        self._progress.stop()
        signal.signal(signal.SIGINT, self._previous_handler)

    def show(self, progress: ScanProgress) -> None:
        if self._stop_requested:
            return
        fraction = progress.fraction
        self._progress.update(
            self._task,
            description=progress.step,
            total=None if fraction is None else 1.0,  # None: a bar that just moves
            completed=fraction or 0.0,
            details=progress.details,
        )

    def should_stop(self) -> bool:
        return self._stop_requested

    def _on_ctrl_c(self, signal_number: int, frame: FrameType | None) -> None:
        """The first time, the scan stops in an orderly way. The second time, the program ends at once."""
        if self._stop_requested:
            raise KeyboardInterrupt
        self._stop_requested = True
        self._progress.update(self._task, description="Stopping", details="")
