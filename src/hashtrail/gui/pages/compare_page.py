"""Page "Compare folders": what is different in two folders, file by file. The same as `hashtrail compare`."""

from dataclasses import dataclass

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import QFileDialog, QLabel, QLineEdit, QMenu, QPushButton, QWidget

from hashtrail.analysis.comparing import KINDS, Comparison, Difference, compare_folders, some_of_each_kind
from hashtrail.analysis.locations import Location
from hashtrail.gui.dialogs import add_place_actions, error_text
from hashtrail.gui.session import LatestSearch, Session
from hashtrail.gui.tables import DataTable
from hashtrail.gui.widgets import STOPPED, BusyLine, TabChoice, VerdictLabel, dropped_paths, hint_label, page_layout, primary_button, row_of
from hashtrail.output import Column
from hashtrail.paths import put_into
from hashtrail.scan.targets import resolve_location
from hashtrail.units import format_size

MAX_ROWS = 5000  # more differences than this are counted, but not listed
OUTDATED = "The catalog has changed since. Please compare again."


@dataclass(frozen=True)
class _Shown:
    """What the list of one kind shows."""

    count: int  # of all differences of this kind
    rows: list[Difference]  # at most MAX_ROWS of them

    @property
    def remark(self) -> str:
        if self.count <= len(self.rows):
            return ""
        of_each = ", some of each kind" if len({it.kind for it in self.rows}) > 1 else ""
        return f"{len(self.rows):,} of {self.count:,} differences are listed{of_each}."


@dataclass(frozen=True)
class _Answer:
    """What the page shows of a comparison. Two big folders can have a million differences: to count them all takes a while, so that is done in the background."""

    folder_a: Location
    folder_b: Location
    verdict: str
    tone: str
    remarks: list[str]
    lists: dict[str, _Shown]  # for each kind, and "" for all


def _answer_from(comparison: Comparison) -> _Answer:
    lists = {}
    for kind in ("", *KINDS):
        wanted = [it for it in comparison.differences if not kind or it.belongs_to(kind)]
        lists[kind] = _Shown(len(wanted), some_of_each_kind(wanted, MAX_ROWS))
    return _Answer(
        comparison.folder_a,
        comparison.folder_b,
        comparison.verdict,
        "good" if comparison.are_same and not comparison.doubts else "neutral",
        [comparison.describe(), *(f"But: {doubt}" for doubt in comparison.doubts)],
        lists,
    )


class ComparePage(QWidget):
    """The page with two folders next to each other, and a list of the differences."""

    check_wanted = pyqtSignal(str)  # the user wants to know whether this folder (ROOT:PATH) can be deleted

    def __init__(self, session: Session):
        super().__init__()
        self.session = session
        self._search = LatestSearch(session)
        self.busy_line = BusyLine(self._search)
        self.busy_line.stopped.connect(lambda: self._show_message(STOPPED))
        self._answer: _Answer | None = None  # what the page shows
        self.setAcceptDrops(True)

        layout = page_layout(
            self,
            "Compare folders",
            "What is only in one of two folders, what is different, and what is in another place? This is what the last scans "
            "have found, so the folders can also be on disks that aren't connected.",
        )
        self.folder_a, self.folder_b = QLineEdit(), QLineEdit()
        for name, field in (("A", self.folder_a), ("B", self.folder_b)):
            field.setPlaceholderText("A scanned folder: choose it, drag it here, or type e.g. nas:Photos")
            field.setClearButtonEnabled(True)
            field.returnPressed.connect(self.compare)
            choose_button = QPushButton("Choose folder…")
            choose_button.clicked.connect(lambda checked, field=field: self._choose_folder(field))
            label = QLabel(name)
            label.setObjectName("SectionTitle")
            label.setMinimumWidth(16)
            row = row_of(label, field, choose_button)
            row.setStretchFactor(field, 1)
            layout.addLayout(row)
        self.compare_button = primary_button("Compare")
        self.compare_button.clicked.connect(self.compare)
        self.verdict = VerdictLabel()
        answer_row = row_of(self.verdict, self.compare_button)
        answer_row.setStretchFactor(self.verdict, 1)
        layout.addLayout(answer_row)
        layout.addWidget(self.busy_line)
        self.remarks = hint_label()
        self.kind = TabChoice([("All differences", ""), *((kind[0].upper() + kind[1:], kind) for kind in KINDS)])
        self.kind.currentChanged.connect(self._list_differences)
        self.table = DataTable(
            [
                Column("kind", "What"),
                Column("path_a", "In A"),
                Column("path_b", "In B"),
                Column("size_a", "Size in A", format_size, align_right=True),
                Column("size_b", "Size in B", format_size, align_right=True),
            ],
            stretch=["path_a", "path_b"],
        )
        self.table.set_row_menu(self._add_file_actions)
        self.check_a_button = QPushButton("Can A be deleted?")
        self.check_b_button = QPushButton("Can B be deleted?")
        self.check_a_button.clicked.connect(lambda: self.check_wanted.emit(self._answer.folder_a.label))
        self.check_b_button.clicked.connect(lambda: self.check_wanted.emit(self._answer.folder_b.label))
        layout.addWidget(self.remarks)
        layout.addWidget(self.kind)
        layout.addWidget(self.table, stretch=1)
        layout.addLayout(row_of(None, self.check_a_button, self.check_b_button))
        self._show_message("")
        session.catalog_changed.connect(self._drop_old_answer)

    # --- comparing ---------------------------------------------------------------------------

    def look_up(self, folder_a: str, folder_b: str) -> None:
        """Compare these two folders (paths, or ROOT:PATH)."""
        self.folder_a.setText(folder_a)
        self.folder_b.setText(folder_b)
        self.kind.choose("")
        self.compare()

    def wait_for_second_folder(self, folder_a: str) -> None:
        """Only the first one is known. The user chooses the other one."""
        self.folder_a.setText(folder_a)
        self.folder_b.clear()
        self.folder_b.setFocus()
        self._search.drop()
        self._show_message("Which folder should it be compared with?")

    def compare(self) -> None:
        # As they are, with spaces at the end: "Old " and "Old" can be two folders.
        text_a, text_b = self.folder_a.text(), self.folder_b.text()
        if not text_a.strip() or not text_b.strip():
            return

        def work(db, report_progress, should_stop) -> _Answer:  # runs in the background
            return _answer_from(compare_folders(db, *resolve_location(db, text_a), *resolve_location(db, text_b), should_stop))

        self._show_message("Comparing…")
        self._search.start(work, self._show_answer, on_failure=lambda error: self._show_message(error_text(error), "bad"))

    def _drop_old_answer(self) -> None:
        self._search.drop()
        if self.verdict.text():
            self._show_message(OUTDATED)

    def _show_message(self, text: str, tone: str = "neutral") -> None:
        self._answer = None
        self.kind.show_numbers({})
        self.verdict.show_verdict(text, tone)
        self._list_differences()

    def _show_answer(self, answer: "_Answer") -> None:
        self._answer = answer
        self.kind.show_numbers({kind: shown.count for kind, shown in answer.lists.items()})
        self.verdict.show_verdict(answer.verdict, answer.tone)
        self._list_differences()

    def _list_differences(self) -> None:
        """Show those of the chosen kind."""
        answer = self._answer
        shown = answer.lists[self.kind.value()] if answer else _Shown(0, [])
        remarks = [*answer.remarks, *filter(None, [shown.remark])] if answer else []
        self.remarks.setText("\n".join(remarks))
        self.remarks.setVisible(bool(remarks))
        self.table.set_empty_text("There are no such differences." if answer else "")
        self.table.set_rows([vars(difference) for difference in shown.rows], keys=shown.rows)
        for button in (self.check_a_button, self.check_b_button):
            button.setEnabled(answer is not None)

    def _choose_folder(self, field: QLineEdit) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Choose a folder")
        if chosen:
            field.setText(chosen)
            self.compare()

    # --- single files ------------------------------------------------------------------------

    def _add_file_actions(self, menu: QMenu, difference: Difference) -> None:
        for name, folder, path in (
            ("A", self._answer.folder_a, difference.path_a),
            ("B", self._answer.folder_b, difference.path_b),
        ):
            if path is not None:
                menu.addSection(f"File in {name}")
                place = Location(folder.root_name, folder.root_folder, put_into(folder.path, path))
                add_place_actions(menu, self, self.session, place)

    # Folders dropped here are compared: two at once, or one after the other. Anything else is left to the window.

    def dragEnterEvent(self, event) -> None:
        if any(path.is_dir() for path in dropped_paths(event)):
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        folders = [str(path) for path in dropped_paths(event) if path.is_dir()]
        if len(folders) > 1:
            self.look_up(folders[0], folders[1])
            return
        if not self.folder_a.text().strip() or self.folder_b.text().strip():
            self.wait_for_second_folder(folders[0])
        else:
            self.folder_b.setText(folders[0])
            self.compare()
