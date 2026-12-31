"""The dialog about what scans of a root skip, and how much that is (see analysis/skipped.py)."""

from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import QDialog, QLabel, QMenu, QPushButton, QVBoxLayout, QWidget

from hashtrail.analysis.locations import Location
from hashtrail.analysis.skipped import SkippedName, SkippedReport, look_at_skipped, skipped_by_last_scan
from hashtrail.catalog.roots import require_root
from hashtrail.gui.desktop import file_manager_name
from hashtrail.gui.dialogs import error_text, show_place
from hashtrail.gui.jobs import Work
from hashtrail.gui.session import LatestSearch, Session
from hashtrail.gui.tables import DataTable
from hashtrail.gui.widgets import STOPPED, BusyLine, VerdictLabel, hint_label, primary_button, row_of
from hashtrail.output import Column
from hashtrail.units import format_count, format_size

MAX_ROWS = 2000  # more places than this are counted, but not listed
NOBODY_HAS_LOOKED = "Where they are: click “Look at the disk”, and select a name."


class SkippedDialog(QDialog):
    """Belongs to the page, and is only hidden when it is closed: an answer can still be on its way."""

    def __init__(self, parent: QWidget, session: Session):
        super().__init__(parent)
        self.session = session
        self._root_name = ""
        self._report: SkippedReport | None = None
        self._search = LatestSearch(session)
        self.busy_line = BusyLine(self._search)
        self.busy_line.stopped.connect(lambda: self._show_message(STOPPED))
        self.setWindowTitle("What scans skip")
        self.resize(860, 600)
        self.verdict = VerdictLabel()
        self.remarks = hint_label()
        self.names = DataTable(
            [
                Column("name", "Skipped"),
                Column("folders", "Folders", format_count, align_right=True),
                Column("files", "Files", format_count, align_right=True),
                Column("files_inside", "Files in these folders", format_count, align_right=True),
                Column("bytes", "Size", format_size, align_right=True),
            ],
            stretch=["name"],
        )
        self.names.itemSelectionChanged.connect(self._list_places)
        self.title = QLabel()
        self.title.setObjectName("SectionTitle")
        self.places = DataTable([Column("place", "Place")], stretch=["place"], places=["place"])
        self.places.set_row_menu(self._add_place_actions)
        self.look_button = primary_button("Look at the disk")
        self.look_button.setToolTip("Count the files in the skipped folders right now. On a network disk, that can take some minutes.")
        self.look_button.clicked.connect(self.look)
        close_button = QPushButton("Close")
        close_button.clicked.connect(self.close)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 18)
        layout.setSpacing(12)
        layout.addWidget(self.verdict)
        layout.addWidget(self.busy_line)
        layout.addWidget(self.remarks)
        layout.addWidget(self.names, stretch=1)
        layout.addWidget(self.title)
        layout.addWidget(self.places, stretch=1)
        layout.addWidget(hint_label("To change what is skipped: right-click the root, “Skipped names…”."))
        layout.addLayout(row_of(None, close_button, self.look_button))

    def ask(self, root_name: str, can_look: bool) -> None:
        """Show what the last scan has skipped. `can_look`: the disk is on this computer."""
        self._root_name = root_name
        self.look_button.setVisible(can_look)
        self._show_message("Loading…")
        self.open()
        self._start(lambda db, report_progress, should_stop: skipped_by_last_scan(db, require_root(db, root_name)))

    def look(self) -> None:
        name = self._root_name
        self._show_message("Looking at the disk…")
        self._start(lambda db, report_progress, should_stop: look_at_skipped(db, require_root(db, name), should_stop))

    def closeEvent(self, event: QCloseEvent) -> None:
        self._search.drop()  # nobody wants to know it anymore, and the disk has better things to do
        super().closeEvent(event)

    def _start(self, work: Work) -> None:
        self._search.start(work, self._show_report, on_failure=lambda error: self._show_message(error_text(error), "bad"))

    def _show_message(self, text: str, tone: str = "neutral") -> None:
        self._report = None
        self._show(text, tone, [], ())

    def _show_report(self, report: SkippedReport) -> None:
        self._report = report
        self._show(report.verdict, "neutral", report.remarks, report.names)

    def _show(self, verdict: str, tone: str, remarks: list[str], names: tuple[SkippedName, ...]) -> None:
        self.verdict.show_verdict(verdict, tone)
        self.remarks.setText("\n".join(f"•  {remark}" for remark in remarks))
        self.remarks.setVisible(bool(remarks))
        self.names.set_rows([vars(name) for name in names], keys=[name.name for name in names])
        if names:
            self.names.selectRow(0)
        self._list_places()

    def _list_places(self) -> None:
        selected = self.names.selected_key()
        name = next((name for name in self._report.names if name.name == selected), None) if self._report else None
        places = name.places if name else []
        more = f" (the first {MAX_ROWS:,} of {len(places):,})" if len(places) > MAX_ROWS else ""
        self.title.setText(f"Where: {selected}{more}" if places else NOBODY_HAS_LOOKED if name else "")
        self.places.set_rows([{"place": place} for place in places[:MAX_ROWS]], keys=places[:MAX_ROWS])

    def _add_place_actions(self, menu: QMenu, place: str) -> None:
        menu.addAction(f"Show in {file_manager_name()}", lambda: self._show_in_file_manager(place))

    def _show_in_file_manager(self, place: str) -> None:
        with self.session.catalog() as db:
            root = require_root(db, self._root_name)
        show_place(self, self.session, Location(root.name, root.path, place.partition(":")[2].rstrip("/")))
