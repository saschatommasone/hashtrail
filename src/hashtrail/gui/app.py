"""Starting the GUI: `hashtrail gui`, or the `hashtrail-gui` program."""

import signal
import sqlite3
import sys
from pathlib import Path

import structlog
from PyQt6.QtCore import QSettings, QTimer
from PyQt6.QtWidgets import QApplication, QMessageBox, QWidget

from hashtrail.catalog.database import open_catalog
from hashtrail.errors import HashtrailError
from hashtrail.gui.dialogs import error_text
from hashtrail.gui.main_window import MainWindow
from hashtrail.gui.style import follow_system_style
from hashtrail.settings import default_catalog_path

log = structlog.get_logger(__name__)


def main(catalog_path: Path | None = None) -> int:
    """Open the main window and run until it is closed. Returns the exit code."""
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("hashtrail")
    follow_system_style(app)
    sys.excepthook = _show_unexpected_error

    catalog_path = catalog_path or default_catalog_path()
    try:
        open_catalog(catalog_path).close()  # fail early, with a clear message
    except (HashtrailError, OSError, sqlite3.Error) as error:
        QMessageBox.critical(None, "hashtrail", f"The catalog {catalog_path} can't be opened:\n{error}")
        return 1

    window = MainWindow(catalog_path, QSettings("hashtrail", "hashtrail"))
    window.show()
    _close_on_ctrl_c(window)
    return app.exec()


def _close_on_ctrl_c(window: QWidget) -> None:
    """Ctrl-C in the terminal closes the window, like a click on its close button."""
    signal.signal(signal.SIGINT, lambda *arguments: window.close())
    timer = QTimer(window)  # Python only notices Ctrl-C while it runs some code, so let it do that regularly
    timer.timeout.connect(lambda: None)
    timer.start(200)


def _show_unexpected_error(exception_type, exception, traceback) -> None:
    """Log and show a bug instead of crashing: without this hook, PyQt ends the program."""
    if isinstance(exception, HashtrailError):  # it explains itself, e.g. that a root was removed on the command line
        QMessageBox.warning(None, "hashtrail", error_text(exception))
        return
    log.error("gui.unexpected_error", exc_info=(exception_type, exception, traceback))
    QMessageBox.critical(None, "hashtrail: unexpected error", f"{exception_type.__name__}: {exception}")
