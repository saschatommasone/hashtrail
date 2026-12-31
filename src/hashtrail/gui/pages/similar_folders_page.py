"""Page "Similar folders": folders that are copies of each other, or lie inside another folder."""

import sqlite3

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import QCheckBox, QLabel, QMenu, QPushButton

from hashtrail.analysis.blind_spots import doubts_about_places, doubts_about_unknown_files, doubts_about_whole_folders
from hashtrail.analysis.locations import Location
from hashtrail.analysis.similar_folders import SimilarFolders, find_similar_folders
from hashtrail.gui.dialogs import add_place_actions
from hashtrail.gui.jobs import ReportProgress, Work
from hashtrail.gui.pages.search_page import FindDoubts, SearchPage
from hashtrail.gui.session import Session
from hashtrail.gui.tables import DataTable
from hashtrail.gui.widgets import Choice, exclude_each_other, hint_label, page_layout, primary_button, row_of
from hashtrail.output import Column
from hashtrail.steps import StopCheck
from hashtrail.units import format_count, format_share, format_size, plural

OVERLAP_CHOICES = [(f"{percent} %", percent / 100) for percent in (100, 95, 90, 80, 70, 50, 30)]
DEFAULT_OVERLAP = 0.8
MAX_ROWS = 1000  # more pairs than this are not shown; the filters narrow them down
NO_PAIR_SELECTED = "Select a pair to compare its folders A and B."


class SimilarFoldersPage(SearchPage):
    """The page that lists pairs of folders with the same files."""

    comparison_wanted = pyqtSignal(str, str)  # what is different in these two folders?
    check_wanted = pyqtSignal(str)  # the user wants to know whether this folder (ROOT:PATH) can be deleted
    cleanup_wanted = pyqtSignal(str, str)  # what could go from this folder, if there is a copy in the other one?
    copying_wanted = pyqtSignal(str, str)  # what has to be copied from this folder to the other one?

    leaves_out_backups = True

    def __init__(self, session: Session):
        super().__init__(session)
        layout = page_layout(
            self,
            "Similar folders",
            "Folders that are copies of each other, or lie mostly inside another folder. Subfolders count. Before you "
            "clean up, decide which of the two you want to keep. Then “Can A be deleted?” checks every single file.",
        )
        self.across_roots = QCheckBox("only in different roots")
        self.across_roots.setToolTip("Only pairs with one folder here and the other there, e.g. on two disks.")
        self.within_roots = QCheckBox("only in the same root")
        self.within_roots.setToolTip("Only pairs of folders that lie in one and the same root, e.g. to clean up one disk.")
        exclude_each_other(self.across_roots, self.within_roots)
        self.min_overlap = Choice(OVERLAP_CHOICES)
        self.min_overlap.choose(DEFAULT_OVERLAP)
        self.min_overlap.setToolTip("Show a pair if at least this share of one folder is also in the other.")
        self.by_size = Choice([("of the files", False), ("of the size", True)])
        self.include_nested = QCheckBox("subfolders of shown folders, too")
        self.include_nested.setToolTip("If two backups are copies of each other, their subfolders are, too.")
        layout.addLayout(
            row_of(
                QLabel("Folders in"), self.root_choice, QLabel("that share at least"), self.min_overlap, self.by_size, None
            )
        )  # fmt: skip
        layout.addLayout(row_of(self.across_roots, self.within_roots, self.include_nested, self.also_backups, None, spacing=20))
        self.count_label = QLabel()
        self.count_label.setObjectName("SectionTitle")
        layout.addWidget(self.count_label)
        layout.addWidget(self.busy_line)
        layout.addWidget(self.doubts_label)
        self.table = DataTable(
            [
                Column("relation", "Relation"),
                Column("folder_a", "Folder A"),
                Column("folder_b", "Folder B"),
                Column("common_files", "In common", format_count, align_right=True),
                Column("common_bytes", "Size", format_size, align_right=True),
            ],
            stretch=["folder_a", "folder_b"],
            places=["folder_a", "folder_b"],
        )
        self.table.set_row_menu(self._add_pair_actions)
        layout.addWidget(self.table, stretch=1)

        self.advice_label = QLabel()  # which of the two to clean up, if that is clear
        self.advice_label.setObjectName("Advice")
        self.advice_label.setWordWrap(True)
        self.clean_up_button = primary_button("")
        advice_row = row_of(self.advice_label, self.clean_up_button)
        advice_row.setStretch(0, 1)
        layout.addLayout(advice_row)
        self.pair_label = hint_label(NO_PAIR_SELECTED)
        self.compare_button = QPushButton("Compare…")
        self.check_a_button = QPushButton("Can A be deleted?")
        self.check_b_button = QPushButton("Can B be deleted?")
        pair_row = row_of(self.pair_label, self.compare_button, self.check_a_button, self.check_b_button)
        pair_row.setStretch(0, 1)
        layout.addLayout(pair_row)

        self.watch_filters(self.across_roots, self.within_roots, self.min_overlap, self.by_size, self.include_nested)
        self.table.itemSelectionChanged.connect(self._describe_selected_pair)
        self.clean_up_button.clicked.connect(self._clean_up_heap)
        self.compare_button.clicked.connect(lambda: self._compare(self.table.selected_key()))
        self.check_a_button.clicked.connect(lambda: self._check(self.table.selected_key().folder_a))
        self.check_b_button.clicked.connect(lambda: self._check(self.table.selected_key().folder_b))
        self._describe_selected_pair()

    # --- searching (see SearchPage) ----------------------------------------------------------

    def make_search(self) -> Work:
        roots_to_search = self.roots_to_search()
        options = {
            "across_roots": self.across_roots.isChecked(),
            "within_roots": self.within_roots.isChecked(),
            "min_overlap": self.min_overlap.value(),
            "by_bytes": self.by_size.value(),
            "include_nested": self.include_nested.isChecked(),
        }

        def work(db: sqlite3.Connection, report_progress: ReportProgress, should_stop: StopCheck) -> list[SimilarFolders]:  # runs in the background
            return find_similar_folders(db, root_names=roots_to_search(db), **options, should_stop=should_stop)

        return work

    def find_doubts(self) -> FindDoubts:
        if self.within_roots.isChecked():
            return lambda db, root_names: doubts_about_places(db, root_names) + doubts_about_unknown_files(db, root_names)
        return doubts_about_whole_folders

    def show_results(self, pairs: list[SimilarFolders]) -> None:
        shown = pairs[:MAX_ROWS]
        more = f", the first {MAX_ROWS:,} are shown" if len(pairs) > MAX_ROWS else ""
        self.count_label.setText(f"{plural(len(pairs), 'pair')} of similar folders{more}" if pairs else "")
        self.table.set_empty_text(self.nothing_found_text(self._why_nothing_was_found()))
        rows = [
            {
                "relation": pair.relation,
                "folder_a": pair.folder_a.label,
                "folder_b": pair.folder_b.label,
                "common_files": pair.common_files,
                "common_bytes": pair.common_bytes,
            }
            for pair in shown
        ]
        self.table.set_rows(rows, keys=shown)

    def _why_nothing_was_found(self) -> str:
        root_name = self.root_choice.value()
        if root_name and self.across_roots.isChecked():
            return f"You are only looking at {root_name}. To find pairs in different roots, choose “All roots”."
        return "No similar folders found."

    def show_message(self, text: str) -> None:
        self.count_label.clear()
        self.table.set_rows([])
        self.table.set_empty_text(text)

    # --- the selected pair -------------------------------------------------------------------

    def _describe_selected_pair(self) -> None:
        pair: SimilarFolders | None = self.table.selected_key()
        for button in (self.compare_button, self.check_a_button, self.check_b_button):
            button.setEnabled(pair is not None)
        heap = pair.heap if pair else None
        self.advice_label.setText(pair.advice if heap else "")
        self.clean_up_button.setText(f"Clean up {heap.name}…" if heap else "")
        self.advice_label.setVisible(heap is not None)
        self.clean_up_button.setVisible(heap is not None)
        if pair is None:
            self.pair_label.setText(NO_PAIR_SELECTED)
        else:
            self.pair_label.setText(
                f"{plural(pair.common_files, 'content')} in common ({format_size(pair.common_bytes)}): "
                f"{format_share(pair.a_in_b)} of A, and {format_share(pair.b_in_a)} of B."
            )

    def _add_pair_actions(self, menu: QMenu, pair: SimilarFolders) -> None:
        menu.addAction("Compare A and B…", lambda: self._compare(pair))
        for name, folder, other_name, other in (("A", pair.folder_a, "B", pair.folder_b), ("B", pair.folder_b, "A", pair.folder_a)):
            menu.addSection(f"Folder {name}")
            menu.addAction(f"Can {name} be deleted?", lambda folder=folder: self._check(folder))
            menu.addAction(
                f"Clean up {name}: only what is also in {other_name}…",
                lambda folder=folder, other=other: self.cleanup_wanted.emit(folder.label, other.label),
            )
            menu.addAction(
                f"Copy to {other_name} what is only in {name}…",
                lambda folder=folder, other=other: self.copying_wanted.emit(folder.label, other.label),
            )
            add_place_actions(menu, self, self.session, folder)

    def _compare(self, pair: SimilarFolders) -> None:
        self.comparison_wanted.emit(pair.folder_a.label, pair.folder_b.label)

    def _clean_up_heap(self) -> None:
        pair = self.table.selected_key()
        self.cleanup_wanted.emit(pair.heap_folder.label, pair.sorted_folder.label)

    def _check(self, folder: Location) -> None:
        self.check_wanted.emit(folder.label)
