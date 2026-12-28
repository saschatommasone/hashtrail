"""Starting the GUI: `hashtrail gui`, or the `hashtrail-gui` program."""

import signal
import sqlite3
import sys
from pathlib import Path

import structlog
from PyQt6.QtCore import QSettings, QTimer
from PyQt6.QtWidgets import QApplication, QMessageBox, QWidget

from hashtrail.backups import Backup, find_backups
from hashtrail.catalog.database import open_catalog
from hashtrail.errors import HashtrailError
from hashtrail.gui.dialogs import error_text
from hashtrail.gui.main_window import MainWindow
from hashtrail.gui.requests import Request, hand_over
from hashtrail.gui.style import follow_system_style
from hashtrail.restoring import restore
from hashtrail.settings import default_catalog_path, follow_link

log = structlog.get_logger(__name__)


def main(catalog_path: Path | None = None, request: Request | None = None) -> int:
    """Open the main window and run until it is closed. Returns the exit code.

    A `request` is done by a window that is open already, if there is one.
    """
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("hashtrail")
    follow_system_style(app)
    sys.excepthook = _show_unexpected_error

    catalog_path = follow_link(catalog_path or default_catalog_path())
    if request is not None and hand_over(catalog_path, request):
        return 0
    if not _prepare_catalog(catalog_path):
        return 1

    window = MainWindow(catalog_path, QSettings("hashtrail", "hashtrail"))
    window.show()
    _close_on_ctrl_c(window)
    if request is not None:
        QTimer.singleShot(0, lambda: window.carry_out(request))  # when the window is there
    return app.exec()


def _prepare_catalog(catalog: Path) -> bool:
    """Look whether the catalog can be opened. If it is damaged or gone, but has backups, offer to go back to one. False: quit."""
    is_empty = _is_empty(catalog)  # SQLite would take that for a new one, without a word
    if is_empty or not catalog.exists():
        backups = find_backups(catalog)
        if backups:
            what = f"The catalog {catalog} is empty" if is_empty else f"There is no catalog at {catalog} anymore"
            text = f"{what}, but there are backups of it."
            answer = _ask_about_backup(text, backups[0], other_choice="Begin a new catalog")
            return answer is not None and (answer == "other" or _go_back(catalog, backups[0]))
    try:
        open_catalog(catalog).close()  # fail early, with a clear message
    except (HashtrailError, OSError, sqlite3.Error) as error:
        text, backups = f"The catalog {catalog} can't be opened:\n{error}", find_backups(catalog)
        if backups:
            return _ask_about_backup(text, backups[0]) == "back" and _go_back(catalog, backups[0])
        QMessageBox.critical(None, "hashtrail", text)
        return False
    return True


def _is_empty(catalog: Path) -> bool:
    """True if there is nothing in the file, e.g. after the disk was full. Not if the content is still in SQLite's second file."""
    latest_changes = catalog.with_name(f"{catalog.name}-wal")
    has_changes = latest_changes.exists() and latest_changes.stat().st_size > 0
    return catalog.exists() and catalog.stat().st_size == 0 and not has_changes


def _ask_about_backup(text: str, backup: Backup, other_choice: str = "") -> str | None:
    """Returns "back" for going back to it, "other" for the other choice, if there is one, and None for quitting."""
    box = QMessageBox(QMessageBox.Icon.Warning, "hashtrail", f"{text}\n\nThe newest one is from {backup.made_at:%Y-%m-%d %H:%M}.")
    back_button = box.addButton("Go back to it", QMessageBox.ButtonRole.AcceptRole)
    other_button = box.addButton(other_choice, QMessageBox.ButtonRole.ActionRole) if other_choice else None
    box.addButton("Quit", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(back_button)
    box.exec()
    if box.clickedButton() is back_button:
        return "back"
    return "other" if other_button is not None and box.clickedButton() is other_button else None


def _go_back(catalog: Path, backup: Backup) -> bool:
    try:
        restored = restore(catalog, backup)
    except HashtrailError as error:
        QMessageBox.critical(None, "hashtrail", error.message)
        return False
    if restored.saved_as is not None:
        QMessageBox.information(None, "hashtrail", f"What was left of the catalog is saved as {restored.saved_as}.")
    return True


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
