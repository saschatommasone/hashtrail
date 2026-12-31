"""The tables of the GUI.

They can be sorted by clicking on a heading, their columns can be resized, long paths are
shortened in the middle, and a text explains why a table is empty.
"""

import math
from collections.abc import Callable, Sequence
from typing import Any

from PyQt6.QtCore import QModelIndex, QPoint, QPointF, QSignalBlocker, QSize, Qt
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QFontMetricsF, QPainter, QPaintEvent
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QMenu,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
    QTreeWidget,
    QTreeWidgetItem,
)

from hashtrail.gui.style import current_colors
from hashtrail.output import Column

LEFT = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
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

    def paintEvent(self, event: QPaintEvent) -> None:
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


class PlacePainter(QStyledItemDelegate):
    """Draws a place in the catalog, such as nas:Photos/2024, with the name of its root in bold.

    So it is easy to see on which disk something is. If there isn't enough room, only the path is shortened, not the name.
    A text without a colon is the name of a root: a name can't contain one. In a tree, only the rows below others are places.
    """

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        if not self._is_place(index):
            super().paint(painter, option, index)
            return
        option = QStyleOptionViewItem(option)
        self.initStyleOption(option, index)
        style = option.widget.style()
        margin = style.pixelMetric(QStyle.PixelMetric.PM_FocusFrameHMargin, option, option.widget) + 1
        area = style.subElementRect(QStyle.SubElement.SE_ItemViewItemText, option, option.widget).adjusted(margin, 0, -margin, 0)
        name, rest = self.shown_parts(option.text, area.width(), option.font)
        option.text = ""
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, option, painter, option.widget)  # the background
        normal, bold = option.font, bold_font(option.font)
        metrics = QFontMetricsF(normal)
        # At the same height as Qt writes the other columns: it rounds the height of a line up.
        line = QStyle.alignedRect(option.direction, LEFT, QSize(area.width(), math.ceil(metrics.height())), area)
        base_line = line.top() + metrics.ascent()
        painter.save()
        painter.setPen(QColor(current_colors().text))
        painter.setFont(bold)
        painter.drawText(QPointF(area.left(), base_line), name)
        painter.setFont(normal)
        painter.drawText(QPointF(area.left() + QFontMetricsF(bold).horizontalAdvance(name), base_line), rest)
        painter.restore()

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        size = super().sizeHint(option, index)
        if not self._is_place(index):
            return size
        name = _split_place(index.data() or "")[0]
        wider = QFontMetrics(bold_font(option.font)).horizontalAdvance(name) - QFontMetrics(option.font).horizontalAdvance(name)
        return size + QSize(max(wider, 0), 0)

    def _is_place(self, index: QModelIndex) -> bool:
        return index.parent().isValid() or not isinstance(self.parent(), QTreeWidget)

    @staticmethod
    def shown_parts(text: str, width: int, font: QFont) -> tuple[str, str]:
        """The name of the root, and the rest of the text, as they fit into this width."""
        name, rest = _split_place(text)
        bold, normal = QFontMetrics(bold_font(font)), QFontMetrics(font)
        name = bold.elidedText(name, Qt.TextElideMode.ElideMiddle, width)
        return name, normal.elidedText(rest, Qt.TextElideMode.ElideMiddle, max(width - bold.horizontalAdvance(name), 0))


def _split_place(text: str) -> tuple[str, str]:
    """ "nas:Photos/2024" -> ("nas", ":Photos/2024"). A place that isn't in the catalog has no name."""
    if text.startswith("/"):
        return "", text
    name, colon, path = text.partition(":")
    return name, colon + path


def bold_font(font: QFont) -> QFont:
    bold = QFont(font)
    bold.setWeight(QFont.Weight.DemiBold)
    return bold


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
    places   keys of the columns with places in the catalog (ROOT:PATH): the name of the root stands out there

    Each row can carry a key, e.g. the name of a root: that is what `selected_key` returns.
    """

    def __init__(self, columns: Sequence[Column], stretch: Sequence[str], empty_text: str = "", places: Sequence[str] = ()):
        self._columns = [column for column in columns if column.title]
        super().__init__(0, len(self._columns))
        self._stretch = [index for index, column in enumerate(self._columns) if column.key in stretch]
        self._keys: list[Any] = []
        self._add_menu_actions: Callable[[QMenu, Any], None] | None = None
        self.set_empty_text(empty_text)
        self.place_columns = [index for index, column in enumerate(self._columns) if column.key in places]
        for index in self.place_columns:
            self.setItemDelegateForColumn(index, PlacePainter(self))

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
