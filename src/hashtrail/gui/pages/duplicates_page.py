"""Page "Duplicates": contents that exist more than once, the most wasteful first."""

from collections.abc import Sequence

from PyQt6.QtCore import QPoint, Qt, pyqtSignal
from PyQt6.QtWidgets import QApplication, QCheckBox, QHeaderView, QLabel, QMenu, QTreeWidget, QTreeWidgetItem

from hashtrail.analysis.duplicates import DuplicateGroup, DuplicateSummary, find_duplicates, summarize_duplicates
from hashtrail.analysis.locations import Location
from hashtrail.gui.dialogs import add_place_actions, show_on_disk
from hashtrail.gui.jobs import Work
from hashtrail.gui.pages.search_page import SearchPage
from hashtrail.gui.session import Session
from hashtrail.gui.tables import RIGHT, EmptyText, SortableTreeItem
from hashtrail.gui.widgets import Choice, StatCard, page_layout, row_of
from hashtrail.paths import location, split
from hashtrail.units import format_count, format_size

SIZE_CHOICES = [
    ("any size", 1),
    ("over 100 KB", 100_000),
    ("over 1 MB", 1_000_000),
    ("over 10 MB", 10_000_000),
    ("over 100 MB", 100_000_000),
    ("over 1 GB", 1_000_000_000),
]
LIMIT_CHOICES = [(f"the {count:,} most wasteful", count) for count in (200, 1000, 5000)]
FILE_COLUMN = 0
DATA_ROLE = Qt.ItemDataRole.UserRole  # where a row keeps its Location, or its DuplicateGroup


class DuplicatesPage(SearchPage):
    """The page that lists files with the same content, below each other."""

    details_wanted = pyqtSignal(str)  # the user wants to know more about this file (ROOT:PATH)
    cleanup_wanted = pyqtSignal(str, str)  # what could go from this folder, if there is a copy in the other one?

    def __init__(self, session: Session):
        super().__init__(session)
        layout = page_layout(
            self,
            "Duplicates",
            "Files with the same content, those that waste the most space first. Double-click a file to see it on "
            "the disk. Before you delete one, right-click it and choose “Every place and version of this file”: that "
            "looks whether the others are still there. For many at once, there is “Clean up its folder”.",
        )
        self.across_roots = QCheckBox("only in more than one root")
        self.min_size = Choice(SIZE_CHOICES)
        self.limit = Choice(LIMIT_CHOICES)
        layout.addLayout(
            row_of(
                QLabel("Files in"), self.root_choice, QLabel("of"), self.min_size, self.across_roots, None,
                QLabel("Show"), self.limit,
            )
        )  # fmt: skip
        self.groups_card = StatCard("contents exist more than once")
        self.wasted_card = StatCard("taken by the extra copies")
        layout.addLayout(row_of(self.groups_card, self.wasted_card, None))
        layout.addWidget(self.doubts_label)
        self.tree = _GroupTree()
        layout.addWidget(self.tree, stretch=1)

        self.watch_filters(self.across_roots, self.min_size, self.limit)
        self.tree.itemDoubleClicked.connect(self._show_file)
        self.tree.customContextMenuRequested.connect(self._open_menu)

    # --- searching (see SearchPage) ----------------------------------------------------------

    def make_search(self) -> Work:
        root_name = self.root_choice.value()
        filters = {
            "root_names": [root_name] if root_name else [],
            "min_size": self.min_size.value(),
            "across_roots": self.across_roots.isChecked(),
        }
        limit = self.limit.value()

        def work(db, report_progress, should_stop):  # runs in the background
            return find_duplicates(db, **filters, limit=limit), summarize_duplicates(db, **filters)

        return work

    def show_results(self, results: tuple[list[DuplicateGroup], DuplicateSummary]) -> None:
        groups, summary = results
        self.groups_card.set_value(format_count(summary.groups))
        self.wasted_card.set_value(format_size(summary.wasted_bytes))
        self.tree.set_empty_text(self.nothing_found_text("No duplicates found."))
        self.tree.set_groups(groups)

    def show_message(self, text: str) -> None:
        self.tree.set_groups([])
        self.tree.set_empty_text(text)

    # --- single files ------------------------------------------------------------------------

    def _show_file(self, item: QTreeWidgetItem) -> None:
        place = item.data(FILE_COLUMN, DATA_ROLE)
        if isinstance(place, Location):
            show_on_disk(self, place.disk_path)

    def _open_menu(self, position: QPoint) -> None:
        item = self.tree.itemAt(position)
        if item is not None:
            self.menu_of(item).exec(self.tree.viewport().mapToGlobal(position))

    def menu_of(self, item: QTreeWidgetItem) -> QMenu:
        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        data = item.data(FILE_COLUMN, DATA_ROLE)
        if isinstance(data, Location):
            add_place_actions(menu, self, data)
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
