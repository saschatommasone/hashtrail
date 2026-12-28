"""The dialog about the backups of the catalog and the log: which there are, where they are, and making one now."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtGui import QShowEvent
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFileDialog,
    QHeaderView,
    QMenu,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from hashtrail.backups import (
    KEEP_MONTHS,
    KEEP_NEWEST,
    Backup,
    BackupOverview,
    back_up,
    choose_folder,
    look_at_backups,
    switch,
)
from hashtrail.errors import HashtrailError
from hashtrail.gui.automatic_backups import AutomaticBackups
from hashtrail.gui.desktop import file_manager_name
from hashtrail.gui.dialogs import confirm, error_text, show_busy, show_error, show_on_disk
from hashtrail.gui.session import LatestSearch, Session
from hashtrail.gui.tables import DataTable
from hashtrail.gui.widgets import PathLabel, hint_label, primary_button, row_of, set_tone
from hashtrail.output import Column
from hashtrail.restoring import Restored, restore
from hashtrail.timestamps import format_local, to_utc_text
from hashtrail.units import format_size

ON_SAME_DISK = (
    "They are on the same disk as the catalog, so they don't help if it breaks. Better choose a folder on another disk. "
    "hashtrail makes a subfolder in it."
)


def _name_of(backup: Backup, folder: Path) -> str:
    """If it isn't in the folder that is used now, that one is shown, too: then it is from a former catalog."""
    return backup.folder.name if backup.folder.parent == folder else f"{backup.folder.parent.name}/{backup.folder.name}"


class BackupsDialog(QDialog):
    """Belongs to the window, and is only hidden when it is closed: an answer can still be on its way."""

    catalog_wanted = pyqtSignal(Path)  # the user wants to look at this backup

    def __init__(self, parent: QWidget, session: Session, automatic_backups: AutomaticBackups):
        super().__init__(parent)
        self.session = session
        self._automatic_backups = automatic_backups
        self._looking = LatestSearch(session)
        self._folder: Path | None = None
        self.setWindowTitle("Backups of the catalog and the log")
        self.resize(760, 520)

        self.is_on = QCheckBox("Make a backup once a day, if something was scanned or imported since the last one")
        self.is_on.clicked.connect(self._switch)
        self.summary = hint_label("Looking…")
        self.problem = hint_label()
        set_tone(self.problem, "bad")
        self.folder_label = PathLabel()
        self.folder_button = QPushButton("Choose another folder…")
        self.folder_button.clicked.connect(self._choose_folder)
        self.show_button = QPushButton(f"Show in {file_manager_name()}")
        self.show_button.clicked.connect(lambda: show_on_disk(self, self._folder))
        self.show_button.setEnabled(False)  # until the folder is known
        folder_row = row_of(self.folder_label, self.show_button, self.folder_button)
        folder_row.setStretchFactor(self.folder_label, 1)
        self.table = DataTable(
            [
                Column("made_at", "Backup of", lambda moment: format_local(moment, with_seconds=True)),
                Column("size", "Size", format_size, align_right=True),
                Column("name", "Folder"),
            ],
            stretch=["name"],
        )
        self.table.set_row_menu(self._add_backup_actions)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.restore_button = QPushButton("Go back to it…")
        self.restore_button.setToolTip("Let the catalog be again as it was when the selected backup was made.")
        self.restore_button.clicked.connect(lambda: self._restore(self.table.selected_key()))
        self.table.itemSelectionChanged.connect(self._update_restore_button)
        self.now_button = primary_button("Make a backup now")
        self.now_button.clicked.connect(self._back_up_now)
        close_button = QPushButton("Close")
        close_button.clicked.connect(self.close)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 18)
        layout.setSpacing(12)
        layout.addWidget(self.is_on)
        layout.addWidget(self.summary)
        layout.addWidget(self.problem)
        layout.addLayout(folder_row)
        layout.addWidget(self.table, stretch=1)
        layout.addWidget(
            hint_label(
                f"hashtrail keeps the {KEEP_NEWEST} newest ones, and the last one of each of the last {KEEP_MONTHS} months. An "
                "older one is only deleted if a newer one has everything that is in it: every scan, and the whole log."
            )
        )
        layout.addLayout(row_of(self.restore_button, None, close_button, self.now_button))
        self._is_busy = False
        self._update_restore_button()
        automatic_backups.changed.connect(self._refresh_if_visible)

    # --- what is shown -----------------------------------------------------------------------

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self.refresh()

    def _refresh_if_visible(self) -> None:
        if self.isVisible():
            self.refresh()

    def refresh(self) -> None:
        self._looking.start(
            lambda db, report_progress, should_stop: look_at_backups(db),  # in the background: a NAS can take long
            self._show,
            on_failure=lambda error: self.summary.setText(error_text(error)),
        )

    def _show(self, overview: BackupOverview) -> None:
        self._folder = overview.folder
        self.is_on.setChecked(overview.is_on)
        self.summary.setText(f"{overview.what} {ON_SAME_DISK}" if overview.is_on_same_disk else overview.what)
        self.problem.setText(overview.problem)
        self.problem.setVisible(bool(overview.problem))
        self.folder_label.setText(str(overview.folder))
        self.show_button.setEnabled(True)
        self.table.set_empty_text("" if overview.problem else "There is no backup yet.")
        rows = [
            {"made_at": to_utc_text(backup.made_at), "size": backup.size, "name": _name_of(backup, overview.folder)}
            for backup in overview.backups
        ]
        self.table.set_rows(rows, keys=overview.backups)

    def _add_backup_actions(self, menu: QMenu, backup: Backup) -> None:
        menu.addAction(f"Show in {file_manager_name()}", lambda: show_on_disk(self, backup.folder))
        menu.addAction("Open it to look at it", lambda: self._open(backup))
        menu.addSeparator()
        menu.addAction("Go back to it…", lambda: self._restore(backup)).setEnabled(not self._is_busy)

    def _open(self, backup: Backup) -> None:
        self.close()
        self.catalog_wanted.emit(backup.catalog)

    # --- changing something ------------------------------------------------------------------

    def _switch(self) -> None:
        try:
            switch(self.session.catalog_path, self.is_on.isChecked())
        except HashtrailError as error:
            show_error(self, error)
        self._automatic_backups.changed.emit()
        self._automatic_backups.look()

    def _choose_folder(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Where shall the backups be?")
        if chosen:
            self._carry_out(lambda db: choose_folder(db, Path(chosen)))

    def _back_up_now(self) -> None:
        self._carry_out(back_up)

    def _restore(self, backup: Backup) -> None:
        """Let the catalog be again as it was. (See restoring.py: what is in it now is saved first.)"""
        moment = f"{backup.made_at:%Y-%m-%d %H:%M}"
        if self.session.is_collecting():
            show_busy(self)
            return
        if not confirm(
            self,
            "Go back to this backup?",
            f"The catalog will be again as it was on {moment}. What was scanned, imported, renamed or removed since then isn't in "
            "it anymore.\n\nThe catalog as it is now is saved before, so you can come back to it in the same way. Your files are "
            "not touched. Scan again after that: then the catalog knows how they are now.",
            "Go back",
        ):
            return
        if self.session.is_collecting():  # an automatic scan can have begun while the question was on the screen
            show_busy(self)
            return
        catalog = self.session.catalog_path

        def finish(restored: Restored) -> None:
            self.session.catalog_changed.emit()
            saved = f" What was in it before is saved as {restored.saved_as}." if restored.saved_as else ""
            QMessageBox.information(self, "hashtrail", f"The catalog is as it was on {moment}.{saved}")

        self._carry_out(lambda db: restore(catalog, backup), "Going back to the backup…", finish, collects=True)

    def _carry_out(
        self,
        action: Callable,
        what: str = "Making a backup…",
        on_success: Callable[[Any], None] = lambda result: None,
        collects: bool = False,
    ) -> None:
        """Do something with the backups in the background. Meanwhile, nothing else can be chosen here."""
        self._enable_buttons(False)
        self.problem.hide()
        self.summary.setText(what)

        def finish(show_result: Callable[[], None]) -> None:
            self._enable_buttons(True)
            show_result()
            self._automatic_backups.changed.emit()

        self.session.run_in_background(
            lambda db, report_progress, should_stop: action(db),
            on_success=lambda result: finish(lambda: on_success(result)),
            on_failure=lambda error: finish(lambda: show_error(self, error)),
            collects=collects,
        )

    def _enable_buttons(self, are_enabled: bool) -> None:
        self._is_busy = not are_enabled
        for button in (self.now_button, self.folder_button, self.is_on):
            button.setEnabled(are_enabled)
        self._update_restore_button()

    def _update_restore_button(self) -> None:
        self.restore_button.setEnabled(not self._is_busy and self.table.selected_key() is not None)
