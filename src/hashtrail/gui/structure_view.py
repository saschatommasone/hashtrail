"""The picture of two folders: those of A on the left, those of B on the right, and bands between them.

What belongs together is worked out in analysis/structure.py. This paints it, and lets the user open folders, and see in words where the
files of a folder are.

Each closed folder has a bar, whose whole height stands for all of its files, however many there are. The colors say where these are on the
other side, and a band leads there.
"""

import math
from collections.abc import Callable
from dataclasses import dataclass

from PyQt6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, pyqtSignal
from PyQt6.QtGui import (
    QColor,
    QContextMenuEvent,
    QFont,
    QFontMetrics,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QResizeEvent,
)
from PyQt6.QtWidgets import QMenu, QPushButton, QScrollArea, QSizePolicy, QToolTip, QVBoxLayout, QWidget

from hashtrail.analysis.locations import Location
from hashtrail.analysis.structure import (
    A,
    B,
    FILES,
    FOLDER,
    MORE,
    NAMES,
    ONLY_HERE,
    OTHER_CONTENT,
    OTHER_PLACE,
    SAME_PLACE,
    Opened,
    Picture,
    Row,
    Structure,
)
from hashtrail.gui.session import LatestSearch, Session
from hashtrail.gui.style import current_colors
from hashtrail.gui.tables import LEFT, RIGHT, PlacePainter, bold_font
from hashtrail.gui.widgets import PathLabel, hint_label, row_of
from hashtrail.paths import put_into
from hashtrail.units import format_size, plural

ROW_HEIGHT = 28
BAR_WIDTH = 6
GAP = 3  # above and below the bar of a row
INDENT = 16
ARROW_WIDTH = 16
MARGIN = 10
THINNEST_BAND = 1.5
LEGEND = (
    (SAME_PLACE, "in the same place"),
    (OTHER_PLACE, "in another place"),
    (ONLY_HERE, "only in one of them. With a band: the other one has another file with this name"),
)
HOW_TO = "Click on a folder to see where its files are. A double-click opens it on both sides."


@dataclass(frozen=True)
class Shown:
    """What the view shows: made in the background, see `prepare`."""

    structure: Structure
    opened: Opened
    picture: Picture


def prepare(structure: Structure) -> Shown:
    """The first view of two folders. With many files, that takes a while."""
    opened = structure.first_view()
    return Shown(structure, opened, structure.picture(opened))


def color_of(kind: str) -> QColor:
    colors = current_colors()
    return QColor({SAME_PLACE: colors.same_place, OTHER_PLACE: colors.accent, OTHER_CONTENT: colors.bad, ONLY_HERE: colors.bad}[kind])


class StructureView(QWidget):
    """The picture, and a legend above it.

    `words` says something about the selected folder, and `pair_button` compares it. The page has to find a place for these two.
    """

    pair_wanted = pyqtSignal(str, str)  # compare only these two folders (ROOT:PATH)

    def __init__(self, session: Session, add_folder_actions: Callable[[QMenu, Location], None]):
        """`add_folder_actions(menu, place)` fills the menu of a folder."""
        super().__init__()
        self._search = LatestSearch(session)
        self._add_folder_actions = add_folder_actions
        self._folders: tuple[Location, Location] | None = None
        self._shown: Shown | None = None
        self._pair: tuple[str, str] | None = None  # what the button would compare

        self.canvas = _Canvas()
        self.canvas.row_selected.connect(self._describe_row)
        self.canvas.row_opened.connect(self.open_row)
        self.canvas.menu_wanted.connect(lambda row, position: self.row_menu(row).exec(position))
        self.scroll_area = QScrollArea()
        self.scroll_area.setObjectName("Picture")
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll_area.setWidget(self.canvas)
        self.canvas.scroll_area = self.scroll_area

        self.title = PathLabel()
        self.title.setObjectName("SectionTitle")
        self.text = hint_label()
        self.text.setMinimumHeight(2 * self.text.fontMetrics().lineSpacing())  # so that the picture doesn't jump
        self.text.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.pair_button = QPushButton("Compare only these two")
        self.pair_button.clicked.connect(lambda: self._compare(*self._pair))
        self.words = QWidget()
        words = QVBoxLayout(self.words)
        words.setContentsMargins(0, 0, 0, 0)
        words.setSpacing(2)
        words.addWidget(self.title)
        words.addWidget(self.text)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        legend = row_of(spacing=6)
        for kind, meaning in LEGEND:
            legend.addWidget(_Swatch(kind))
            legend.addWidget(hint_label(meaning, is_long=False))
            legend.addSpacing(14)
        legend.addStretch()
        layout.addLayout(legend)
        layout.addWidget(self.scroll_area, stretch=1)
        self.clear()

    # --- what is shown -----------------------------------------------------------------------

    def clear(self) -> None:
        self._search.drop()
        self._shown = self._folders = None
        self.canvas.show_picture(None, ("", ""))
        self._describe_row(None)

    def show_folders(self, folder_a: Location, folder_b: Location, shown: Shown) -> None:
        self._search.drop()
        self._folders, self._shown = (folder_a, folder_b), shown
        self.scroll_area.verticalScrollBar().setValue(0)
        self.canvas.show_picture(shown.picture, (folder_a.label, folder_b.label))
        self._describe_row(None)

    def open_row(self, row: Row) -> None:
        """Open or close a folder, or show more folders. The new picture is made in the background."""
        shown = self._shown
        if shown is None or not row.can_open:
            return
        change = shown.structure.show_more if row.kind == MORE else shown.structure.toggle
        opened = change(shown.opened, row.side, row.folder)
        self._shown = Shown(shown.structure, opened, shown.picture)  # the next click may come before the picture

        def show(picture: Picture) -> None:
            self._shown = Shown(shown.structure, opened, picture)
            self.canvas.change_picture(picture, row)

        self._search.start(lambda db, report_progress, should_stop: shown.structure.picture(opened), show, on_failure=lambda error: None)

    def _place(self, side: int, path: str) -> Location:
        folder = self._folders[side]
        return Location(folder.root_name, folder.root_folder, put_into(folder.path, path))

    def _describe_row(self, row: Row | None) -> None:
        """Say in words where the files of this row are."""
        self._pair = None
        if self._shown is None:
            self.title.setText("")
            self.text.setText("")
        elif row is None:
            self.title.setText("")
            self.text.setText(HOW_TO)
            if (better := self._shown.structure.better_pair) is not None:
                self._pair = better
                side = A if better[A] else B
                self.text.setText(
                    f"Most of {NAMES[1 - side]} is in “{better[side]}” of {NAMES[side]}, with the same folders. If you compare "
                    f"{NAMES[1 - side]} only "
                    "with that folder, most files are in the same place, and the real differences are easier to see."
                )
        else:
            size = format_size(row.numbers.size) if row.numbers.size else ""
            what = {FOLDER: "", FILES: ", files directly in it", MORE: f", {row.name}"}[row.kind]
            label = self._place(row.side, row.path).label
            self.title.setText(f"{NAMES[row.side]}: {label}{what}  ·  {'  ·  '.join(filter(None, [plural(row.numbers.files, 'file'), size]))}")
            self.text.setText(row.text)
            if row.kind == FOLDER and row.best is not None and (row.path or row.best):
                self._pair = (row.path, row.best) if row.side == A else (row.best, row.path)
        self.pair_button.setEnabled(self._pair is not None)

    # --- actions -----------------------------------------------------------------------------

    def _compare(self, path_a: str, path_b: str) -> None:
        self.pair_wanted.emit(self._place(A, path_a).label, self._place(B, path_b).label)

    def row_menu(self, row: Row) -> QMenu:
        self.canvas.select(row)
        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        if row.can_open:
            text = "Show more folders" if row.kind == MORE else "Close folder" if row.is_open else "Open folder"
            menu.addAction(text, lambda: self.open_row(row))
        if self._pair is not None:
            pair = self._pair
            menu.addAction("Compare only these two", lambda: self._compare(*pair))
        menu.addSection(f"Folder in {NAMES[row.side]}")
        self._add_folder_actions(menu, self._place(row.side, row.path))
        return menu


class _Swatch(QWidget):
    """A small square in the color of the legend."""

    def __init__(self, kind: str):
        super().__init__()
        self._kind = kind
        self.setFixedSize(12, 12)

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color_of(self._kind))
        painter.drawRoundedRect(self.rect(), 3, 3)


class _Canvas(QWidget):
    """Paints the picture, and finds out what the mouse and the keyboard mean."""

    row_selected = pyqtSignal(object)  # a Row, or None
    row_opened = pyqtSignal(object)
    menu_wanted = pyqtSignal(object, QPoint)

    def __init__(self):
        super().__init__()
        self.scroll_area: QScrollArea | None = None
        self.picture: Picture | None = None
        self._labels = ("", "")
        self._selected: Row | None = None
        self._hovered: Row | None = None
        self._hovered_band: int | None = None
        self._paths: list[QPainterPath] = []  # of the bands, for the width that the picture has now
        self._bands_of: dict[tuple[int, int], list[int]] = {}  # {(side, row number): its bands}
        self._row_at: tuple[dict[int, int], dict[int, int]] = ({}, {})  # {line: number of the row}
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.MinimumExpanding)
        self.setAccessibleName("The folders of A and B, and which of them have the same files")

    # --- contents ----------------------------------------------------------------------------

    def show_picture(self, picture: Picture | None, labels: tuple[str, str]) -> None:
        self.picture, self._labels = picture, labels
        self._selected = self._hovered = self._hovered_band = None
        self._row_at = tuple({row.line: number for number, row in enumerate(rows)} for rows in picture.rows) if picture else ({}, {})
        self._bands_of = {}
        for number, band in enumerate(picture.bands if picture else ()):
            self._bands_of.setdefault((A, band.row_a), []).append(number)
            self._bands_of.setdefault((B, band.row_b), []).append(number)
        self.setMinimumHeight((picture.lines if picture else 0) * ROW_HEIGHT + 2 * GAP)
        self._lay_out_bands()
        self.updateGeometry()
        self.update()

    def change_picture(self, picture: Picture, clicked: Row) -> None:
        """After a folder was opened or closed. What the user has clicked on stays where it is on the screen."""
        selected = self._selected
        self.show_picture(picture, self._labels)
        if selected is not None:
            self.select(picture.row(selected.key))
        now = picture.row(clicked.key) or picture.row((clicked.side, FOLDER, clicked.folder))
        if now is not None and self.scroll_area is not None:
            self.scroll_area.widget().resize(self.width(), max(self.minimumHeight(), self.scroll_area.viewport().height()))
            bar = self.scroll_area.verticalScrollBar()
            bar.setValue(bar.value() + (now.line - clicked.line) * ROW_HEIGHT)

    def select(self, row: Row | None) -> None:
        self._selected = row
        self.setAccessibleDescription(row.text if row else "")
        self.row_selected.emit(row)
        self.update()

    def selected(self) -> Row | None:
        return self._selected

    def sizeHint(self) -> QSize:
        return QSize(600, self.minimumHeight())

    # --- where everything is -----------------------------------------------------------------

    def _side_width(self) -> int:
        """Of the names on the left and on the right. The bands are in between."""
        return (self.width() - min(max(self.width() // 4, 110), 300)) // 2

    def row_area(self, row: Row) -> QRect:
        width = self._side_width()
        return QRect(0 if row.side == A else self.width() - width, GAP + row.line * ROW_HEIGHT, width, ROW_HEIGHT)

    def _bar_area(self, row: Row) -> QRectF:
        area = self.row_area(row)
        return QRectF(area.right() + 1 - BAR_WIDTH if row.side == A else area.left(), area.top() + GAP, BAR_WIDTH, ROW_HEIGHT - 2 * GAP)

    def _text_area(self, row: Row) -> QRect:
        area = self.row_area(row).adjusted(MARGIN + row.depth * INDENT, 0, -MARGIN, 0)
        return area.adjusted(0, 0, -BAR_WIDTH, 0) if row.side == A else area.adjusted(BAR_WIDTH, 0, 0, 0)

    def arrow_area(self, row: Row) -> QRect:
        area = self._text_area(row)
        return QRect(area.left(), area.top(), ARROW_WIDTH, area.height())

    def row_at(self, position: QPoint) -> Row | None:
        if self.picture is None:
            return None
        width = self._side_width()
        side = A if position.x() < width else B if position.x() >= self.width() - width else None
        number = None if side is None else self._row_at[side].get((position.y() - GAP) // ROW_HEIGHT)
        return None if number is None else self.picture.rows[side][number]

    def band_at(self, position: QPointF) -> int | None:
        for number in reversed(range(len(self._paths))):
            path = self._paths[number]
            if path.controlPointRect().contains(position) and path.contains(position):
                return number
        return None

    def _lay_out_bands(self) -> None:
        self._paths = []
        for band in self.picture.bands if self.picture else ():
            ends = []
            for side, number, top, bottom in ((A, band.row_a, band.top_a, band.bottom_a), (B, band.row_b, band.top_b, band.bottom_b)):
                bar = self._bar_area(self.picture.rows[side][number])
                middle = bar.top() + (top + bottom) / 2 * bar.height()
                half = max((bottom - top) * bar.height(), THINNEST_BAND) / 2
                ends.append((bar.right() if side == A else bar.left(), middle - half, middle + half))
            (left, top_left, bottom_left), (right, top_right, bottom_right) = ends
            center = (left + right) / 2
            path = QPainterPath(QPointF(left, top_left))
            path.cubicTo(QPointF(center, top_left), QPointF(center, top_right), QPointF(right, top_right))
            path.lineTo(right, bottom_right)
            path.cubicTo(QPointF(center, bottom_right), QPointF(center, bottom_left), QPointF(left, bottom_left))
            path.closeSubpath()
            self._paths.append(path)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._lay_out_bands()

    # --- painting ----------------------------------------------------------------------------

    def paintEvent(self, event: QPaintEvent) -> None:
        if self.picture is None:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._paint_bands(painter, QRectF(event.rect()))
        first, last = (event.rect().top() - GAP) // ROW_HEIGHT, (event.rect().bottom() - GAP) // ROW_HEIGHT
        for side in (A, B):
            for line in range(first, last + 1):
                if (number := self._row_at[side].get(line)) is not None:
                    self._paint_row(painter, self.picture.rows[side][number])

    def _paint_bands(self, painter: QPainter, visible: QRectF) -> None:
        active = self._active_bands()
        order = sorted(range(len(self._paths)), key=lambda band_number: (band_number in active, self.picture.bands[band_number].kind != SAME_PLACE))
        painter.setPen(Qt.PenStyle.NoPen)
        for number in order:
            if not self._paths[number].controlPointRect().intersects(visible):
                continue
            color = color_of(self.picture.bands[number].kind)
            color.setAlphaF(0.75 if number in active else 0.12 if active else 0.4)
            painter.fillPath(self._paths[number], color)

    def _active_bands(self) -> set[int]:
        """Those that stand out, because of the mouse or of what is selected."""
        if self._hovered_band is not None:
            return {self._hovered_band}
        row = self._hovered or self._selected
        if row is None:
            return set()
        number = self._row_at[row.side].get(row.line)
        end = number
        if row.is_open:  # all rows in it
            rows = self.picture.rows[row.side]
            end = next((other - 1 for other in range(number + 1, len(rows)) if rows[other].depth <= row.depth), len(rows) - 1)
        return {band for row_number in range(number, end + 1) for band in self._bands_of.get((row.side, row_number), ())}

    def _paint_row(self, painter: QPainter, row: Row) -> None:
        """One row: its background, the bar, the arrow, the numbers and the name."""
        colors = current_colors()
        area, text_area = self.row_area(row), self._text_area(row)
        is_selected = self._selected is not None and row.key == self._selected.key
        if is_selected or row is self._hovered:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(colors.selection if is_selected else colors.alternate_row))
            painter.drawRoundedRect(area.adjusted(2, 1, -BAR_WIDTH - 2, -1) if row.side == A else area.adjusted(BAR_WIDTH + 2, 1, -2, -1), 6, 6)
        self._paint_bar(painter, row)
        if row.can_open:
            self._paint_arrow(painter, row)
        text_area.setLeft(text_area.left() + ARROW_WIDTH)

        # The numbers first: they always fit, and the name gets the rest.
        normal, bold = QFont(self.font()), bold_font(self.font())
        numbers = row.numbers
        only = ""
        if numbers.only:
            only = f"{'all' if numbers.only == numbers.files else f'{numbers.only:,}'} only in {NAMES[row.side]}"
        for text, font, color in ((only, bold, colors.text), (f"{numbers.files:,}{'  ·  ' if only else ''}", normal, colors.muted_text)):
            painter.setFont(font)
            painter.setPen(QColor(color))
            painter.drawText(text_area, RIGHT, text)
            text_area.setRight(text_area.right() - QFontMetrics(font).horizontalAdvance(text))
        text_area.setRight(text_area.right() - MARGIN)
        self._paint_name(painter, row, text_area, normal, bold)

    def _paint_name(self, painter: QPainter, row: Row, area: QRect, normal: QFont, bold: QFont) -> None:
        colors = current_colors()
        painter.setPen(QColor(colors.text if row.kind == FOLDER else colors.muted_text))
        if row.kind == FOLDER and not row.path:  # the whole of A or B: the name of its root stands out, as in all lists
            name, rest = PlacePainter.shown_parts(self._labels[row.side], area.width(), normal)
            painter.setFont(bold)
            painter.drawText(area, LEFT, name)
            painter.setFont(normal)
            painter.drawText(area.adjusted(math.ceil(QFontMetrics(bold).horizontalAdvance(name)), 0, 0, 0), LEFT, rest)
            return
        painter.setFont(normal)
        painter.drawText(area, LEFT, QFontMetrics(normal).elidedText(row.name, Qt.TextElideMode.ElideMiddle, area.width()))

    def _paint_bar(self, painter: QPainter, row: Row) -> None:
        bar, done = self._bar_area(row), 0
        painter.setPen(Qt.PenStyle.NoPen)
        parts = [part for part in row.parts if part.files]
        for number, part in enumerate(parts):
            top = bar.top() + done / row.numbers.files * bar.height()
            height = part.files / row.numbers.files * bar.height()
            done += part.files
            gap = 1 if height > 4 and number + 1 < len(parts) else 0  # so that two bands of the same color are two parts
            height = max(height - gap, 2)  # one file of a million must not disappear
            painter.fillRect(QRectF(bar.left(), min(top, bar.bottom() - height), bar.width(), height), color_of(part.kind))

    def _paint_arrow(self, painter: QPainter, row: Row) -> None:
        center = QRectF(self.arrow_area(row)).center() - QPointF(3, 0)
        points = [QPointF(-3.5, -2), QPointF(0, 2), QPointF(3.5, -2)] if row.is_open else [QPointF(-2, -3.5), QPointF(2, 0), QPointF(-2, 3.5)]
        pen = QPen(current_colors().muted_text_color(), 1.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.drawPolyline([center + point for point in points])

    # --- mouse and keyboard ------------------------------------------------------------------

    def _hover(self, row: Row | None, band: int | None) -> None:
        if row is not self._hovered or band != self._hovered_band:
            self._hovered, self._hovered_band = row, band
            self.update()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        row = self.row_at(event.position().toPoint())
        self._hover(row, None if row is not None else self.band_at(event.position()))

    def leaveEvent(self, event: QEvent) -> None:
        self._hover(None, None)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            return
        row = self.row_at(event.position().toPoint())
        self.select(row)
        if row is not None and row.can_open and (row.kind == MORE or self.arrow_area(row).contains(event.position().toPoint())):
            self.row_opened.emit(row)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        row = self.row_at(event.position().toPoint())
        if row is not None and row.kind == FOLDER and not self.arrow_area(row).contains(event.position().toPoint()):
            self.row_opened.emit(row)

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        row = self.row_at(event.pos())
        if row is not None:
            self.menu_wanted.emit(row, event.globalPos())

    def keyPressEvent(self, event: QKeyEvent) -> None:
        """Up and down in one side, left and right to the other one, Return opens a folder."""
        if self.picture is None:
            return
        key, row = event.key(), self._selected
        if row is None:
            if key in (Qt.Key.Key_Down, Qt.Key.Key_Up):
                self._go_to(self.picture.rows[A][0])
            else:
                super().keyPressEvent(event)
            return
        rows = self.picture.rows[row.side]
        number = self._row_at[row.side][row.line]
        if key in (Qt.Key.Key_Down, Qt.Key.Key_Up):
            self._go_to(rows[max(0, min(len(rows) - 1, number + (1 if key == Qt.Key.Key_Down else -1)))])
        elif key in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            others = self.picture.rows[A if key == Qt.Key.Key_Left else B]
            self._go_to(min(others, key=lambda candidate: abs(candidate.line - row.line)))
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.row_opened.emit(row)
        else:
            super().keyPressEvent(event)

    def _go_to(self, row: Row) -> None:
        self.select(row)
        if self.scroll_area is not None:
            center = self.row_area(row).center()
            self.scroll_area.ensureVisible(center.x(), center.y(), 0, ROW_HEIGHT)

    def tip_at(self, position: QPoint) -> str:
        """What the mouse is over, in words."""
        row = self.row_at(position)
        if row is not None:
            name = row.path or self._labels[row.side]
            return f"{name if row.kind == FOLDER else f'{name}: {row.name}'}\n{plural(row.numbers.files, 'file')}. {row.text}"
        number = self.band_at(QPointF(position))
        if number is None:
            return ""
        band = self.picture.bands[number]
        one, other = (self.picture.rows[side][row_number] for side, row_number in ((A, band.row_a), (B, band.row_b)))
        what = {
            SAME_PLACE: "in the same place",
            OTHER_PLACE: "with the same content, in another place",
            OTHER_CONTENT: "with the same name, but another content",
        }
        count = f"{band.files_a:,} in A, {band.files_b:,} in B" if band.files_a != band.files_b else plural(band.files_a, "file")
        return f"A: {one.path or self._labels[A]}\nB: {other.path or self._labels[B]}\n{count}, {what[band.kind]}"

    def event(self, event: QEvent) -> bool:
        if event.type() == QEvent.Type.ToolTip:
            text = self.tip_at(event.pos())
            if text:
                QToolTip.showText(event.globalPos(), text, self)
            else:
                QToolTip.hideText()
            return True
        return super().event(event)
