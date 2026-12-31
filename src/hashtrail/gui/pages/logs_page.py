"""Page "Logs": what hashtrail has done, as it is in the log file. It can be searched."""

import sqlite3
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QHideEvent, QKeySequence, QShortcut, QShowEvent
from PyQt6.QtWidgets import (
    QApplication,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from hashtrail.errors import HashtrailError
from hashtrail.gui.desktop import file_manager_name, show_in_file_manager
from hashtrail.gui.dialogs import error_text
from hashtrail.gui.jobs import ReportProgress
from hashtrail.gui.session import LatestSearch, Session
from hashtrail.gui.tables import DataTable
from hashtrail.gui.widgets import Choice, PathLabel, RootChoice, hint_label, page_layout, row_of
from hashtrail.log_search import KINDS, LogEntry, LogQuery, local_time, query_for_unreadable, search_log
from hashtrail.output import Column
from hashtrail.settings import log_file_for
from hashtrail.steps import StopCheck
from hashtrail.units import plural

MAX_ENTRIES_SHOWN = 2000
TYPING_PAUSE_MS = 300  # search when nothing was typed for so long
LOOK_AGAIN_EVERY_MS = 1000  # for new entries, as long as the page is visible
NO_ENTRY_SELECTED = "Select an entry to see all of it."

# What the entries on the page belong to: the query, the log file, and the state in which it was.
_Wanted = tuple[LogQuery, Path, tuple[int, int] | None]


def show_unreadable_text(count: int) -> str:
    """The entry of a menu that leads from this number to the files and folders themselves."""
    return f"Show what could not be read ({count:,})"


class LogsPage(QWidget):
    """Shows the newest entries that match the search field and the two lists next to it.

    While the page is visible, it looks for new entries again and again, so a scan can be followed.
    """

    def __init__(self, session: Session):
        super().__init__()
        self.session = session
        self._search = LatestSearch(session)
        self._searched: _Wanted | None = None  # what was searched for the last time
        self._entries: dict[int, LogEntry] = {}  # those in the table, by their position in the file
        self._entry_in_detail: LogEntry | None = None

        layout = page_layout(
            self,
            "Logs",
            "What hashtrail has done, the newest first. Search for words that occur in an entry, e.g. a part of a "
            "file name, a date, scan_id=12, or “error” for all that went wrong. With a right-click, you can narrow the "
            "list to similar entries.",
        )
        self.search_field = QLineEdit()
        self.search_field.setPlaceholderText("Search")
        self.search_field.setClearButtonEnabled(True)
        self.kind_choice = Choice([("All events", ""), *((kind, kind) for kind in KINDS)])
        self.root_choice = RootChoice(session, first_choice="All roots")
        layout.addLayout(row_of(self.search_field, self.kind_choice, self.root_choice))

        self.table = DataTable(
            [
                Column("timestamp", "Time", local_time),
                Column("event", "Event"),
                Column("root", "Root"),
                Column("scan_id", "Scan", align_right=True),
                Column("details", "Details"),
            ],
            stretch=["details"],
            empty_text="Loading…",
        )
        self.table.set_row_menu(self._add_entry_actions)

        self.entry_title = QLabel(NO_ENTRY_SELECTED)
        self.entry_title.setObjectName("SectionTitle")
        self.entry_text = QPlainTextEdit()
        self.entry_text.setObjectName("LogEntry")
        self.entry_text.setReadOnly(True)
        entry_panel = QWidget()
        entry_layout = QVBoxLayout(entry_panel)
        entry_layout.setContentsMargins(0, 8, 0, 0)
        entry_layout.addWidget(self.entry_title)
        entry_layout.addWidget(self.entry_text)

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(self.table)
        splitter.addWidget(entry_panel)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 1)
        layout.addWidget(splitter, stretch=1)

        self.count_label = hint_label()
        self.count_label.setWordWrap(False)
        self.file_label = PathLabel()
        show_file_button = QPushButton(f"Show log file in {file_manager_name()}")
        show_file_button.clicked.connect(self.show_log_file)
        footer = row_of(self.count_label, self.file_label, show_file_button, spacing=16)
        footer.setStretchFactor(self.file_label, 1)
        layout.addLayout(footer)

        self._typing_timer = QTimer(self)
        self._typing_timer.setSingleShot(True)
        self._typing_timer.setInterval(TYPING_PAUSE_MS)
        self._typing_timer.timeout.connect(self.find)
        self._look_again_timer = QTimer(self)
        self._look_again_timer.setInterval(LOOK_AGAIN_EVERY_MS)
        self._look_again_timer.timeout.connect(self._look_again)

        self.search_field.textChanged.connect(lambda: self._typing_timer.start())
        self.search_field.returnPressed.connect(self.find)
        self.kind_choice.currentIndexChanged.connect(lambda: self._typing_timer.start())
        self.root_choice.currentIndexChanged.connect(lambda: self._typing_timer.start())
        self.table.itemSelectionChanged.connect(self._show_selected_entry)
        QShortcut(QKeySequence(QKeySequence.StandardKey.Find), self, self.search_field.setFocus)

    # --- searching ---------------------------------------------------------------------------

    def look_up(self, text: str, kind: str = "") -> None:
        """Show all entries with these words, and of this kind, whatever was chosen before."""
        self.kind_choice.choose(kind)
        self.root_choice.choose("")
        self.search_field.setText(text)
        self.find()

    def look_up_unreadable(self, scan_id: int, counts_cloud_files: bool) -> None:
        """Show which files a scan could not read, and why (see `query_for_unreadable`)."""
        query = query_for_unreadable(scan_id, counts_cloud_files)
        self.look_up(query.text, query.kind)

    def find(self) -> None:
        """Search for what is typed and chosen now, in the background."""
        self._typing_timer.stop()
        wanted = self._wanted()
        query, log_file, _ = wanted
        is_refresh = self._searched is not None and self._searched[:2] == (query, log_file)
        self._searched = wanted
        if not is_refresh:
            self.count_label.setText("Searching…")
            self.file_label.setText(str(log_file))

        def work(db: sqlite3.Connection, report_progress: ReportProgress, should_stop: StopCheck) -> list[LogEntry]:  # runs in the background
            try:
                return search_log(log_file, query, MAX_ENTRIES_SHOWN + 1, should_stop)
            except OSError as error:
                raise HashtrailError(f"The log file can't be read: {error.strerror}.") from error

        self._search.start(work, lambda entries: self._show_entries(entries, is_refresh), self._search_failed)

    def _wanted(self) -> _Wanted:
        """What the page should show right now."""
        log_file = log_file_for(self.session.catalog_path)
        try:
            details = log_file.stat()
            state = (details.st_ino, details.st_size)  # another one as soon as something was added
        except OSError:
            state = None  # there is no log file
        return LogQuery(self.search_field.text(), self.kind_choice.value(), self.root_choice.value()), log_file, state

    def _look_again(self) -> None:
        """Search again if there are new entries.

        But not while the user has scrolled down to read older ones: the new ones would push them away.
        """
        is_reading = self.table.verticalScrollBar().value() > 0
        if not is_reading and not self._search.is_running() and self._wanted() != self._searched:
            self.find()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if self._wanted() != self._searched:
            self.find()
        self._look_again_timer.start()

    def hideEvent(self, event: QHideEvent) -> None:
        super().hideEvent(event)
        self._look_again_timer.stop()

    # --- the results -------------------------------------------------------------------------

    def _show_entries(self, entries: list[LogEntry], is_refresh: bool) -> None:
        """`is_refresh`: the same search as before. Then the list stays where the user has scrolled to."""
        shown = entries[:MAX_ENTRIES_SHOWN]
        self._entries = {entry.position: entry for entry in shown}
        rows = [
            {
                "timestamp": entry.timestamp,
                "event": entry.event,
                "root": entry.root,
                "scan_id": entry.scan_id,
                "details": entry.details,
            }
            for entry in shown
        ]
        self.table.set_empty_text("Nothing in the log matches your search." if self._is_narrowed() else "The log is empty.")
        self.table.set_rows(rows, keys=list(self._entries), keep_widths=True)  # they shouldn't jump while typing
        if not is_refresh:
            self.table.scrollToTop()
        if len(entries) > MAX_ENTRIES_SHOWN:
            self.count_label.setText(f"The newest {MAX_ENTRIES_SHOWN:,} entries. Search to see older ones.")
        else:
            self.count_label.setText(plural(len(entries), "entry", "entries"))

    def _is_narrowed(self) -> bool:
        return self._searched is not None and self._searched[0] != LogQuery()

    def _search_failed(self, error: Exception) -> None:
        self._entries = {}
        self.table.set_empty_text(error_text(error))
        self.table.set_rows([])
        self.count_label.clear()
        # The error may have been logged itself. That is no reason to try again at once, and to fail again.
        self._searched = self._wanted()

    def _show_selected_entry(self) -> None:
        entry = self._entries.get(self.table.selected_key())
        if entry == self._entry_in_detail:
            return  # the list was only refreshed: leave alone what the user may have marked in the text
        self._entry_in_detail = entry
        if entry is None:
            self.entry_title.setText(NO_ENTRY_SELECTED)
            self.entry_text.clear()
        else:
            self.entry_title.setText(f"{entry.event}, {local_time(entry.timestamp)}")
            self.entry_text.setPlainText(entry.all_fields)

    def _add_entry_actions(self, menu: QMenu, position: int) -> None:
        entry = self._entries[position]
        menu.addAction(f"Only show “{entry.event}”", lambda: self._narrow_down(f"event={entry.event}"))
        if entry.scan_id is not None:
            menu.addAction(f"Only show scan {entry.scan_id}", lambda: self._narrow_down(f"scan_id={entry.scan_id}"))
            if entry.unreadable_count:
                menu.addAction(
                    show_unreadable_text(entry.unreadable_count),
                    lambda: self.look_up_unreadable(entry.scan_id, entry.counts_cloud_files),
                )
        menu.addSeparator()
        menu.addAction("Copy as JSON", lambda: QApplication.clipboard().setText(entry.line))

    def _narrow_down(self, word: str) -> None:
        """Search for this in addition to what is typed already."""
        words = self.search_field.text().split()
        self.search_field.setText(" ".join([*(other for other in words if other != word), word]))
        self.find()

    # --- the file ----------------------------------------------------------------------------

    def show_log_file(self) -> None:
        log_file = log_file_for(self.session.catalog_path)
        if not show_in_file_manager(log_file):
            QMessageBox.information(self, "hashtrail", f"There is no log file yet.\n\nIt will be here: {log_file}")
