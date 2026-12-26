"""The activity panel: shows the log events of this session, as the terminal would."""

import logging
from collections import deque

from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtWidgets import QPlainTextEdit

MAX_LINES = 2000  # older lines are dropped


class _LinesSignal(QObject):
    """Tells the window that there are new lines. (A log handler can't have signals itself.)"""

    lines_waiting = pyqtSignal()


class GuiLogHandler(logging.Handler):
    """A logging handler that keeps the formatted lines until the GUI takes them.

    Log events also come from background threads, and sometimes thousands within a second. So the GUI doesn't
    get each line on its own, which would keep it busy, but is only told that there are lines to take. The Qt
    signal delivers that safely to the GUI thread.
    """

    def __init__(self):
        super().__init__(level=logging.INFO)
        self.signal = _LinesSignal()
        self._lines: deque[str] = deque(maxlen=MAX_LINES)

    def emit(self, record: logging.LogRecord) -> None:  # called while the handler is locked
        try:
            line = self.format(record)
        except Exception:
            self.handleError(record)
            return
        self._lines.append(line)
        if len(self._lines) == 1:
            self.signal.lines_waiting.emit()

    def take_lines(self) -> list[str]:
        """The lines since the last time, or only the newest of them if there were too many."""
        self.acquire()
        try:
            lines = list(self._lines)
            self._lines.clear()
        finally:
            self.release()
        return lines


class ActivityLog(QPlainTextEdit):
    """Read-only text showing the lines of a GuiLogHandler, the newest at the bottom."""

    def __init__(self, handler: GuiLogHandler):
        super().__init__()
        self.setObjectName("ActivityLog")
        self.setReadOnly(True)
        self.setMaximumBlockCount(MAX_LINES)
        self._handler = handler
        handler.signal.lines_waiting.connect(self._show_new_lines)

    def _show_new_lines(self) -> None:
        lines = self._handler.take_lines()
        if lines:
            self.appendPlainText("\n".join(lines))
