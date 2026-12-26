"""The tables of the GUI.

They can be sorted by clicking on a heading, their columns can be resized, long paths are
shortened in the middle, and a text explains why a table is empty.
"""

from collections.abc import Callable, Sequence
from typing import Any

from PyQt6.QtCore import QPoint, QSignalBlocker, Qt
from PyQt6.QtGui import QPainter
from PyQt6.QtWidgets import QAbstractItemView, QHeaderView, QMenu, QTableWidget, QTableWidgetItem, QTreeWidgetItem

from hashtrail.gui.style import current_colors
from hashtrail.output import Column

RIGHT = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
WIDEST_COLUMN = 320  # wider contents are shortened, until the user makes the column wider
KEY_ROLE = Qt.ItemDataRole.UserRole  # where the first cell of a row keeps the number of its key


def sort_key(value: Any) -> tuple:
    """Makes any two values of a column comparable: unknown ones (None) come first, and
    upper/lower case doesn't matter in texts."""
    if value is None:
        return (0,)
    return (1, value.casefold() if isinstance(value, str) else value)


class EmptyText:
    """For tables and trees: shows a text in the middle as long as there are no rows."""

    _empty_text = ""

    def set_empty_text(self, text: str) -> None:
        self._empty_text = text
        self.viewport().update()

    def empty_text(self) -> str:
        return self._empty_text

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if self._empty_text and self.model().rowCount() == 0:
            painter = QPainter(self.viewport())
            painter.setPen(current_colors().muted_text_color())
            area = self.viewport().rect().adjusted(40, 20, -40, -20)
            painter.drawText(area, int(Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap), self._empty_text)


class _Cell(QTableWidgetItem):
    """A cell that is sorted by its value, not by the text it shows: 9 MB comes before 10 MB."""

    def __init__(self, column: Column, value: Any):
        super().__init__(column.show(value))
        self.value = value
        if column.align_right:
            self.setTextAlignment(RIGHT)

    def __lt__(self, other: "_Cell") -> bool:
        return sort_key(self.value) < sort_key(other.value)


class SortableTreeItem(QTreeWidgetItem):
    """The same for a row of a tree: `values` are what its columns are sorted by."""

    def __init__(self, texts: Sequence[str], values: Sequence[Any]):
        super().__init__(list(texts))
        self.values = list(values)

    def __lt__(self, other: "SortableTreeItem") -> bool:
        column = self.treeWidget().sortColumn()
        return sort_key(self.values[column]) < sort_key(other.values[column])


class DataTable(EmptyText, QTableWidget):
    """A read-only table that selects whole rows.

    columns  what to show of each row, which is a dict (columns without a title are left out)
    stretch  keys of the columns that share the space left over: those with long paths

    Each row can carry a key, e.g. the name of a root: that is what `selected_key` returns.
    """

    def __init__(self, columns: Sequence[Column], stretch: Sequence[str], empty_text: str = ""):
        self._columns = [column for column in columns if column.title]
        super().__init__(0, len(self._columns))
        self._stretch = [index for index, column in enumerate(self._columns) if column.key in stretch]
        self._keys: list[Any] = []
        self._add_menu_actions: Callable[[QMenu, Any], None] | None = None
        self.set_empty_text(empty_text)

        self.setHorizontalHeaderLabels([column.title for column in self._columns])
        for index, column in enumerate(self._columns):
            if column.align_right:
                self.horizontalHeaderItem(index).setTextAlignment(RIGHT)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setAlternatingRowColors(True)
        self.setShowGrid(False)
        self.setWordWrap(False)
        self.setTextElideMode(Qt.TextElideMode.ElideMiddle)  # the end of a path says the most
        self.verticalHeader().setVisible(False)
        self.verticalHeader().setDefaultSectionSize(30)
        header = self.horizontalHeader()
        header.setHighlightSections(False)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)  # keep the given order until a click
        header.sortIndicatorChanged.connect(self._make_room_for_arrow)
        self._share_width()

    # --- rows --------------------------------------------------------------------------------

    def set_rows(self, rows: Sequence[dict], keys: Sequence[Any] | None = None, keep_widths: bool = False) -> None:
        """Replace all rows. The row that was selected stays selected, if its key is still there.

        `keep_widths` is for a list that changes often: its columns can get wider, but not narrower. So
        nothing jumps around, and columns that the user has made wider stay like that.
        """
        selected_key = self.selected_key()
        with QSignalBlocker(self):  # while old and new rows are mixed, nobody must ask for the selected one
            self._keys = list(keys) if keys is not None else list(range(len(rows)))
            self.setSortingEnabled(False)  # else a row could move away while its cells are filled in
            self.setRowCount(len(rows))
            for row_index, row in enumerate(rows):
                for column_index, column in enumerate(self._columns):
                    cell = _Cell(column, row.get(column.key))
                    if column_index in self._stretch:
                        cell.setToolTip(cell.text())
                    self.setItem(row_index, column_index, cell)
                self.item(row_index, 0).setData(KEY_ROLE, row_index)
            self.setSortingEnabled(True)
            self._share_width(keep_widths)
            self.clearSelection()
            if keys is not None and selected_key is not None:
                self.select_key(selected_key)
        self.itemSelectionChanged.emit()

    def key_at(self, row: int) -> Any:
        return self._keys[self.item(row, 0).data(KEY_ROLE)]

    def selected_key(self) -> Any | None:
        selected_rows = self.selectionModel().selectedRows()
        return self.key_at(selected_rows[0].row()) if selected_rows else None

    def select_key(self, key: Any) -> None:
        for row in range(self.rowCount()):
            if self.key_at(row) == key:
                self.selectRow(row)
                return

    def _share_width(self, keep_widths: bool = False) -> None:
        """Make columns as wide as their contents; the stretch columns share what is left."""
        header = self.horizontalHeader()
        # Otherwise, Qt keeps room for an arrow in every heading, although only one can have it.
        header.setSortIndicatorShown(False)
        for index in range(self.columnCount()):
            header.setSectionResizeMode(index, QHeaderView.ResizeMode.Interactive)
            width_before = self.columnWidth(index) if keep_widths else 0
            self.resizeColumnToContents(index)
            self.setColumnWidth(index, max(min(self.columnWidth(index), WIDEST_COLUMN), width_before))
        header.setSortIndicatorShown(True)
        self._make_room_for_arrow(header.sortIndicatorSection())
        for index in self._stretch:
            header.setSectionResizeMode(index, QHeaderView.ResizeMode.Stretch)

    def _make_room_for_arrow(self, index: int) -> None:
        """Show the whole heading of the column that the table is sorted by, together with its arrow."""
        if 0 <= index < self.columnCount() and index not in self._stretch:
            width_with_arrow = self.horizontalHeader().sectionSizeHint(index)
            self.setColumnWidth(index, max(self.columnWidth(index), width_with_arrow))

    # --- menu of a row -----------------------------------------------------------------------

    def set_row_menu(self, add_actions: Callable[[QMenu, Any], None]) -> None:
        """Give the rows a menu, opened with a right-click. `add_actions(menu, key)` fills it."""
        self._add_menu_actions = add_actions
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._open_row_menu)

    def row_menu(self, row: int) -> QMenu:
        self.selectRow(row)
        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._add_menu_actions(menu, self.key_at(row))
        return menu

    def _open_row_menu(self, position: QPoint) -> None:
        row = self.rowAt(position.y())
        if row >= 0:
            self.row_menu(row).exec(self.viewport().mapToGlobal(position))
