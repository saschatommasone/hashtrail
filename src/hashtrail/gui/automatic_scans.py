"""Scanning roots according to their schedules (see scan/schedule.py), as long as the window is open."""

import sqlite3
from datetime import date, datetime, timedelta

import structlog
from PyQt6.QtCore import QObject, QTimer

from hashtrail.catalog.discards import state_of_discards
from hashtrail.catalog.lock import is_locked
from hashtrail.catalog.roots import Root
from hashtrail.errors import HashtrailError
from hashtrail.gui.jobs import ReportProgress
from hashtrail.gui.scan_runner import ScanRequest, ScanRunner
from hashtrail.gui.session import Session
from hashtrail.scan.scanner import roots_to_scan_again
from hashtrail.steps import StopCheck

LOOK_EVERY_MS = 60_000
FIRST_LOOK_AFTER_MS = 5_000  # first let the window open, or let the user finish changing schedules
# If a scan can't even begin, the catalog knows nothing about it. E.g. a NAS can be switched off.
TRY_AGAIN_AFTER = timedelta(hours=1)

log = structlog.get_logger(__name__)


class AutomaticScans(QObject):
    """Looks every minute which roots are due and connected, and scans them.

    That is only done for the catalog that the window was opened with. Other catalogs are opened to look at
    them, e.g. a copy from before a root was removed, and must stay as they are.

    When it looks, it also notices if another program has changed something, e.g. if the background job has scanned a root.
    """

    def __init__(self, session: Session, scans: ScanRunner):
        super().__init__(scans)
        self._session = session
        self._scans = scans
        self._is_looking = False
        self._not_before: dict[str, datetime] = {}  # name of a root -> when it may be tried again
        self._stopped_on: date | None = None  # the day on which the user has stopped a scan
        # What the pages show (see _state_of): they are made after this, and refreshed after `_remember_state`.
        self._state_shown = self._current_state()
        scans.card.cancel_requested.connect(self._user_wants_quiet)
        session.catalog_changed.connect(self._remember_state)

        self._timer = QTimer(self)
        self._timer.setInterval(LOOK_EVERY_MS)
        self._timer.timeout.connect(self.look)
        self._timer.start()
        self._soon = QTimer(self)
        self._soon.setSingleShot(True)
        self._soon.setInterval(FIRST_LOOK_AFTER_MS)
        self._soon.timeout.connect(self.look)
        self.look_soon()

    def look_soon(self) -> None:
        """Look in a few seconds, e.g. because a schedule was changed."""
        self._soon.start()

    def stop(self) -> None:
        """Don't look anymore: the window is being closed."""
        self._timer.stop()
        self._soon.stop()

    def look(self) -> None:
        """Scan what is due. If something is being scanned or imported here, the next look is soon enough.

        So it is if the last look isn't over yet: a network share that is gone can take minutes to answer.
        """
        if self._is_looking or self._session.is_collecting():
            return
        self._is_looking = True
        catalog = self._session.catalog_path

        def work(db: sqlite3.Connection, report_progress: ReportProgress, should_stop: StopCheck) -> tuple[list[Root], tuple]:
            # Runs in the background.
            return roots_to_scan_again(db, only_due=True).connected, _state_of(db)

        def finish(result: tuple[list[Root], tuple] | None) -> None:
            self._is_looking = False
            if result is not None and self._session.catalog_path == catalog:  # else, this is about another catalog
                self._looked(*result)

        self._session.run_in_background(
            work, on_success=finish, on_failure=lambda error: finish(None)  # the next look will tell
        )

    def _looked(self, due_roots: list[Root], state: tuple) -> None:
        if state != self._state_shown:
            self._session.catalog_changed.emit()  # that was another program: show what it has done
        if not self._session.shows_other_catalog() and self._stopped_on != date.today():
            self._scan(due_roots)

    def _remember_state(self) -> None:
        """All pages are refreshed right after this. So what is there now is no news anymore, but whatever comes later is.

        For example, the end of a scan that another program is in the middle of.
        """
        self._state_shown = self._current_state()

    def _current_state(self) -> tuple | None:
        try:
            with self._session.catalog() as db:
                return _state_of(db)
        except (HashtrailError, sqlite3.Error):  # e.g. somebody has moved it away: the pages say so
            return None

    def _scan(self, due_roots: list[Root]) -> None:
        now = datetime.now()
        roots = [root for root in due_roots if self._not_before.get(root.name, now) <= now]
        if not roots or self._session.is_collecting():  # the user can have started something in the meantime
            return
        for root in roots:
            self._not_before[root.name] = now + TRY_AGAIN_AFTER
            log.info("scan.due", root=root.name, schedule=root.schedule, started_by="window")
        self._scans.run([ScanRequest(root.address, root.name, is_automatic=True) for root in roots])

    def _user_wants_quiet(self) -> None:
        """Who stops a scan doesn't want the next one to begin by itself a minute later."""
        self._stopped_on = date.today()


def _state_of(db: sqlite3.Connection) -> tuple:
    """Something that is different after every scan, while one is running, and if anything about a root or about what was discarded was changed."""
    highest_id, count, running = db.execute("SELECT MAX(id), COUNT(*), SUM(status = 'running') FROM scan").fetchone()
    is_somebody_scanning = bool(running) and is_locked(db)  # if not, that program was killed (see root_summaries)
    roots = db.execute("SELECT id, name, path, host, excludes, schedule FROM root ORDER BY id")
    return highest_id, count, running, is_somebody_scanning, state_of_discards(db), *map(tuple, roots)
