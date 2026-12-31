"""Message boxes and dialogs used by several pages."""

import shlex
import sqlite3
import sys
from collections.abc import Callable, Sequence
from datetime import date
from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QFileDialog, QMenu, QMessageBox, QVBoxLayout, QWidget

from hashtrail.analysis.locations import Location, PlaceOutside
from hashtrail.catalog.roots import get_root, require_root
from hashtrail.errors import HashtrailError
from hashtrail.export import write_manifest_file
from hashtrail.gui.desktop import file_manager_name, show_in_file_manager
from hashtrail.gui.jobs import ReportProgress
from hashtrail.gui.session import PLEASE_WAIT, Session
from hashtrail.gui.tables import DataTable
from hashtrail.gui.widgets import VerdictLabel, hint_label
from hashtrail.output import Column
from hashtrail.scan.results import DifferentFolder, FolderIsGone, MassRemovalRefused
from hashtrail.steps import StopCheck
from hashtrail.units import plural


def error_text(error: Exception) -> str:
    """What is wrong, without hints that are only meant for the command line."""
    if isinstance(error, HashtrailError):
        return error.message
    if isinstance(error, OSError) and error.strerror:  # e.g. a folder that isn't there, or a full disk
        return f"{error.filename}: {error.strerror}." if error.filename else f"{error.strerror}."
    return str(error)


def show_error(parent: QWidget, error: Exception) -> None:
    QMessageBox.warning(parent, "hashtrail", error_text(error))


def show_busy(parent: QWidget) -> None:
    QMessageBox.information(parent, "hashtrail", PLEASE_WAIT)


def confirm(parent: QWidget, title: str, text: str, button_text: str) -> bool:
    """Ask before doing something big. The button says what will happen, e.g. "Remove"."""
    box = QMessageBox(QMessageBox.Icon.Question, title, text, QMessageBox.StandardButton.Cancel, parent)
    confirm_button = box.addButton(button_text, QMessageBox.ButtonRole.AcceptRole)
    box.setDefaultButton(QMessageBox.StandardButton.Cancel)
    box.exec()
    return box.clickedButton() is confirm_button


def confirm_mass_removal(parent: QWidget, root_name: str, error: MassRemovalRefused) -> bool:
    """Ask whether many missing files are really gone. True means: record them as removed."""
    if isinstance(error, FolderIsGone):
        return confirm(
            parent,
            "The folder doesn't exist anymore",
            f"{error.message}\n\nIf you deleted it, record its files as removed. Otherwise they keep counting as "
            "copies of other files.\n\nIf it is somewhere else now, choose Cancel, then “More → Folder is "
            "somewhere else now…”.",
            "Record as removed",
        )
    if isinstance(error, DifferentFolder):
        return confirm(
            parent,
            "This looks like a different folder",
            f"{error.removal_count:,} of the {error.known_count:,} files of {root_name} are not in this folder.\n\n"
            "If it is a different folder, choose Cancel, and add it again under a name of its own.\n\nIf it really "
            f"is the new place of {root_name}, and these files are gone, record them as removed.",
            "Record as removed",
        )
    return confirm(
        parent,
        "Many files seem to be gone",
        f"{error.removal_count:,} of the {error.known_count:,} files of {root_name} were not found.\n\n"
        "Is the disk or share connected, and the folder complete? If not, choose Cancel: the catalog still has "
        "all of these files.\n\nIf they really are gone, record them as removed.",
        "Record as removed",
    )


# --- places on the disk --------------------------------------------------------------------


def show_on_disk(parent: QWidget, path: Path) -> None:
    """Show a file or folder in the file manager, or say why that isn't possible."""
    if not show_in_file_manager(path):
        QMessageBox.information(
            parent, "hashtrail", f"This is not on this computer right now. Is the disk connected?\n\n{path}"
        )


def show_place(parent: QWidget, session: Session, place: Location) -> None:
    """The same for a place in the catalog. If it is on another machine, say so: here, another file can have the same path."""
    with session.catalog() as db:
        root = None if isinstance(place, PlaceOutside) else get_root(db, place.root_name)
    if root is not None and root.is_remote:
        QMessageBox.information(
            parent, "hashtrail", f"This is not on this computer, but on another machine ({root.host}). Its path there:\n\n{place.disk_path}"
        )
        return
    show_on_disk(parent, place.disk_path)


def add_place_actions(menu: QMenu, parent: QWidget, session: Session, place: Location) -> None:
    """The entries that every menu of a file or folder has."""
    menu.addAction(f"Show in {file_manager_name()}", lambda: show_place(parent, session, place))
    menu.addAction("Copy path", lambda: QApplication.clipboard().setText(str(place.disk_path)))
    menu.addAction("Discarded on purpose…", lambda: session.discarding_wanted.emit(place.label))


# --- lists ---------------------------------------------------------------------------------


class ListDialog(QDialog):
    """A window with a sentence, a table, and advice on what to do."""

    def __init__(
        self,
        parent: QWidget,
        title: str,
        text: str,
        columns: Sequence[Column],
        rows: Sequence[dict],
        advice: str = "",
        tone: str = "neutral",
        places: Sequence[str] = (),  # keys of the columns with places in the catalog, see DataTable
    ):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(title)
        self.resize(820, 460)
        self.table = DataTable(columns, stretch=[column.key for column in columns], places=places)
        self.table.set_rows(rows)
        heading = VerdictLabel()
        heading.show_verdict(text, tone)
        close_button = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close_button.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 18)
        layout.setSpacing(12)
        layout.addWidget(heading)
        layout.addWidget(self.table, stretch=1)
        if advice:
            layout.addWidget(hint_label(advice))
        layout.addWidget(close_button)


# --- scripts -------------------------------------------------------------------------------


def save_script_with_dialog(
    parent: QWidget,
    session: Session,
    name: str,
    save: Callable[[Path], None],
    summary: str,
    line_means: str,
    what_it_does: str,
    what_next: str,
) -> None:
    """Ask where to save a script (see shell_scripts.py), save it there, and tell how to run it.

    name          what its file is called, without the date
    summary       what will happen, in a sentence
    line_means    when to delete a line: "If you ..., delete its line."
    what_it_does  "It asks before it ..."
    what_next     what the user should do after that
    """
    ending = "command" if sys.platform == "darwin" else "sh"  # a Mac runs such a file after a double-click
    downloads = Path.home() / "Downloads"
    folder = downloads if downloads.is_dir() else Path.home()
    chosen, _ = QFileDialog.getSaveFileName(
        parent, "Save the script", str(folder / f"{name}-{date.today()}.{ending}"), "Scripts (*.command *.sh);;All files (*)"
    )
    if not chosen:
        return
    file = Path(chosen)

    def tell_what_to_do(result: None) -> None:
        opens_in_terminal = sys.platform == "darwin" and file.suffix == ".command"
        how = "Double-click it, and it opens in the Terminal."
        if not opens_in_terminal:
            how = f"Run it in a terminal: sh {shlex.quote(str(file))}"
        if confirm(
            parent,
            "The script is saved",
            f"{summary}\n\n1.  Look through {file.name} in a text editor. If you {line_means}, delete its line.\n\n"
            f"2.  {how}\nIt asks before it {what_it_does}.\n\n3.  {what_next}",
            f"Show in {file_manager_name()}",
        ):
            show_on_disk(parent, file)

    session.run_in_background(
        lambda db, report_progress, should_stop: save(file),
        on_success=tell_what_to_do,
        on_failure=lambda error: show_error(parent, error),
    )


# --- export --------------------------------------------------------------------------------


def export_with_dialog(parent: QWidget, session: Session, root_name: str, after_scan: int | None = None) -> None:
    """Ask where to save, then write the root's files as a list of hashes: now, or right after `after_scan`."""
    suggested_name = f"{root_name}.sha256" if after_scan is None else f"{root_name}-scan-{after_scan}.sha256"
    chosen, _ = QFileDialog.getSaveFileName(
        parent,
        "Export a list of hashes",
        str(Path.home() / suggested_name),
        "Lists of hashes (*.sha256 *.lst *.txt);;All files (*)",
    )
    if not chosen:
        return
    output_path = Path(chosen)

    def work(db: sqlite3.Connection, report_progress: ReportProgress, should_stop: StopCheck) -> int:  # runs in the background
        return write_manifest_file(db, require_root(db, root_name), output_path, after_scan=after_scan)

    session.run_in_background(
        work,
        on_success=lambda count: QMessageBox.information(
            parent, "Export finished", f"{plural(count, 'file')} written to {output_path}."
        ),
        on_failure=lambda error: show_error(parent, error),
    )
