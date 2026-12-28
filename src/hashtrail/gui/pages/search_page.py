"""What the pages "Duplicates" and "Similar folders" have in common: filters, and their results."""

import sqlite3
from collections.abc import Callable, Sequence
from typing import Any

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QCheckBox, QWidget

from hashtrail.analysis.blind_spots import doubts_about_places
from hashtrail.gui.dialogs import error_text
from hashtrail.gui.jobs import Work
from hashtrail.gui.session import LatestSearch, Session
from hashtrail.gui.widgets import Choice, RootChoice, hint_label

FILTER_DELAY_MS = 300  # wait for the user to finish changing the filters


class SearchPage(QWidget):
    """A page whose results always match its filters and the catalog.

    It searches when it is shown for the first time, when a filter changes, and when the
    catalog has changed. A new search replaces the one before.

    Subclasses implement the methods below that raise NotImplementedError, put `doubts_label` into their
    layout, and call `watch_filters` when their widgets are ready.
    """

    def __init__(self, session: Session):
        super().__init__()
        self.session = session
        self.root_choice = RootChoice(session, first_choice="All roots")
        self.doubts_label = hint_label()  # why files in the results may not be there anymore
        self.doubts_label.hide()
        self._search = LatestSearch(session)
        self._is_outdated = True  # there are no results yet, or the catalog has changed since
        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(FILTER_DELAY_MS)
        self._filter_timer.timeout.connect(self.find)
        session.catalog_changed.connect(self._catalog_changed)

    # --- for the subclasses ------------------------------------------------------------------

    def make_search(self) -> Work:
        """The search for the current filters, to be run in the background (see jobs.py)."""
        raise NotImplementedError

    def find_doubts(self) -> Callable[[sqlite3.Connection, Sequence[str]], list[str]]:
        """Finds out why the results for the current filters may be wrong (see analysis/blind_spots.py)."""
        return doubts_about_places

    def show_results(self, results: Any) -> None:
        raise NotImplementedError

    def show_message(self, text: str) -> None:
        """Show a text instead of results."""
        raise NotImplementedError

    def watch_filters(self, *filters: Choice | QCheckBox) -> None:
        """Search again whenever one of these widgets is changed."""
        for widget in (self.root_choice, *filters):
            changed = widget.toggled if isinstance(widget, QCheckBox) else widget.currentIndexChanged
            changed.connect(self.filter_changed)

    def filter_changed(self) -> None:
        """Search again in a moment. A search that is running is dropped now: its results don't belong to the new filters."""
        self._search.drop()
        self._filter_timer.start()

    # --- searching ---------------------------------------------------------------------------

    def find(self) -> None:
        """Search with the current filters, in the background."""
        self._is_outdated = False
        self._filter_timer.stop()
        self.show_message("Searching…")
        self._show_doubts([])
        search, find_doubts, root_name = self.make_search(), self.find_doubts(), self.root_choice.value()

        def work(db, report_progress, should_stop) -> tuple[Any, list[str]]:  # runs in the background
            results = search(db, report_progress, should_stop)
            return results, find_doubts(db, [root_name] if root_name else [])

        self._search.start(work, self._search_finished, self._search_failed)

    def _search_finished(self, outcome: tuple[Any, list[str]]) -> None:
        results, doubts = outcome
        self.show_results(results)
        self._show_doubts(doubts)

    def _show_doubts(self, doubts: Sequence[str]) -> None:
        self.doubts_label.setText("\n".join(f"But: {doubt}" for doubt in doubts))
        self.doubts_label.setVisible(bool(doubts))

    def is_searching(self) -> bool:
        return self._search.is_running()

    def nothing_found_text(self, text: str) -> str:
        """`text`, unless the reason is simply that nothing was scanned yet."""
        return text if self.root_choice.has_roots() else "The catalog is empty. Scan a folder on the page “Roots” first."

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._is_outdated:
            self.find()

    def _catalog_changed(self) -> None:
        self._is_outdated = True
        if self.isVisible():
            self.find()

    def _search_failed(self, error: Exception) -> None:
        self.show_message(error_text(error))
