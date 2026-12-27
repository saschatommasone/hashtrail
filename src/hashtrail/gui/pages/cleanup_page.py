"""Page "Clean up": which files of a folder could go, because a copy of them stays somewhere else, and a script for them.

It does the same as the command `hashtrail cleanup`. Nothing is deleted here: see cleanup_script.py.
"""

import shlex
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from PyQt6.QtWidgets import QCheckBox, QFileDialog, QLabel, QLineEdit, QMenu, QPushButton, QWidget

from hashtrail.analysis.cleanup import CleanupPlan, SuperfluousFile, plan_cleanup
from hashtrail.cleanup_script import save_script
from hashtrail.gui.desktop import file_manager_name
from hashtrail.gui.dialogs import confirm, error_text, show_error, show_on_disk
from hashtrail.gui.session import LatestSearch, Session
from hashtrail.gui.tables import DataTable
from hashtrail.gui.widgets import Choice, VerdictLabel, dropped_paths, hint_label, page_layout, primary_button, row_of
from hashtrail.output import Column
from hashtrail.paths import location, split
from hashtrail.scan.targets import resolve_location
from hashtrail.units import format_size, plural

SIZE_CHOICES = [
    ("any size", 1),
    ("over 100 KB", 100_000),
    ("over 1 MB", 1_000_000),
    ("over 10 MB", 10_000_000),
    ("over 100 MB", 100_000_000),
]
MAX_ROWS = 2000  # more files than this are in the script, but not in the list
OUTDATED = "The catalog has changed since. Please look again."


class CleanupPage(QWidget):
    """The page that makes a list of files that could go, and a script from it."""

    def __init__(self, session: Session):
        super().__init__()
        self.session = session
        self._search = LatestSearch(session)
        self._plan: CleanupPlan | None = None  # what the page shows
        self.setAcceptDrops(True)

        layout = page_layout(
            self,
            "Clean up",
            "Which files of a folder could go, because a copy of them stays somewhere else? hashtrail deletes nothing: it "
            "writes a script that you can look through and run yourself. The script compares each file with its copy once "
            "more, and then moves it to the Trash.",
        )
        self.folder = QLineEdit()
        self.folder.setPlaceholderText("The folder to clean up: choose it, drag it here, or type e.g. usb:old")
        self.keep = QLineEdit()
        self.keep.setPlaceholderText("anywhere else")
        for field, words in ((self.folder, "Clean up"), (self.keep, "if there is a copy")):
            field.setClearButtonEnabled(True)
            field.returnPressed.connect(self.look)
            choose_button = QPushButton("Choose folder…")
            choose_button.clicked.connect(lambda checked, field=field: self._choose_folder(field))
            label = QLabel(words)
            label.setMinimumWidth(110)
            row = row_of(label, field, choose_button)
            row.setStretchFactor(field, 1)
            layout.addLayout(row)
        self.keep.setToolTip("Only copies in this folder count then, and nothing in it is touched.")
        self.min_size = Choice(SIZE_CHOICES)
        self.also_inside = QCheckBox("also files whose copies are all in this folder: the one with the shortest path stays")
        self.look_button = primary_button("Look for files")
        self.look_button.clicked.connect(self.look)
        size_label = QLabel("Files of")
        size_label.setMinimumWidth(110)
        layout.addLayout(row_of(size_label, self.min_size, self.also_inside, None, self.look_button))

        self.verdict = VerdictLabel()
        self.remarks = hint_label()
        self.table = DataTable(
            [
                Column("location", "Could go"),
                Column("size", "Size", format_size, align_right=True),
                Column("stays", "The copy that stays"),
            ],
            stretch=["location", "stays"],
        )
        self.table.set_row_menu(self._add_file_actions)
        self.table.doubleClicked.connect(lambda: show_on_disk(self, self.table.selected_key().file_on_disk))
        self.save_button = QPushButton("Save the script…")
        self.save_button.clicked.connect(self.save)
        self.save_hint = hint_label()
        layout.addWidget(self.verdict)
        layout.addWidget(self.remarks)
        layout.addWidget(self.table, stretch=1)
        footer = row_of(self.save_hint, self.save_button)
        footer.setStretchFactor(self.save_hint, 1)
        layout.addLayout(footer)
        self._show_message("")
        session.catalog_changed.connect(self._drop_old_answer)

    # --- looking for files -------------------------------------------------------------------

    def look_up(self, folder: str, keep: str = "") -> None:
        """Show what could go from this folder, if there is a copy in the other one (both are paths, or ROOT:PATH)."""
        self.folder.setText(folder)
        self.keep.setText(keep)
        self.look()

    def look(self) -> None:
        # As it is, with spaces at the end: "Old " and "Old" can be two folders.
        folder_text, keep_text = self.folder.text(), self.keep.text()
        if not folder_text.strip():
            return
        options = {"also_inside": self.also_inside.isChecked(), "min_size": self.min_size.value()}

        def work(db, report_progress, should_stop) -> CleanupPlan:  # runs in the background
            root, folder = resolve_location(db, folder_text)
            keep = [resolve_location(db, keep_text)] if keep_text.strip() else []
            return plan_cleanup(db, root, folder, keep, **options, should_stop=should_stop)

        self._show_message("Looking at the files…")
        self._search.start(work, self._show_plan, on_failure=lambda error: self._show_message(error_text(error), "bad"))

    def _drop_old_answer(self) -> None:
        """Files can be gone by now. The script would notice that, but the list would be wrong."""
        self._search.drop()
        if self.verdict.text():
            self._show_message(OUTDATED)

    def _show_message(self, text: str, tone: str = "neutral") -> None:
        self._plan = None
        self.verdict.show_verdict(text, tone)
        self._show_details([], [])

    def _show_plan(self, plan: CleanupPlan) -> None:
        self._plan = plan
        self.verdict.show_verdict(plan.verdict, "good" if plan.files else "neutral")
        remarks = plan.remarks
        if len(plan.files) > MAX_ROWS:
            remarks.append(f"The first {MAX_ROWS:,} files are listed. The script has all of them.")
        self._show_details(remarks, plan.files[:MAX_ROWS])

    def _show_details(self, remarks: Sequence[str], files: Sequence[SuperfluousFile]) -> None:
        self.remarks.setText("\n".join(f"•  {remark}" for remark in remarks))
        self.remarks.setVisible(bool(remarks))
        rows = [{"location": file.file.label, "size": file.size, "stays": file.stays.label} for file in files]
        self.table.set_rows(rows, keys=files)
        self.save_button.setEnabled(bool(files))
        self.save_hint.setText("To keep a file, right-click it." if files else "")

    def _choose_folder(self, field: QLineEdit) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Choose a folder")
        if chosen:
            field.setText(chosen)
            self.look()

    # --- single files ------------------------------------------------------------------------

    def _add_file_actions(self, menu: QMenu, file: SuperfluousFile) -> None:
        menu.addAction(f"Show in {file_manager_name()}", lambda: show_on_disk(self, file.file_on_disk))
        menu.addAction(f"Show the copy in {file_manager_name()}", lambda: show_on_disk(self, file.stays_on_disk))
        menu.addSeparator()
        menu.addAction("Keep this file", lambda: self._keep([file]))
        folder, _ = split(file.file.path)
        neighbours = [other for other in self._plan.files if split(other.file.path)[0] == folder]
        if len(neighbours) > 1:
            where = location(file.file.root_name, folder)
            menu.addAction(f"Keep all {len(neighbours):,} files in {where}", lambda: self._keep(neighbours))

    def _keep(self, files: Sequence[SuperfluousFile]) -> None:
        self._show_plan(self._plan.without(files))

    # --- the script --------------------------------------------------------------------------

    def save(self) -> None:
        """Ask where to save the script, and tell how to run it."""
        plan = self._plan
        ending = "command" if sys.platform == "darwin" else "sh"  # a Mac runs such a file after a double-click
        downloads = Path.home() / "Downloads"
        folder = downloads if downloads.is_dir() else Path.home()
        chosen, _ = QFileDialog.getSaveFileName(
            self,
            "Save the script",
            str(folder / f"hashtrail-cleanup-{date.today()}.{ending}"),
            "Scripts (*.command *.sh);;All files (*)",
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
                self,
                "The script is saved",
                f"{plural(len(plan.files), 'file')} ({format_size(plan.total_bytes)}) could go with {file.name}.\n\n"
                "1.  Look through it in a text editor. If you want to keep a file, delete its line.\n\n"
                f"2.  {how}\nIt asks before it moves anything to the Trash.\n\n"
                f"3.  Scan {plan.folder.root_name} again, so that hashtrail knows about it.",
                f"Show in {file_manager_name()}",
            ):
                show_on_disk(self, file)

        self.session.run_in_background(
            lambda db, report_progress, should_stop: save_script(plan, file),
            on_success=tell_what_to_do,
            on_failure=lambda error: show_error(self, error),
        )

    # Folders dropped here are cleaned up. Anything else is left to the window (see MainWindow.receive).

    def dragEnterEvent(self, event) -> None:
        if any(path.is_dir() for path in dropped_paths(event)):
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        self.look_up(str(next(path for path in dropped_paths(event) if path.is_dir())), self.keep.text())
