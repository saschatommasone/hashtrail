"""Page "Compare folders": what is different in two folders, as a picture of their folders, and file by file.

The lists are the same as those of `hashtrail compare`. The picture is in gui/structure_view.py.
"""

import sqlite3
from dataclasses import dataclass

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtGui import QDragEnterEvent, QDropEvent
from PyQt6.QtWidgets import QFileDialog, QLabel, QLineEdit, QMenu, QPushButton, QWidget

from hashtrail.analysis.comparing import KINDS, Comparison, Difference, compare_folders, some_of_each_kind
from hashtrail.analysis.locations import Location
from hashtrail.analysis.structure import structure_of
from hashtrail.gui.dialogs import add_place_actions, error_text
from hashtrail.gui.jobs import ReportProgress
from hashtrail.gui.session import LatestSearch, Session
from hashtrail.gui.structure_view import Shown, StructureView, prepare
from hashtrail.gui.tables import DataTable
from hashtrail.gui.widgets import STOPPED, BusyLine, TabChoice, VerdictLabel, dropped_paths, hint_label, page_layout, primary_button, row_of
from hashtrail.output import Column
from hashtrail.paths import put_into
from hashtrail.scan.targets import resolve_location
from hashtrail.steps import StopCheck
from hashtrail.units import format_size

STRUCTURE = "structure"  # the tab with the picture
MAX_ROWS = 5000  # more differences than this are counted, but not listed
OUTDATED = "The catalog has changed since. Please compare again."


@dataclass(frozen=True)
class _List:
    """What the list of one kind shows."""

    count: int  # of all differences of this kind
    rows: list[Difference]  # at most MAX_ROWS of them

    @property
    def remark(self) -> str:
        if self.count <= len(self.rows):
            return ""
        of_each = ", some of each kind" if len({row.kind for row in self.rows}) > 1 else ""
        return f"{len(self.rows):,} of {self.count:,} differences are listed{of_each}."


@dataclass(frozen=True)
class _Answer:
    """What the page shows of a comparison.

    Two big folders can have a million differences: to count them all takes a while, so that is done in the background.
    """

    folder_a: Location
    folder_b: Location
    verdict: str
    tone: str
    numbers: str
    doubts: list[str]
    lists: dict[str, _List]  # for each kind, and "" for all
    structure: Shown


def _answer_from(comparison: Comparison) -> _Answer:
    lists = {}
    for kind in ("", *KINDS):
        wanted = [difference for difference in comparison.differences if not kind or difference.belongs_to(kind)]
        lists[kind] = _List(len(wanted), some_of_each_kind(wanted, MAX_ROWS))
    return _Answer(
        comparison.folder_a,
        comparison.folder_b,
        comparison.verdict,
        "good" if comparison.are_same and not comparison.doubts else "neutral",
        comparison.describe(),
        [f"But: {doubt}" for doubt in comparison.doubts],
        lists,
        prepare(structure_of(comparison)),
    )


class ComparePage(QWidget):
    """The page with two folders next to each other, a picture of them, and a list of the differences."""

    check_wanted = pyqtSignal(str)  # the user wants to know whether this folder (ROOT:PATH) can be deleted

    def __init__(self, session: Session):
        super().__init__()
        self.session = session
        self._search = LatestSearch(session)
        self.busy_line = BusyLine(self._search)
        self.busy_line.stopped.connect(lambda: self._show_message(STOPPED))
        self._answer: _Answer | None = None  # what the page shows
        self._may_choose_tab = False  # after an answer. Not if the user has chosen one
        self.setAcceptDrops(True)

        layout = page_layout(
            self,
            "Compare folders",
            "What do two folders have in common? This is what the last scans have found, so their disks needn't be connected.",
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
        self.kind = TabChoice([("Structure", STRUCTURE), ("All differences", ""), *((kind[0].upper() + kind[1:], kind) for kind in KINDS)])
        self.kind.currentChanged.connect(self._show_tab)
        self.structure = StructureView(session, self._add_folder_actions)
        self.structure.pair_wanted.connect(self.look_up)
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
        layout.addWidget(self.structure, stretch=1)
        layout.addWidget(self.table, stretch=1)
        below = row_of(self.structure.words, None, self.structure.pair_button, self.check_a_button, self.check_b_button)
        below.setStretchFactor(self.structure.words, 1)
        layout.addLayout(below)
        self._show_message("")
        session.catalog_changed.connect(self._drop_old_answer)

    # --- comparing ---------------------------------------------------------------------------

    def look_up(self, folder_a: str, folder_b: str) -> None:
        """Compare these two folders (paths, or ROOT:PATH)."""
        self.folder_a.setText(folder_a)
        self.folder_b.setText(folder_b)
        self.kind.choose(STRUCTURE)
        self._may_choose_tab = True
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

        def work(db: sqlite3.Connection, report_progress: ReportProgress, should_stop: StopCheck) -> _Answer:  # runs in the background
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
        self.structure.clear()
        self._show_tab()

    def _show_answer(self, answer: "_Answer") -> None:
        self._answer = answer
        self.kind.show_numbers({kind: shown.count for kind, shown in answer.lists.items()})
        self.verdict.show_verdict(answer.verdict, answer.tone)
        self.structure.show_folders(answer.folder_a, answer.folder_b, answer.structure)
        if self._may_choose_tab and self.kind.value() == STRUCTURE and not answer.structure.structure.has_folders:
            self.kind.choose("")  # there is only one folder on each side, so the list says more than a picture
        self._may_choose_tab = False
        self._show_tab()

    def _show_tab(self) -> None:
        """The picture, or the differences of the chosen kind."""
        answer = self._answer
        is_structure = self.kind.value() == STRUCTURE
        for widget in (self.structure, self.structure.words, self.structure.pair_button):
            widget.setVisible(is_structure)
        self.table.setVisible(not is_structure)
        shown = answer.lists[self.kind.value()] if answer and not is_structure else _List(0, [])
        # The picture has the numbers itself, and needs the room.
        remarks = [*([] if is_structure else [answer.numbers]), *answer.doubts, *filter(None, [shown.remark])] if answer else []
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

    # --- single files and folders ------------------------------------------------------------

    def _add_folder_actions(self, menu: QMenu, place: Location) -> None:
        menu.addAction("Can this folder be deleted?", lambda: self.check_wanted.emit(place.label))
        add_place_actions(menu, self, self.session, place)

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

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if any(path.is_dir() for path in dropped_paths(event)):
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        folders = [str(path) for path in dropped_paths(event) if path.is_dir()]
        if len(folders) > 1:
            self.look_up(folders[0], folders[1])
            return
        if not self.folder_a.text().strip() or self.folder_b.text().strip():
            self.wait_for_second_folder(folders[0])
        else:
            self.folder_b.setText(folders[0])
            self.compare()
