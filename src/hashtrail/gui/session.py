"""What all pages share: the catalog file, and the jobs running in the background."""

import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QDeadlineTimer, QObject, pyqtSignal

from hashtrail.analysis.locations import Location
from hashtrail.analysis.outside import OutsideFolder
from hashtrail.catalog.database import open_catalog
from hashtrail.errors import HashtrailError
from hashtrail.gui.jobs import BackgroundJob, Work
from hashtrail.settings import follow_link

PLEASE_WAIT = "Please wait until the running scan or import is done."
SECONDS_TO_STOP = 15.0  # how long quitting waits for the background jobs


class Session(QObject):
    """The open catalog and the running background jobs.

    `catalog_changed` is emitted whenever the catalog's content may have changed (after a
    scan or an import, or when another catalog file was opened); pages refresh then.
    `collecting_changed` is emitted when a scan or an import starts or ends. Only one of
    them can run at a time, so pages switch their buttons off and on again.

    If there is no catalog yet, it is created here, and in `open_other_catalog` if it `may_be_new`. If it is missing later, that is an
    error: somebody has moved it away. A new, empty one would look as if everything was lost.
    """

    catalog_changed = pyqtSignal()
    collecting_changed = pyqtSignal()
    # The user says that a file or folder (ROOT:PATH) was discarded on purpose. Here, because the menu of every file has that. "": they say which one.
    discarding_wanted = pyqtSignal(str)

    def __init__(self, catalog_path: Path):
        super().__init__()
        open_catalog(catalog_path).close()
        self.catalog_path = catalog_path
        self._first_catalog = os.path.realpath(catalog_path)  # the one that the window was opened with
        self._running_jobs: set[BackgroundJob] = set()
        self.outside_folder: OutsideFolder | None = None  # the last one that was read, e.g. a memory card, see analysis/outside.py
        # Folders for which the user has heard that they could be deleted. That can happen any time now, so a copy in there is no reason to
        # delete another folder, too (see `could_go` in analysis/coverage.py).
        self.could_go: list[Location] = []

    @contextmanager
    def catalog(self) -> Iterator[sqlite3.Connection]:
        """A connection for quick queries in the GUI thread; closed after the `with` block."""
        db = open_catalog(self.catalog_path, must_exist=True)
        try:
            yield db
        finally:
            db.close()

    def run_in_background(
        self,
        work: Work,
        on_success: Callable[[Any], None],
        on_failure: Callable[[Exception], None],
        on_progress: Callable[[Any], None] | None = None,
        collects: bool = False,
        on_step: Callable[[Any], None] | None = None,
    ) -> BackgroundJob:
        """Start `work` in a background thread (see jobs.py). The callbacks run in the GUI thread.

        `collects` marks work that changes the catalog, such as a scan or an import. `on_step` hears what an analysis is doing (see steps.py).
        """
        job = BackgroundJob(self.catalog_path, work, collects)
        job.succeeded.connect(on_success)
        job.failed.connect(on_failure)
        if on_progress is not None:
            job.progress.connect(on_progress)
        if on_step is not None:
            job.step.connect(on_step)
        # Keep a reference while the thread runs: Qt crashes if a running thread is deleted.
        self._running_jobs.add(job)
        job.finished.connect(lambda: self._forget(job))
        job.start()
        if collects:
            self.collecting_changed.emit()
        return job

    def is_busy(self) -> bool:
        return bool(self._running_jobs)

    def is_collecting(self) -> bool:
        """True while a scan or import is running."""
        return any(job.collects for job in self._running_jobs)

    def stop_all_jobs(self) -> bool:
        """Ask every running job to stop, and wait until they did (used when quitting).

        Returns False if one doesn't, e.g. because it is waiting for a network disk that is gone.
        """
        for job in self._running_jobs:
            job.request_stop()
        deadline = QDeadlineTimer(int(SECONDS_TO_STOP * 1000))
        have_stopped = [job.wait(deadline) for job in self._running_jobs]
        for job in self._running_jobs:
            job.silence()
        if not all(have_stopped):
            return False  # they stay in the set: Qt crashes if a running thread is deleted
        self._running_jobs.clear()
        return True

    def shows_other_catalog(self) -> bool:
        """True if this isn't the catalog that the window was opened with, but e.g. an old copy.

        Those are only opened to look at them. So nothing in them is scanned automatically.
        """
        return os.path.realpath(self.catalog_path) != self._first_catalog

    def open_other_catalog(self, catalog_path: Path, may_be_new: bool = False) -> None:
        """Switch to another catalog. If that isn't possible, it is an error, and nothing changes.

        Unless it `may_be_new`, it has to be there. The disk of a backup can be gone by now, and an empty catalog in its place would
        look as if there was nothing in the backup.

        It isn't possible during a scan. (An automatic one can begin while the user is choosing the file.) The scans
        that wait in line would go on in the other catalog.
        """
        if self.is_collecting():
            raise HashtrailError(PLEASE_WAIT)
        catalog_path = follow_link(catalog_path)
        if not may_be_new and not catalog_path.exists():
            raise HashtrailError(f"{catalog_path} isn't there anymore. Is its disk connected?")
        open_catalog(catalog_path, must_exist=not may_be_new).close()
        self.catalog_path = catalog_path
        self.could_go = []
        self.catalog_changed.emit()

    def _forget(self, job: BackgroundJob) -> None:
        self._running_jobs.discard(job)
        if job.collects:
            self.collecting_changed.emit()
        job.deleteLater()


class LatestSearch(QObject):
    """Runs searches of which only the latest one counts.

    Starting a search drops the one before: it is asked to stop, and its result is ignored.
    So the results on the screen always belong to what the user asked for last.

    A search on a slow disk can take minutes. A `BusyLine` (widgets.py) shows that it is still running, from these signals.
    """

    began = pyqtSignal()
    stepped = pyqtSignal(object)  # what it is doing right now, see steps.py
    ended = pyqtSignal()  # it is done, has failed, or was dropped

    def __init__(self, session: Session):
        super().__init__()
        self._session = session
        self._job: BackgroundJob | None = None

    def start(
        self,
        work: Work,
        on_success: Callable[[Any], None],
        on_failure: Callable[[Exception], None],
        on_progress: Callable[[Any], None] = lambda progress: None,
    ) -> None:
        """Run `work` in the background, instead of the search that may be running."""
        self.drop()

        def if_latest(callback: Callable[[Any], None]) -> Callable[[Any], None]:
            def deliver(outcome: Any) -> None:
                if self._job is job:
                    self._job = None
                    self.ended.emit()
                    callback(outcome)

            return deliver

        def show_progress(progress: Any) -> None:
            if self._job is job:
                on_progress(progress)

        def show_step(step: Any) -> None:
            if self._job is job:
                self.stepped.emit(step)

        job = self._session.run_in_background(work, if_latest(on_success), if_latest(on_failure), show_progress, on_step=show_step)
        self._job = job
        self.began.emit()

    def is_running(self) -> bool:
        return self._job is not None

    def drop(self) -> None:
        """Forget about the running search, if there is one."""
        if self._job is not None:
            self._job.request_stop()
            self._job = None
            self.ended.emit()
