"""Building blocks of the pages and dialogs: page header, buttons, drop-down lists, cards and progress."""

import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QElapsedTimer, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QDropEvent, QPainter, QPaintEvent
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QTabBar,
    QVBoxLayout,
    QWidget,
)

from hashtrail.catalog.roots import list_roots
from hashtrail.gui.session import LatestSearch, Session
from hashtrail.scan.progress import ScanProgress
from hashtrail.steps import Step
from hashtrail.units import format_duration

PROGRESS_STEPS = 1000  # how finely the progress bar moves
STOP = "Stop"
STOPPED = "Stopped, so there is no answer."


def page_layout(page: QWidget, title: str, subtitle: str) -> QVBoxLayout:
    """Give a page its standard look (margins, title, subtitle).

    Returns the layout to which the page adds its own widgets.
    """
    page.setObjectName("Page")
    layout = QVBoxLayout(page)
    layout.setContentsMargins(32, 28, 32, 16)
    layout.setSpacing(14)
    title_label = QLabel(title)
    title_label.setObjectName("PageTitle")
    layout.addWidget(title_label)
    layout.addWidget(hint_label(subtitle))
    layout.addSpacing(4)
    return layout


def dialog_layout(dialog: QDialog) -> QVBoxLayout:
    """Give a dialog its standard look. Returns the layout for its widgets."""
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(24, 20, 24, 18)
    layout.setSpacing(12)
    return layout


def close_button_of(dialog: QDialog) -> QPushButton:
    """A button that closes the dialog."""
    button = QPushButton("Close")
    button.clicked.connect(dialog.close)
    return button


def hint_label(text: str = "", is_long: bool = True) -> QLabel:
    """Explaining text in a quiet color. Long text is broken into lines."""
    label = QLabel(text)
    label.setObjectName("Hint")
    label.setWordWrap(is_long)
    label.setTextFormat(Qt.TextFormat.PlainText)  # a file name can look like HTML
    return label


def show_remarks(label: QLabel, remarks: Sequence[str]) -> None:
    """A line with a bullet for each of them. Without any, the label takes no space."""
    label.setText("\n".join(f"•  {remark}" for remark in remarks))
    label.setVisible(bool(remarks))


def primary_button(text: str) -> QPushButton:
    """The main action of a page, drawn in the accent color."""
    button = QPushButton(text)
    button.setObjectName("Primary")
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    return button


def button_text(text: str) -> str:
    """A text with a name in it, for a button or a check box: there, "&" would mark a shortcut key."""
    return text.replace("&", "&&")


def exclude_each_other(one: QCheckBox, other: QCheckBox) -> None:
    """Ticking one of the boxes unticks the other. Both can be off."""
    for box, opposite in ((one, other), (other, one)):
        box.toggled.connect(
            lambda is_ticked, opposite=opposite: opposite.setChecked(opposite.isChecked() and not is_ticked)
        )


def row_of(*widgets: QWidget | None, spacing: int = 8) -> QHBoxLayout:
    """Widgets next to each other. None is a gap that takes the space left over."""
    row = QHBoxLayout()
    row.setSpacing(spacing)
    for widget in widgets:
        if widget is None:
            row.addStretch()
        else:
            row.addWidget(widget)
    return row


def dropped_paths(event: QDropEvent) -> list[Path]:
    """The files and folders that are dragged into the window, or dropped there."""
    return [Path(url.toLocalFile()) for url in event.mimeData().urls() if url.isLocalFile()]


class Choice(QComboBox):
    """A drop-down list of (text, value) pairs."""

    def __init__(self, items: Sequence[tuple[str, Any]] = ()):
        super().__init__()
        self.set_items(items)

    def set_items(self, items: Sequence[tuple[str, Any]]) -> None:
        """Replace all entries. The chosen value stays chosen, if it still exists."""
        chosen = self.value()
        self.blockSignals(True)  # refilling isn't the same as the user choosing something
        self.clear()
        for text, value in items:
            self.addItem(text, value)
        self.setCurrentIndex(max(self.findData(chosen), 0) if items else -1)
        self.blockSignals(False)

    def value(self) -> Any:
        return self.currentData()

    def choose(self, value: Any) -> None:
        self.setCurrentIndex(self.findData(value))


class TabChoice(QTabBar):
    """Tabs to choose one of a few values. Unlike in a drop-down list, all of them can be seen, each with a number."""

    def __init__(self, items: Sequence[tuple[str, Any]]):
        super().__init__()
        self._texts = [text for text, _ in items]
        self.setDrawBase(False)
        self.setExpanding(False)
        for text, value in items:
            self.setTabData(self.addTab(text), value)

    def value(self) -> Any:
        return self.tabData(self.currentIndex())

    def choose(self, value: Any) -> None:
        self.setCurrentIndex(next(index for index in range(self.count()) if self.tabData(index) == value))

    def show_numbers(self, numbers: Mapping[Any, int]) -> None:
        """The number for each value. Values without one get none."""
        for index, text in enumerate(self._texts):
            value = self.tabData(index)
            self.setTabText(index, f"{text} ({numbers[value]:,})" if value in numbers else text)


class RootChoice(Choice):
    """A drop-down list of the roots in the catalog, which keeps itself up to date.

    first_choice  an entry that stands for no root in particular, e.g. "All roots" (value "")
    entry         how the other entries are worded, e.g. "in {}"
    """

    def __init__(self, session: Session, first_choice: str = "", entry: str = "{}"):
        super().__init__()
        self._session = session
        self._first_items = [(first_choice, "")] if first_choice else []
        self._entry = entry
        session.catalog_changed.connect(self.refresh)
        self.refresh()

    def refresh(self) -> None:
        with self._session.catalog() as db:
            names = [root.name for root in list_roots(db)]
        self.set_items(self._first_items + [(self._entry.format(name), name) for name in names])

    def has_roots(self) -> bool:
        return self.count() > len(self._first_items)


class VerdictLabel(QLabel):
    """A short, bold answer to a question, colored by whether the answer is good news."""

    def __init__(self):
        super().__init__()
        self.setObjectName("Verdict")
        self.setWordWrap(True)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

    def show_verdict(self, text: str, tone: str = "neutral") -> None:
        """tone: "good", "bad" or "neutral" (see the style sheet)."""
        self.setText(text)
        set_tone(self, tone)


class BestBefore(QTimer):
    """Replaces an answer about the disks when it gets old. Else, somebody comes back after a day, and deletes a folder because it is still green."""

    MINUTES = 10

    def __init__(self, verdict: VerdictLabel, what_to_do: str):
        """`what_to_do` to get a new answer: a sentence."""
        super().__init__(verdict)
        self._verdict, self._what_to_do, self._given_at = verdict, what_to_do, 0.0
        self.setInterval(20_000)  # a timer stands still while the computer is asleep, so it often looks at the clock
        self.timeout.connect(self.look_at_the_clock)

    def begin(self) -> None:
        """The answer was given just now. (Whoever shows something else has to `stop` this.)"""
        self._given_at = time.time()
        self.start()

    def look_at_the_clock(self) -> None:
        if not 0 <= time.time() - self._given_at < 60 * self.MINUTES:
            self.stop()
            self._verdict.show_verdict(f"That was true at {datetime.fromtimestamp(self._given_at):%H:%M}. {self._what_to_do}")


class BusyLine(QWidget):
    """Shows that a search is still running: something moves, the time, and what it is doing right now. And it can be stopped.

    On a slow disk, that can take minutes, and without this line nobody could tell it from a program that hangs. It only appears after a
    moment, because most answers are there at once.
    """

    stopped = pyqtSignal()  # by the user. There won't be an answer, and the page has to say that
    SHOW_AFTER_MS = 400

    def __init__(self, search: LatestSearch, again: Callable[[], None] | None = None):
        """`again`: for a page that searches by itself. After "Stop", its button begins a new search. (Others have a button for that anyway.)"""
        super().__init__()
        self._search, self._again = search, again
        self._since = QElapsedTimer()
        self._step = Step("")
        self._bar = QProgressBar()
        self._bar.setTextVisible(False)
        self._bar.setFixedWidth(120)
        self._text = PathLabel()  # it can be long, and must not make the window wider
        self.button = QPushButton(STOP)
        self.button.clicked.connect(self._stop_or_search_again)
        layout = row_of(self._bar, self._text, self.button, spacing=12)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setStretchFactor(self._text, 1)
        self.setLayout(layout)
        self._clock = QTimer(self)
        self._clock.timeout.connect(self._tick)
        search.began.connect(self._begin)
        search.stepped.connect(self._show_step)
        search.ended.connect(self._end)
        self.hide()

    def text(self) -> str:
        return self._text.text()

    def _begin(self) -> None:
        self._step = Step("")
        self._since.start()
        self._bar.setRange(0, 0)  # a bar that just moves, as long as nobody knows how much there is
        self._bar.show()
        self.button.setText(STOP)
        self.hide()  # it can still say that the last search was stopped
        self._clock.start(self.SHOW_AFTER_MS)

    def _tick(self) -> None:
        self._show_text()
        self.show()
        self._clock.start(1000)

    def _show_step(self, step: Step) -> None:
        self._step = step
        self._bar.setRange(0, step.total)
        self._bar.setValue(min(step.done, step.total))
        self._show_text()

    def _show_text(self) -> None:
        self._text.setText("  ·  ".join(filter(None, [format_duration(self._since.elapsed() / 1000), self._step.describe()])))

    def _end(self) -> None:
        self._clock.stop()
        self.hide()

    def _stop_or_search_again(self) -> None:
        if not self._search.is_running():
            if self._again is not None:
                self._again()
            return
        self._search.drop()
        self.stopped.emit()
        if self._again is not None:
            self._bar.hide()
            self._text.setText("The search was stopped.")
            self.button.setText("Search again")
            self.show()


def set_tone(widget: QWidget, tone: str) -> None:
    """Color a widget by good or bad news (see the style sheet)."""
    widget.setProperty("tone", tone)
    # Qt only applies style rules for a changed property after re-polishing.
    widget.style().unpolish(widget)
    widget.style().polish(widget)


class StatCard(QFrame):
    """A rounded box with a big value and a caption below it."""

    def __init__(self, caption: str):
        super().__init__()
        self.setObjectName("Card")
        self.setMinimumWidth(200)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 12, 18, 12)
        layout.setSpacing(2)
        self._value = QLabel("–")
        self._value.setObjectName("CardValue")
        self._caption = QLabel(caption)
        self._caption.setObjectName("CardCaption")
        layout.addWidget(self._value)
        layout.addWidget(self._caption)

    def set_value(self, text: str) -> None:
        self._value.setText(text)

    def value(self) -> str:
        return self._value.text()


class PathLabel(QLabel):
    """One line of text that is shortened in the middle if there isn't enough space."""

    def __init__(self, text: str = ""):
        super().__init__(text)
        self.setObjectName("Hint")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

    def minimumSizeHint(self) -> QSize:
        return QSize(0, super().minimumSizeHint().height())

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setPen(self.palette().color(self.foregroundRole()))
        shortened = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideMiddle, self.width())
        painter.drawText(self.rect(), int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), shortened)


class TaskCard(QFrame):
    """Shows how far a scan or import is, with a Cancel button; afterwards, its result."""

    cancel_requested = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.setObjectName("Card")
        self._title = QLabel()
        self._title.setObjectName("CardTitle")
        self._percent = QLabel()
        self._percent.setObjectName("CardTitle")
        self._details = hint_label()
        self._current_file = PathLabel()
        self._bar = QProgressBar()
        self._bar.setTextVisible(False)
        self._cancel_button = QPushButton("Cancel")
        self._cancel_button.clicked.connect(self.cancel_requested)
        self._action_button = QPushButton()  # e.g. to look at the problems of a scan
        self._action_button.clicked.connect(lambda: self._action())
        self._action: Callable[[], None] = lambda: None
        self._close_button = QPushButton("Close")
        self._close_button.clicked.connect(self.hide)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(8)
        layout.addLayout(
            row_of(self._title, None, self._percent, self._cancel_button, self._action_button, self._close_button)
        )
        layout.addWidget(self._bar)
        layout.addWidget(self._details)
        layout.addWidget(self._current_file)
        self.hide()

    def set_title(self, title: str) -> None:
        self._title.setText(title)

    def start(self, title: str, can_be_cancelled: bool = True) -> None:
        self._title.setText(title)
        set_tone(self._title, "neutral")
        self._percent.clear()
        self._details.setText("Starting…")
        self._current_file.clear()
        self._bar.setRange(0, 0)  # a bar that just moves, as long as nobody knows how much there is
        self._show_parts(running=True)
        self._cancel_button.setVisible(can_be_cancelled)
        self._cancel_button.setEnabled(True)
        self.show()

    def show_progress(self, progress: ScanProgress) -> None:
        if not self._cancel_button.isEnabled():
            return  # it is stopping already
        fraction = progress.fraction
        self._bar.setRange(0, 0 if fraction is None else PROGRESS_STEPS)
        if fraction is not None:
            self._bar.setValue(int(fraction * PROGRESS_STEPS))
        self._percent.setText("" if fraction is None else f"{int(fraction * 100)}%")
        self._details.setText(f"{progress.step}: {progress.details}")
        self._current_file.setText(progress.current_file or "")

    def show_stopping(self) -> None:
        self._cancel_button.setEnabled(False)
        self._details.setText("Stopping…")
        self._current_file.clear()

    def show_result(
        self,
        title: str,
        details: str,
        tone: str = "neutral",
        action: tuple[str, Callable[[], None]] | None = None,
    ) -> None:
        """`action` is an extra button: its text, and what it does."""
        self._title.setText(title)
        set_tone(self._title, tone)
        self._percent.clear()
        self._details.setText(details)
        self._show_parts(running=False)
        if action is not None:
            text, self._action = action
            self._action_button.setText(text)
            self._action_button.show()
        self.show()

    def text(self) -> str:
        """Everything the card says right now."""
        return f"{self._title.text()}\n{self._details.text()}"

    def _show_parts(self, running: bool) -> None:
        self._bar.setVisible(running)
        self._current_file.setVisible(running)
        self._cancel_button.setVisible(running)
        self._close_button.setVisible(not running)
        self._action_button.hide()
