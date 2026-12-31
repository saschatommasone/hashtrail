"""Page "Import": bring in lists of hashes (sha256sum manifests), e.g. made by an earlier tool."""

import sqlite3
from collections.abc import Sequence
from pathlib import Path

import structlog
from PyQt6.QtGui import QDragEnterEvent, QDropEvent
from PyQt6.QtWidgets import QFileDialog, QFormLayout, QFrame, QLabel, QLineEdit, QListWidget, QPushButton, QVBoxLayout, QWidget

from hashtrail.catalog.roots import get_root, list_roots
from hashtrail.gui.dialogs import confirm_mass_removal, error_text
from hashtrail.gui.jobs import BackgroundJob, ReportProgress
from hashtrail.gui.session import PLEASE_WAIT, Session
from hashtrail.gui.widgets import Choice, TaskCard, dropped_paths, hint_label, page_layout, primary_button, row_of
from hashtrail.importing.manifest import import_manifests
from hashtrail.scan.results import MassRemovalRefused, ScanCancelled, ScanResult
from hashtrail.steps import StopCheck
from hashtrail.units import plural

log = structlog.get_logger(__name__)


class ImportPage(QWidget):
    """The page for bringing in lists of hashes that another tool made."""

    def __init__(self, session: Session):
        super().__init__()
        self.session = session
        self._import_job: BackgroundJob | None = None
        self.setAcceptDrops(True)

        layout = page_layout(
            self,
            "Import",
            "Bring in lists of hashes made with sha256sum, e.g. by an earlier tool. They show what existed when, but "
            "don't count as backups: the files may be gone by now.",
        )
        card = QFrame()
        card.setObjectName("Card")
        form = QFormLayout(card)
        form.setContentsMargins(20, 18, 20, 18)
        form.setVerticalSpacing(12)
        form.setHorizontalSpacing(16)

        self.file_list = QListWidget()
        self.file_list.setObjectName("FileList")
        self.file_list.setMinimumHeight(140)
        self.file_list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        add_files_button = QPushButton("Add files…")
        remove_button = QPushButton("Remove")
        file_buttons = QVBoxLayout()
        file_buttons.addWidget(add_files_button)
        file_buttons.addWidget(remove_button)
        file_buttons.addStretch()
        files_row = row_of(self.file_list)
        files_row.addLayout(file_buttons)
        form.addRow("Lists", files_row)
        form.addRow(
            "", hint_label("Drag them here, too. Import all lists of a root in one go: each one becomes a scan, by its date.")
        )

        self.root_choice = Choice()
        self.root_choice.setEditable(True)  # an existing root, or the name of a new one
        self.root_choice.lineEdit().setPlaceholderText("Choose a root, or type a new name, e.g. qnap")
        form.addRow("Root", self.root_choice)

        self.prefix = QLineEdit()
        self.prefix.setPlaceholderText("e.g. /share")
        form.addRow("Its folder", self.prefix)
        form.addRow(
            "",
            hint_label(
                "How the paths in the lists begin: with /share, the file /share/Photos/a.jpg becomes Photos/a.jpg. "
                "Only a new root needs this."
            ),
        )
        self.problem_label = QLabel()
        self.problem_label.setObjectName("Hint")
        self.import_button = primary_button("Import")
        form.addRow(row_of(None, self.problem_label, self.import_button))
        layout.addWidget(card)

        self.progress = TaskCard()
        layout.addWidget(self.progress)
        layout.addStretch()

        add_files_button.clicked.connect(self.choose_files)
        remove_button.clicked.connect(self.remove_selected_files)
        self.root_choice.editTextChanged.connect(self._update_form)
        self.prefix.textChanged.connect(self._update_form)
        self.import_button.clicked.connect(lambda: self.start_import())
        self.progress.cancel_requested.connect(self._cancel_import)
        session.catalog_changed.connect(self.refresh)
        session.collecting_changed.connect(self._update_form)
        self.refresh()

    def refresh(self) -> None:
        """Offer the existing roots, without losing what the user typed."""
        typed = self.root_choice.currentText()
        with self.session.catalog() as db:
            self.root_choice.set_items([(root.name, root.name) for root in list_roots(db)])
        self.root_choice.setCurrentText(typed)
        self._update_form()

    # --- the lists ---------------------------------------------------------------------------

    def choose_files(self) -> None:
        chosen, _ = QFileDialog.getOpenFileNames(
            self, "Choose lists of hashes", "", "Lists of hashes (*.lst *.sha256 *.txt);;All files (*)"
        )
        self.add_files(chosen)

    def add_files(self, paths: Sequence[str]) -> None:
        known = {str(path) for path in self._chosen_files()}
        self.file_list.addItems([path for path in paths if path not in known])
        self._update_form()

    def remove_selected_files(self) -> None:
        for item in self.file_list.selectedItems():
            self.file_list.takeItem(self.file_list.row(item))
        self._update_form()

    # Files dropped here are lists to import. Folders are left to the window, which scans them.

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if any(path.is_file() for path in dropped_paths(event)):
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        self.add_files([str(path) for path in dropped_paths(event) if path.is_file()])

    def _chosen_files(self) -> list[Path]:
        return [Path(self.file_list.item(row).text()) for row in range(self.file_list.count())]

    # --- what is still missing ---------------------------------------------------------------

    def _update_form(self) -> None:
        """Only offer to import when everything is filled in; until then, say what is missing."""
        problem = self._what_is_missing()
        self.problem_label.setText(problem)
        self.import_button.setEnabled(not problem)

    def _what_is_missing(self) -> str:
        if self.session.is_collecting():
            return PLEASE_WAIT
        if self.file_list.count() == 0:
            return "Add at least one list."
        root_name = self._root_name()
        if not root_name:
            return "Choose a root, or type a name for a new one."
        with self.session.catalog() as db:
            is_new = get_root(db, root_name) is None
        if is_new and not self._prefix():
            return f"{root_name} is a new root: say how the paths in the lists begin."
        return ""

    def _root_name(self) -> str:
        return self.root_choice.currentText().strip()

    def _prefix(self) -> str | None:
        return self.prefix.text().strip() or None

    # --- running the import ------------------------------------------------------------------

    def start_import(self, allow_mass_removal: bool = False) -> None:
        """Import the chosen lists, in the background."""
        paths, root_name, prefix = self._chosen_files(), self._root_name(), self._prefix()

        def work(db: sqlite3.Connection, report_progress: ReportProgress, should_stop: StopCheck) -> list[ScanResult]:  # runs in the background
            return import_manifests(
                db,
                root_name,
                paths,
                prefix,
                allow_mass_removal=allow_mass_removal,
                on_progress=report_progress,
                should_stop=should_stop,
            )

        self.progress.start(f"Importing {plural(len(paths), 'list')} into {root_name}")
        self._import_job = self.session.run_in_background(
            work,
            on_success=self._import_finished,
            on_failure=lambda error: self._import_failed(root_name, error),
            on_progress=self.progress.show_progress,
            collects=True,
        )

    def _cancel_import(self) -> None:
        if self._import_job is not None:
            self._import_job.request_stop()
            self.progress.show_stopping()

    def _import_finished(self, results: list[ScanResult]) -> None:
        self._import_job = None
        lines = []
        for result in results:
            name = Path(result.source).name
            lines += [f"{name}: {result.stats.describe()}", *(f"{name}: {note}" for note in result.notes)]
        self.progress.show_result(f"{plural(len(results), 'list')} imported into {results[0].root_name}", "\n".join(lines))
        self.file_list.clear()
        self.session.catalog_changed.emit()

    def _import_failed(self, root_name: str, error: Exception) -> None:
        self._import_job = None
        self.session.catalog_changed.emit()  # lists imported before the error are kept
        if isinstance(error, ScanCancelled):
            self.progress.show_result("Import cancelled", "Lists that were imported before stay in the catalog.")
            return
        log.info("import.failed", root=root_name, error=error_text(error))
        self.progress.show_result("The import stopped", error_text(error), "bad")
        if isinstance(error, MassRemovalRefused) and confirm_mass_removal(self, root_name, error):
            self.start_import(allow_mass_removal=True)
