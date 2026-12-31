"""Running long tasks (scans, imports, big queries) without freezing the window.

A task is a function `work(db, report_progress, should_stop)`:

    db               its own catalog connection (SQLite connections can't be shared
                     between threads)
    report_progress  call it with progress information (e.g. ScanProgress)
    should_stop      returns True once the user asked to cancel

The task's return value, its progress reports, or the exception it raised arrive in the
GUI thread through the signals `succeeded`, `progress` and `failed`. And `step` says what an
analysis is doing right now (see steps.py).
"""

import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import structlog
from PyQt6.QtCore import QThread, pyqtSignal

from hashtrail.catalog.database import open_catalog
from hashtrail.errors import HashtrailError
from hashtrail.steps import StopCheck, listening

log = structlog.get_logger(__name__)

ReportProgress = Callable[[Any], None]
Work = Callable[[sqlite3.Connection, ReportProgress, StopCheck], Any]


class BackgroundJob(QThread):
    """One piece of work in a thread of its own, with its own connection to the catalog."""

    progress = pyqtSignal(object)
    step = pyqtSignal(object)
    succeeded = pyqtSignal(object)
    failed = pyqtSignal(object)

    def __init__(self, catalog_path: Path, work: Work, collects: bool = False):
        super().__init__()
        self.collects = collects  # whether it is a scan or import, i.e. changes the catalog
        self._catalog_path = catalog_path
        self._work = work
        self._stop_requested = threading.Event()

    def request_stop(self) -> None:
        """Ask the task to stop. It stops at its next check of `should_stop`."""
        self._stop_requested.set()

    def silence(self) -> None:
        """Nobody hears of this job anymore, not even of a result that is already on its way.

        For jobs whose page is about to be deleted: PyQt would crash if a result reached it then.
        """
        for signal in (self.progress, self.step, self.succeeded, self.failed, self.finished):
            if self.receivers(signal) > 0:
                signal.disconnect()

    def run(self) -> None:
        """Runs in the background thread."""
        try:
            db = open_catalog(self._catalog_path, must_exist=True)
            try:
                with listening(self.step.emit):
                    result = self._work(db, self.progress.emit, self._stop_requested.is_set)
            finally:
                db.close()
        except Exception as error:  # handed to the GUI, which shows it
            if not isinstance(error, HashtrailError):
                log.exception("gui.job_failed")  # not expected: keep all details in the log
            self.failed.emit(error)
        else:
            self.succeeded.emit(result)
