"""The line below the roots: when automatic scans run, whether they work, and a switch for the closed window."""

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

from PyQt6.QtCore import QTimer
from PyQt6.QtGui import QHideEvent, QShowEvent
from PyQt6.QtWidgets import QPushButton, QVBoxLayout, QWidget

from hashtrail import launch_agent
from hashtrail.background_scans import describe_automatic_scans
from hashtrail.catalog.roots import list_roots
from hashtrail.gui.dialogs import confirm, show_error
from hashtrail.gui.jobs import ReportProgress
from hashtrail.gui.session import LatestSearch, Session
from hashtrail.gui.widgets import hint_label, row_of, set_tone
from hashtrail.installation import name_for_macos
from hashtrail.steps import StopCheck

REFRESH_EVERY_MS = 5_000  # as long as it is visible: the background job tells here what it has found out
ONLY_LOOKED_AT = "Nothing is scanned automatically in this catalog, because the window was opened with another one."


@dataclass(frozen=True)
class _State:
    """What the line shows."""

    has_schedules: bool = False  # else, there is nothing to tell
    is_other_catalog: bool = False  # opened to look at it, e.g. an old copy (see Session.shows_other_catalog)
    is_switched_on: bool = False
    when: str = ""
    problems: tuple[str, ...] = ()


class AutomaticScansBar(QWidget):
    """Hidden as long as no root has a schedule, and nothing is switched on."""

    def __init__(self, session: Session):
        super().__init__()
        self._session = session
        self._state = _State()
        self._refreshing = LatestSearch(session)
        self.when_label = hint_label()
        self.problems_label = hint_label()
        set_tone(self.problems_label, "bad")
        self.switch = QPushButton()
        self.switch.clicked.connect(self._switch)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        row = row_of(self.when_label, self.switch, spacing=16)
        row.setStretchFactor(self.when_label, 1)
        layout.addLayout(row)
        layout.addWidget(self.problems_label)

        self._timer = QTimer(self)
        self._timer.setInterval(REFRESH_EVERY_MS)
        self._timer.timeout.connect(self.refresh)
        session.catalog_changed.connect(self.refresh)
        self._show(self._state)
        # hashtrail can be somewhere else than when it was switched on.
        self._in_background(lambda: launch_agent.update_if_needed(session.catalog_path))

    # --- what is shown -----------------------------------------------------------------------

    def refresh(self) -> None:
        catalog, is_other_catalog = self._session.catalog_path, self._session.shows_other_catalog()

        def work(db: sqlite3.Connection, report_progress: ReportProgress, should_stop: StopCheck) -> _State:
            has_schedules = any(root.schedule for root in list_roots(db))
            if is_other_catalog:
                return _State(has_schedules, is_other_catalog=True, when=ONLY_LOOKED_AT)
            when, problems = describe_automatic_scans(db, catalog)
            is_switched_on = launch_agent.is_switched_on(catalog)
            return _State(has_schedules, is_switched_on=is_switched_on, when=when, problems=tuple(problems))

        self._refreshing.start(work, self._show, on_failure=lambda error: None)  # the next time will tell

    def _show(self, state: _State) -> None:
        self._state = state
        self.when_label.setText(state.when)
        self.problems_label.setText("\n".join(state.problems))
        self.problems_label.setVisible(bool(state.problems))
        self.switch.setText("Only while it is open" if state.is_switched_on else "Also while it is closed…")
        self.switch.setVisible(launch_agent.is_possible() and not state.is_other_catalog)
        self.setVisible(state.has_schedules or state.is_switched_on)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._timer.start()

    def hideEvent(self, event: QHideEvent) -> None:
        super().hideEvent(event)
        self._timer.stop()

    # --- switching it on and off -------------------------------------------------------------

    def _switch(self) -> None:
        catalog = self._session.catalog_path
        if self._state.is_switched_on:
            self._in_background(launch_agent.switch_off)
        elif confirm(
            self,
            "Scan also while hashtrail is closed?",
            "macOS then starts hashtrail every hour in the background, and hashtrail scans what is due.\n\n"
            f"{_warning_about_other_catalog()}"
            "macOS will tell you about a new background item. It can also ask whether "
            f"“{name_for_macos()}” may read your folders: please allow that, or these folders can't be scanned.\n\n"
            "You can switch it off here at any time.",
            "Switch on",
        ):
            self._in_background(lambda: launch_agent.switch_on(catalog))

    def schedule_changed(self) -> None:
        """Show that. And if macOS has to ask about the folder, let it ask now, while the user is here."""
        self.refresh()
        if self._state.is_switched_on:
            self._in_background(launch_agent.run_now)

    def _in_background(self, action: Callable[[], None]) -> None:
        """Talking to macOS can take some seconds, if it has to end a running job first."""
        self.switch.setEnabled(False)

        def finish(error: Exception | None) -> None:
            self.switch.setEnabled(True)
            if error is not None:
                show_error(self, error)
            self.refresh()

        self._session.run_in_background(
            lambda db, report_progress, should_stop: action(), on_success=finish, on_failure=finish
        )


def _warning_about_other_catalog() -> str:
    """For a catalog that isn't scanned with a closed window yet: what happens to the one that is."""
    other_catalog = launch_agent.catalog_of_job()
    if other_catalog is None:
        return ""
    return f"At the moment, it does that for another catalog, which won't be scanned anymore then: {other_catalog}\n\n"
