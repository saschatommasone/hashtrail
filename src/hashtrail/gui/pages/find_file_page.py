"""Page "Find a file": by its name, size, date or hash (see file_search_tab.py), or every place where a content is or was."""

import sqlite3
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QFileDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSplitter,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from hashtrail.analysis.file_history import (
    CHANGED,
    GONE,
    THERE,
    FileVersion,
    Sighting,
    describe_sightings,
    doubts_about_sightings,
    resolve_content_hash,
    sightings_of_content,
    versions_of_file,
)
from hashtrail.catalog.database import one_moment
from hashtrail.catalog.discards import describe_mark
from hashtrail.catalog.roots import require_root
from hashtrail.gui.dialogs import add_place_actions, error_text, show_place
from hashtrail.gui.jobs import ReportProgress
from hashtrail.gui.pages.file_search_tab import FileSearchTab
from hashtrail.gui.session import LatestSearch, Session
from hashtrail.gui.tables import DataTable
from hashtrail.gui.widgets import STOPPED, BestBefore, BusyLine, VerdictLabel, hint_label, page_layout, primary_button, row_of
from hashtrail.output import Column
from hashtrail.steps import StopCheck
from hashtrail.timestamps import format_local
from hashtrail.units import format_size, with_note

NO_PLACE_SELECTED = "Select a place to see every version of the file there."
OUTDATED = "The catalog has changed since. Press “Find” to look again."


def _until(moment: str | None) -> str:
    return format_local(moment) if moment else "still there"


class FindFilePage(QWidget):
    """The page with one tab for looking for files, and one that shows where else a file is."""

    def __init__(self, session: Session):
        super().__init__()
        layout = page_layout(
            self,
            "Find a file",
            "Look for files on all your disks, also on those that aren't connected. Or drag a file into this window, to "
            "see where else it is.",
        )
        self.search_tab = FileSearchTab(session)
        self.places_tab = FilePlacesTab(session)
        self.tabs = QTabWidget()
        self.tabs.addTab(self.search_tab, "By name, size, date or hash")
        self.tabs.addTab(self.places_tab, "Where else is this file?")
        layout.addWidget(self.tabs, stretch=1)
        self.search_tab.details_wanted.connect(self.look_up)

    def look_up(self, what: str | Path) -> None:
        """Find every place of this file (e.g. one that was dropped onto the window)."""
        self.tabs.setCurrentWidget(self.places_tab)
        self.places_tab.look_up(what)


class FilePlacesTab(QWidget):
    """Shows every place and every version of a file."""

    def __init__(self, session: Session):
        super().__init__()
        self.session = session
        self._search = LatestSearch(session)
        self._version_search = LatestSearch(session)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 14, 0, 0)
        layout.setSpacing(12)
        layout.addWidget(
            hint_label(
                "It is found under any name, and even if it has been deleted by now. Places on connected disks are looked at "
                "right now."
            )
        )
        self.query = QLineEdit()
        self.query.setPlaceholderText("A path, a file in the catalog such as pool:Photos/a.jpg, or a SHA-256 (the first 8 digits are enough)")
        self.query.setClearButtonEnabled(True)
        choose_button = QPushButton("Choose file…")
        self.find_button = primary_button("Find")
        query_row = row_of(self.query, choose_button, self.find_button)
        query_row.setStretch(0, 1)
        layout.addLayout(query_row)
        self.verdict = VerdictLabel()
        self.best_before = BestBefore(self.verdict, "Press “Find” to look again.")
        self.doubts_label = hint_label()  # why the file may not be in all of these places, and whether it was discarded on purpose
        self.doubts_label.hide()
        self.busy_line = BusyLine(self._search)
        self.busy_line.stopped.connect(lambda: self.verdict.show_verdict(STOPPED))
        layout.addWidget(self.verdict)
        layout.addWidget(self.busy_line)
        layout.addWidget(self.doubts_label)

        self.places = DataTable(
            [
                Column("location", "Where"),
                Column("state", "State"),
                Column("since", "Since", format_local),
                Column("until", "Until", format_local),
            ],
            stretch=["location"],
            places=["location"],
        )
        self.places.set_row_menu(self._add_place_actions)
        self.versions_title = QLabel(NO_PLACE_SELECTED)
        self.versions_title.setObjectName("SectionTitle")
        self.versions = DataTable(
            [
                Column("number", "Version", align_right=True),
                Column("content", "Content"),
                Column("size", "Size", format_size, align_right=True),
                Column("from", "From", format_local),
                Column("until", "Until", _until),
            ],
            stretch=["content"],
        )
        versions_panel = QWidget()
        versions_layout = QVBoxLayout(versions_panel)
        versions_layout.setContentsMargins(0, 8, 0, 0)
        versions_layout.addWidget(self.versions_title)
        versions_layout.addWidget(self.versions)
        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(self.places)
        splitter.addWidget(versions_panel)
        layout.addWidget(splitter, stretch=1)

        choose_button.clicked.connect(self._choose_file)
        self.find_button.clicked.connect(self.find)
        self.query.returnPressed.connect(self.find)
        self.places.itemSelectionChanged.connect(self._find_versions_of_selected_place)
        self.places.doubleClicked.connect(lambda: show_place(self, session, self.places.selected_key().location))
        session.catalog_changed.connect(self._drop_old_answer)

    def look_up(self, what: str | Path) -> None:
        """Find this file."""
        self.query.setText(str(what))
        self.find()

    def find(self) -> None:
        """Look up the content given in the search field (reading the file, if it is one)."""
        what = self.query.text()  # as it is: a name can end with a space
        if not what.strip():
            return

        def work(db: sqlite3.Connection, report_progress: ReportProgress, should_stop: StopCheck) -> tuple[list[Sighting], list[str], str]:
            # In the background: hashing takes a while.
            sha256 = resolve_content_hash(db, what, should_stop)
            with one_moment(db):
                sightings = sightings_of_content(db, sha256, should_stop, read_again=True)
                return sightings, doubts_about_sightings(db, sightings), describe_mark(db, sha256)

        self._show_places([])
        self.best_before.stop()
        self.verdict.show_verdict("Searching…")
        self._search.start(work, self._show_result, self._search_failed)

    def _drop_old_answer(self) -> None:
        self._search.drop()
        self.best_before.stop()
        if self.verdict.text():
            self.verdict.show_verdict(OUTDATED)
            self._show_places([])

    def _choose_file(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(self, "Choose a file to look up")
        if chosen:
            self.look_up(chosen)

    # --- places ------------------------------------------------------------------------------

    def _show_result(self, result: tuple[list[Sighting], list[str], str]) -> None:
        sightings, doubts, mark = result
        states = Counter(sighting.state for sighting in sightings)
        # Mostly, one of the places is the file itself. So it only has a copy if there are two.
        tone = "good" if states[THERE] > 1 else "bad" if states.keys() <= {GONE, CHANGED} else "neutral"
        self.verdict.show_verdict(describe_sightings(sightings), tone)
        self.best_before.begin()
        self._show_places(sightings, [*(f"But: {doubt}" for doubt in doubts), *filter(None, [mark])])

    def _show_places(self, sightings: Sequence[Sighting], remarks: Sequence[str] = ()) -> None:
        self.doubts_label.setText("\n".join(remarks))
        self.doubts_label.setVisible(bool(remarks))
        rows = [
            {
                "location": sighting.location.label,
                "state": with_note(sighting.state, sighting.note),
                "since": sighting.added_at,
                "until": sighting.removed_at,
            }
            for sighting in sightings
        ]
        self.places.set_rows(rows, keys=sightings)

    def _search_failed(self, error: Exception) -> None:
        self.verdict.show_verdict(error_text(error), "bad")

    def _add_place_actions(self, menu: QMenu, sighting: Sighting) -> None:
        add_place_actions(menu, self, self.session, sighting.location)

    # --- versions ----------------------------------------------------------------------------

    def _find_versions_of_selected_place(self) -> None:
        self._version_search.drop()
        self.versions.set_rows([])
        sighting: Sighting | None = self.places.selected_key()
        if sighting is None:
            self.versions_title.setText(NO_PLACE_SELECTED)
            return
        place = sighting.location
        self.versions_title.setText(f"Every version of {place.label}")

        def work(db: sqlite3.Connection, report_progress: ReportProgress, should_stop: StopCheck) -> list[FileVersion]:  # runs in the background
            return versions_of_file(db, require_root(db, place.root_name).id, place.path)

        self._version_search.start(
            work, self._show_versions, on_failure=lambda error: self.versions_title.setText(error_text(error))
        )

    def _show_versions(self, versions: list[FileVersion]) -> None:
        self.versions.set_rows(
            [
                {
                    "number": number,
                    "content": version.sha256.hex(),
                    "size": version.size,
                    "from": version.added_at,
                    "until": version.removed_at,
                }
                for number, version in enumerate(versions, start=1)
            ]
        )
