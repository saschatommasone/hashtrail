"""Making backups of the catalog and the log when it is time for one (see backups.py), as long as the window is open."""

import sqlite3

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from hashtrail import notifications
from hashtrail.backups import back_up_if_due
from hashtrail.gui.desktop import is_somebody_looking
from hashtrail.gui.jobs import ReportProgress
from hashtrail.gui.session import Session
from hashtrail.steps import StopCheck

LOOK_AFTER_MS = 3_000  # after a scan: maybe the next one begins at once
FIRST_LOOK_AFTER_MS = 10_000  # first let the window open
LOOK_EVERY_MS = 3_600_000  # the disk for the backups may have been connected in the meantime


class AutomaticBackups(QObject):
    """Looks whether a backup is due: after a scan or an import, after the window was opened, and every hour.

    That is only done for the catalog that the window was opened with. Others are only opened to look at them, e.g. one of
    the backups itself.
    """

    changed = pyqtSignal()  # there is a new backup, or a new problem

    def __init__(self, session: Session):
        super().__init__(session)
        self._session = session
        self._is_looking = False
        self._soon = QTimer(self)
        self._soon.setSingleShot(True)
        self._soon.timeout.connect(self.look)
        self._regularly = QTimer(self)
        self._regularly.setInterval(LOOK_EVERY_MS)
        self._regularly.timeout.connect(self.look)
        self._regularly.start()
        session.collecting_changed.connect(lambda: self._soon.start(LOOK_AFTER_MS))
        self._soon.start(FIRST_LOOK_AFTER_MS)

    def stop(self) -> None:
        """Don't look anymore: the window is being closed."""
        self._soon.stop()
        self._regularly.stop()

    def look(self) -> None:
        """Make a backup if one is due. If something is being scanned or imported, that comes first: then it looks again."""
        if self._is_looking or self._session.is_collecting() or self._session.shows_other_catalog():
            return
        self._is_looking = True
        catalog, is_watched = self._session.catalog_path, is_somebody_looking()

        def work(db: sqlite3.Connection, report_progress: ReportProgress, should_stop: StopCheck) -> None:  # runs in the background
            notifications.tell_about_backup(catalog, back_up_if_due(db), is_watched)

        def finish(outcome: object) -> None:
            self._is_looking = False
            self.changed.emit()

        self._session.run_in_background(work, on_success=finish, on_failure=finish)
