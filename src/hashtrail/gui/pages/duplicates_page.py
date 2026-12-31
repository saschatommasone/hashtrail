"""Page "Duplicates": contents that exist more than once, or the folders with the most of them. The most wasteful come first."""

import sqlite3
from collections.abc import Sequence

from PyQt6.QtCore import QPoint, Qt, pyqtSignal
from PyQt6.QtWidgets import QApplication, QCheckBox, QHeaderView, QLabel, QMenu, QStackedWidget, QTreeWidget, QTreeWidgetItem

from hashtrail.analysis.blind_spots import doubts_about_copies, doubts_about_whole_folders
from hashtrail.analysis.duplicates import DuplicateGroup, DuplicateSummary, find_duplicates, summarize_duplicates
from hashtrail.analysis.locations import Location
from hashtrail.analysis.wasted_space import FolderWaste, find_wasteful_folders
from hashtrail.gui.dialogs import add_place_actions, show_place
from hashtrail.gui.jobs import ReportProgress, Work
from hashtrail.gui.pages.search_page import FindDoubts, SearchPage
from hashtrail.gui.session import Session
from hashtrail.gui.tables import RIGHT, DataTable, EmptyText, PlacePainter, SortableTreeItem
from hashtrail.gui.widgets import Choice, StatCard, hint_label, page_layout, row_of
from hashtrail.output import Column
from hashtrail.paths import location, split
from hashtrail.steps import StopCheck
from hashtrail.units import format_count, format_share, format_size

SIZE_CHOICES = [
    ("any size", 1),
    ("over 100 KB", 100_000),
    ("over 1 MB", 1_000_000),
    ("over 10 MB", 10_000_000),
    ("over 100 MB", 100_000_000),
    ("over 1 GB", 1_000_000_000),
]
FILES, FOLDERS = "files", "folders"
VIEW_CHOICES = [("file by file", FILES), ("by folder", FOLDERS)]
LIMIT_CHOICES = [(f"the {count:,} most wasteful", count) for count in (200, 1000, 5000)]
FILE_COLUMN = 0
DATA_ROLE = Qt.ItemDataRole.UserRole  # where a row keeps its Location, or its DuplicateGroup


class DuplicatesPage(SearchPage):
    """The page that lists files with the same content, below each other."""

    details_wanted = pyqtSignal(str)  # the user wants to know more about this file (ROOT:PATH)
    cleanup_wanted = pyqtSignal(str, str)  # what could go from this folder, if there is a copy in the other one?
    check_wanted = pyqtSignal(str)  # the user wants to know whether this folder (ROOT:PATH) can be deleted

    leaves_out_backups = True

    def __init__(self, session: Session):
        super().__init__(session)
        layout = page_layout(
            self,
            "Duplicates",
            "Files with the same content, those that waste the most space first. Double-click a file to see it on "
            "the disk. Before you delete one, right-click it and choose “Every place and version of this file”: that "
            "looks whether the others are still there. To see where cleaning up is worth the most, choose “by folder”.",
        )
        self.view = Choice(VIEW_CHOICES)
        self.across_roots = QCheckBox("only in more than one root")
        self.min_size = Choice(SIZE_CHOICES)
        self.limit = Choice(LIMIT_CHOICES)
        layout.addLayout(
            row_of(
                QLabel("Files in"), self.root_choice, QLabel("of"), self.min_size, self.across_roots, self.also_backups, None,
                QLabel("Show"), self.limit, self.view,
            )
        )  # fmt: skip
        self.groups_card = StatCard("contents exist more than once")
        self.wasted_card = StatCard("taken by the extra copies")
        layout.addLayout(row_of(self.groups_card, self.wasted_card, None))
        self.empty_files_label = hint_label()  # "any size" doesn't include them
        self.empty_files_label.hide()
        layout.addWidget(self.empty_files_label)
        layout.addWidget(self.busy_line)
        layout.addWidget(self.doubts_label)
        self.tree = _GroupTree()
        self.folders = DataTable(
            [
                Column("folder", "Folder"),
                Column("wasted", "Could go", format_size, align_right=True),
                Column("share", "of all in it", format_share, align_right=True),
                Column("files", "Files", format_count, align_right=True),
            ],
            stretch=["folder"],
            places=["folder"],
        )
        self.folders.set_row_menu(self._add_folder_actions)
        self.folders.doubleClicked.connect(lambda: self.cleanup_wanted.emit(self.folders.selected_key().label, ""))
        self.lists = QStackedWidget()
        self.lists.addWidget(self.tree)
        self.lists.addWidget(self.folders)
        layout.addWidget(self.lists, stretch=1)
        self.folders_hint = hint_label(
            "What could go from each folder, because a copy stays somewhere else. If two of them are copies of each other, only "
            "one can go. Double-click a folder to clean it up."
        )
        self.folders_hint.hide()
        layout.addWidget(self.folders_hint)

        self.watch_filters(self.across_roots, self.min_size, self.limit, self.view)
        self.tree.itemDoubleClicked.connect(self._show_file)
        self.tree.customContextMenuRequested.connect(self._open_menu)

    # --- searching (see SearchPage) ----------------------------------------------------------

    def make_search(self) -> Work:
        roots_to_search = self.roots_to_search()
        filters = {
            "min_size": self.min_size.value(),
            "across_roots": self.across_roots.isChecked(),
        }
        limit, by_folder = self.limit.value(), self.view.value() == FOLDERS

        def work(
            db: sqlite3.Connection, report_progress: ReportProgress, should_stop: StopCheck
        ) -> tuple[Sequence[DuplicateGroup | FolderWaste], DuplicateSummary]:
            # Runs in the background.
            filters["root_names"] = roots_to_search(db)
            if by_folder:
                found = find_wasteful_folders(db, **filters, limit=limit, should_stop=should_stop)
            else:
                found = find_duplicates(db, **filters, limit=limit)
            return found, summarize_duplicates(db, **filters)

        return work

    def find_doubts(self) -> FindDoubts:
        return doubts_about_whole_folders if self.view.value() == FOLDERS else doubts_about_copies

    def show_results(self, results: tuple[list[DuplicateGroup] | list[FolderWaste], DuplicateSummary]) -> None:
        found, summary = results
        self.groups_card.set_value(format_count(summary.groups))
        self.wasted_card.set_value(format_size(summary.wasted_bytes))
        self.empty_files_label.setText(
            f"{format_count(summary.empty_files)} empty files aren't counted: they all have the same content, and waste no space."
        )
        self.empty_files_label.setVisible(summary.empty_files > 0)
        self.show_message(self.nothing_found_text("No duplicates found."))
        if self.view.value() == FOLDERS:
            rows = [
                {
                    "folder": folder.location.label,
                    "wasted": folder.wasted_bytes,
                    "share": folder.share,
                    "files": folder.wasted_files,
                }
                for folder in found
            ]
            self.folders.set_rows(rows, keys=[folder.location for folder in found])
        else:
            self.tree.set_groups(found)

    def show_message(self, text: str) -> None:
        by_folder = self.view.value() == FOLDERS
        self.lists.setCurrentWidget(self.folders if by_folder else self.tree)
        self.folders_hint.setVisible(by_folder)
        self.tree.set_groups([])
        self.folders.set_rows([])
        for shown in (self.tree, self.folders):
            shown.set_empty_text(text)

    # --- single folders ----------------------------------------------------------------------

    def _add_folder_actions(self, menu: QMenu, folder: Location) -> None:
        menu.addAction("Clean it up…", lambda: self.cleanup_wanted.emit(folder.label, ""))
        menu.addAction("Can it be deleted?", lambda: self.check_wanted.emit(folder.label))
        add_place_actions(menu, self, self.session, folder)

    # --- single files ------------------------------------------------------------------------

    def _show_file(self, item: QTreeWidgetItem) -> None:
        place = item.data(FILE_COLUMN, DATA_ROLE)
        if isinstance(place, Location):
            show_place(self, self.session, place)

    def _open_menu(self, position: QPoint) -> None:
        item = self.tree.itemAt(position)
        if item is not None:
            self.menu_of(item).exec(self.tree.viewport().mapToGlobal(position))

    def menu_of(self, item: QTreeWidgetItem) -> QMenu:
        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        data = item.data(FILE_COLUMN, DATA_ROLE)
        if isinstance(data, Location):
            add_place_actions(menu, self, self.session, data)
            menu.addAction("Every place and version of this file", lambda: self.details_wanted.emit(data.label))
            folder = location(data.root_name, split(data.path)[0])
            menu.addAction("Clean up its folder…", lambda: self.cleanup_wanted.emit(folder, ""))
        else:
            menu.addAction("Copy the hash (SHA-256)", lambda: QApplication.clipboard().setText(data.sha256.hex()))
        return menu


class _GroupTree(EmptyText, QTreeWidget):
    """The groups of equal files. Each group is a row of its own, with a row for each file below it."""

    def __init__(self):
        super().__init__()
        self.setHeaderLabels(["File", "Copies", "Size", "Wasted"])
        for column in (1, 2, 3):
            self.headerItem().setTextAlignment(column, RIGHT)
        self.setAlternatingRowColors(True)
        self.setUniformRowHeights(True)
        self.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.setItemDelegateForColumn(FILE_COLUMN, PlacePainter(self))
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.header().setStretchLastSection(False)
        self.header().setSectionResizeMode(FILE_COLUMN, QHeaderView.ResizeMode.Stretch)
        self.header().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)  # keep the given order until a click

    def set_groups(self, groups: Sequence[DuplicateGroup]) -> None:
        self.setSortingEnabled(False)
        self.clear()
        self.addTopLevelItems([_group_item(group) for group in groups])
        self.expandAll()
        self.setSortingEnabled(True)
        for column in (1, 2, 3):
            self.resizeColumnToContents(column)


def _group_item(group: DuplicateGroup) -> SortableTreeItem:
    names = list(dict.fromkeys(split(place.path)[1] for place in group.locations))
    title = names[0] if len(names) == 1 else f"{names[0]}  (also named {', '.join(names[1:3])}{', …' if len(names) > 3 else ''})"
    unknown = "?"  # sizes are unknown for contents that are only listed in imported manifests
    item = SortableTreeItem(
        [title, str(group.copies), format_size(group.size) or unknown, format_size(group.wasted_bytes) or unknown],
        [title, group.copies, group.size, group.wasted_bytes],
    )
    item.setData(FILE_COLUMN, DATA_ROLE, group)
    font = item.font(FILE_COLUMN)
    font.setBold(True)
    for column in range(item.columnCount()):
        item.setFont(column, font)
        if column != FILE_COLUMN:
            item.setTextAlignment(column, RIGHT)
    item.addChildren([_file_item(place) for place in group.locations])
    return item


def _file_item(place: Location) -> SortableTreeItem:
    text = f"{place.label}  ({place.remark})" if place.remark else place.label
    item = SortableTreeItem([text], [place.label, None, None, None])
    item.setData(FILE_COLUMN, DATA_ROLE, place)
    item.setToolTip(FILE_COLUMN, str(place.disk_path))
    return item
