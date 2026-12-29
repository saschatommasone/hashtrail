"""The tab "By name, size, date or hash" of the page "Find a file": like `hashtrail find`."""

from datetime import datetime, time, timedelta

from PyQt6.QtCore import QDate, pyqtSignal
from PyQt6.QtGui import QKeySequence, QShortcut
from PyQt6.QtWidgets import QApplication, QCheckBox, QDateEdit, QLabel, QLineEdit, QMenu, QVBoxLayout

from hashtrail.analysis.file_search import FileQuery, FoundFile, SearchResult, find_files
from hashtrail.gui.dialogs import add_place_actions, show_place
from hashtrail.gui.jobs import Work
from hashtrail.gui.pages.search_page import SearchPage
from hashtrail.gui.session import Session
from hashtrail.gui.tables import DataTable
from hashtrail.gui.widgets import Choice, hint_label, row_of
from hashtrail.output import Column
from hashtrail.paths import location, split
from hashtrail.timestamps import format_local
from hashtrail.units import format_size, with_note

MAX_ROWS = 1000  # more files than this are counted, but not listed
MB = 1_000_000
SIZE_CHOICES = [  # (smallest, biggest)
    ("of any size", (None, None)),
    ("under 1 MB", (None, MB)),
    ("over 1 MB", (MB, None)),
    ("over 10 MB", (10 * MB, None)),
    ("over 100 MB", (100 * MB, None)),
    ("over 1 GB", (1000 * MB, None)),
]
BETWEEN = "between"
TIME_CHOICES = [  # how many days ago
    ("at any time", None),
    ("in the last 7 days", 7),
    ("in the last 30 days", 30),
    ("in the last year", 365),
    ("between…", BETWEEN),
]
NOTHING_WANTED = "Type a part of the name, e.g. “invoice 2024” or “*.jpg”, or the hash of a file (SHA-256), or choose a size or a date."


class FileSearchTab(SearchPage):
    """Searches while the user is typing. The files can be on any disk, connected or not."""

    details_wanted = pyqtSignal(str)  # the user wants to know every place and version of this file (ROOT:PATH)

    def __init__(self, session: Session):
        super().__init__(session)
        self.words = QLineEdit()
        self.words.setPlaceholderText("Parts of the name, or of the folders above it, or a SHA-256")
        self.words.setClearButtonEnabled(True)
        self.size = Choice(SIZE_CHOICES)
        self.changed = Choice(TIME_CHOICES)
        today = QDate.currentDate()
        self.first_day, self.last_day = _day_field(today.addYears(-1)), _day_field(today)
        self._between_fields = (self.first_day, QLabel("and"), self.last_day)
        self.also_gone = QCheckBox("also files that are gone")
        self.count_label = hint_label()
        self.table = DataTable(
            [
                Column("name", "Name"),
                Column("folder", "Folder"),
                Column("size", "Size", format_size, align_right=True),
                Column("changed_at", "Changed", format_local),
                Column("state", "State"),
            ],
            stretch=["name", "folder"],
            places=["folder"],
        )
        self.table.set_row_menu(self._add_file_actions)
        self.table.doubleClicked.connect(lambda: show_place(self, session, self.table.selected_key().location))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 14, 0, 0)
        layout.setSpacing(12)
        first_row = row_of(self.words, QLabel("in"), self.root_choice)
        first_row.setStretchFactor(self.words, 1)
        layout.addLayout(first_row)
        layout.addLayout(
            row_of(QLabel("Files"), self.size, QLabel("changed"), self.changed, *self._between_fields, None, self.also_gone)
        )
        layout.addWidget(self.count_label)
        layout.addWidget(self.doubts_label)
        layout.addWidget(self.table, stretch=1)

        self.watch_filters(self.size, self.changed, self.also_gone)
        self.words.textChanged.connect(self.filter_changed)
        self.words.returnPressed.connect(self.find)
        self.changed.currentIndexChanged.connect(self._show_fields)
        for field in (self.first_day, self.last_day):
            field.dateChanged.connect(self.filter_changed)
        QShortcut(QKeySequence(QKeySequence.StandardKey.Find), self, self.words.setFocus)
        self._show_fields()

    def _show_fields(self) -> None:
        for field in self._between_fields:
            field.setVisible(self.changed.value() == BETWEEN)

    # --- searching (see SearchPage) ----------------------------------------------------------

    def query(self) -> FileQuery:
        """What is typed and chosen now."""
        changed_from = changed_until = None
        if self.changed.value() == BETWEEN:
            days = sorted((self.first_day.date().toPyDate(), self.last_day.date().toPyDate()))  # in any order
            changed_from, changed_until = datetime.combine(days[0], time.min), datetime.combine(days[1], time.max)
        elif self.changed.value() is not None:
            changed_from = datetime.now() - timedelta(days=self.changed.value())
        min_size, max_size = self.size.value()
        root_name = self.root_choice.value()
        return FileQuery(
            self.words.text(),
            (root_name,) if root_name else (),
            min_size,
            max_size,
            changed_from,
            changed_until,
            self.also_gone.isChecked(),
        )

    def find(self) -> None:
        if self.query().is_empty:
            self._filter_timer.stop()
            self._search.drop()
            self._show_doubts([])
            self.show_message(self.nothing_found_text(NOTHING_WANTED))
        else:
            super().find()

    def make_search(self) -> Work:
        query = self.query()
        return lambda db, report_progress, should_stop: find_files(db, query, MAX_ROWS, should_stop)

    def show_results(self, result: SearchResult) -> None:
        self.count_label.setText(result.describe() if result.count else "")
        self.table.set_empty_text(self.nothing_found_text(result.describe()))
        rows = []
        for file in result.files:
            folder, name = split(file.location.path)
            state = f"gone since {format_local(file.gone_since)}" if file.gone_since else with_note(file.state, file.note)
            rows.append(
                {
                    "name": name,
                    "folder": location(file.location.root_name, folder),
                    "size": file.size,
                    "changed_at": file.changed_at,
                    "state": state,
                }
            )
        self.table.set_rows(rows, keys=result.files, keep_widths=True)  # they shouldn't jump while typing

    def show_message(self, text: str) -> None:
        self.count_label.clear()
        self.table.set_rows([], keep_widths=True)
        self.table.set_empty_text(text)

    # --- single files ------------------------------------------------------------------------

    def _add_file_actions(self, menu: QMenu, file: FoundFile) -> None:
        menu.addAction("Every place and version of this file", lambda: self.details_wanted.emit(file.location.label))
        add_place_actions(menu, self, self.session, file.location)
        menu.addAction("Copy its hash (SHA-256)", lambda: QApplication.clipboard().setText(file.sha256.hex()))


def _day_field(day: QDate) -> QDateEdit:
    field = QDateEdit(day)
    field.setDisplayFormat("yyyy-MM-dd")
    field.setCalendarPopup(True)
    return field
