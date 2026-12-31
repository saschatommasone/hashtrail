"""The dialog about what has to be copied before a folder can go (see analysis/copying.py), and saving a script for that."""

import sqlite3
from collections.abc import Collection

from PyQt6.QtWidgets import QDialog, QFileDialog, QMenu, QPushButton, QVBoxLayout, QWidget

from hashtrail.analysis.copying import CopyPlan, FileToCopy, folder_for_copies, plan_copying
from hashtrail.analysis.outside import read_outside_folder
from hashtrail.copy_script import save_script, what_next
from hashtrail.gui.dialogs import add_place_actions, error_text, save_script_with_dialog
from hashtrail.gui.jobs import ReportProgress
from hashtrail.gui.session import LatestSearch, Session
from hashtrail.gui.tables import DataTable
from hashtrail.gui.widgets import STOPPED, BusyLine, PathLabel, VerdictLabel, hint_label, primary_button, row_of
from hashtrail.output import Column
from hashtrail.scan.targets import folder_outside, resolve_location
from hashtrail.steps import StopCheck
from hashtrail.units import format_size, plural

MAX_ROWS = 2000  # more files than this are in the script, but not in the list
NO_TARGET = "Where shall the copies go? Choose a folder on another disk, e.g. the one with the other copies."


class CopyDialog(QDialog):
    """Belongs to the window, and is only hidden when it is closed: an answer can still be on its way."""

    def __init__(self, parent: QWidget, session: Session):
        super().__init__(parent)
        self.session = session
        self._search = LatestSearch(session)
        self._folder = self._copy_root = ""
        self._without_roots: Collection[str] = ()  # copies in these don't count
        self._target = ""  # a path, or ROOT:PATH
        self._plan: CopyPlan | None = None
        self.setWindowTitle("Copy what exists nowhere else")
        self.resize(860, 520)

        self.verdict = VerdictLabel()
        self.remarks = hint_label()
        self.target_label = PathLabel()
        self.target_button = QPushButton("Choose folder…")
        self.target_button.clicked.connect(self.choose_target)
        self.table = DataTable(
            [
                Column("location", "Only here"),
                Column("size", "Size", format_size, align_right=True),
                Column("copy", "Place of the copy"),
            ],
            stretch=["location", "copy"],
            places=["location"],
        )
        self.table.set_row_menu(self._add_file_actions)
        self.save_button = primary_button("Save the script…")
        self.save_button.clicked.connect(self.save)
        close_button = QPushButton("Close")
        close_button.clicked.connect(self.close)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 18)
        layout.setSpacing(12)
        self.busy_line = BusyLine(self._search)
        self.busy_line.stopped.connect(lambda: self._show_message(STOPPED))
        layout.addWidget(self.verdict)
        layout.addWidget(self.busy_line)
        target_row = row_of(self.target_label, self.target_button)
        target_row.setStretchFactor(self.target_label, 1)
        layout.addLayout(target_row)
        layout.addWidget(self.remarks)
        layout.addWidget(self.table, stretch=1)
        layout.addWidget(
            hint_label(
                "hashtrail copies nothing itself: it writes a script that you can look through and run. The script never "
                "replaces a file, and compares each copy with the file, byte by byte."
            )
        )
        layout.addLayout(row_of(None, close_button, self.save_button))
        session.catalog_changed.connect(self._look_again)

    def ask(self, folder: str, copy_root: str = "", target: str = "", without_roots: Collection[str] = ()) -> None:
        """Show what has to be copied before `folder` (ROOT:PATH) can go. Only copies in `copy_root` count, if it is given.

        `target` is the folder for the copies, as a path or as ROOT:PATH. Without it, the user has to choose one.
        """
        self._folder, self._copy_root, self._target, self._without_roots = folder, copy_root, target, without_roots
        self.open()
        self._look()

    def choose_target(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Where shall the copies go?")
        if chosen:
            self._target = chosen
            self._look()

    def _look_again(self) -> None:
        """Something was scanned: maybe the script was run, and the copies count now."""
        if self.isVisible():
            self._look()

    def _look(self) -> None:
        folder_text, target, copy_roots = self._folder, self._target, [self._copy_root] if self._copy_root else []
        known, without_roots = self.session.outside_folder, self._without_roots
        self.target_label.setText(target)
        if not target:
            self._search.drop()
            self._show_message(NO_TARGET)
            return

        def work(db: sqlite3.Connection, report_progress: ReportProgress, should_stop: StopCheck) -> CopyPlan:  # runs in the background
            path = folder_outside(db, folder_text)
            if path is not None:
                outside = read_outside_folder(db, path, known, should_stop=should_stop, copy_roots=copy_roots)
                return plan_copying(db, outside.root, "", folder_for_copies(db, target), copy_roots, should_stop, outside)
            root, folder = resolve_location(db, folder_text)
            return plan_copying(db, root, folder, folder_for_copies(db, target), copy_roots, should_stop, without_roots=without_roots)

        self._show_message("Looking at the files…")
        self._search.start(work, self._show_plan, on_failure=lambda error: self._show_message(error_text(error), "bad"))

    def _show_message(self, text: str, tone: str = "neutral") -> None:
        self._show(text, tone, None)

    def _show_plan(self, plan: CopyPlan) -> None:
        self.target_label.setText(str(plan.target))
        self._show(plan.verdict, plan.tone, plan)

    def _show(self, verdict: str, tone: str, plan: CopyPlan | None) -> None:
        self._plan = plan
        self.verdict.show_verdict(verdict, tone)
        files, remarks = (plan.files, list(plan.remarks)) if plan else ((), [])
        if len(files) > MAX_ROWS:
            remarks.append(f"The first {MAX_ROWS:,} files are listed. The script has all of them.")
        self.remarks.setText("\n".join(f"•  {remark}" for remark in remarks))
        self.remarks.setVisible(bool(remarks))
        rows = [{"location": file.file.label, "size": file.size, "copy": str(file.copy_on_disk)} for file in files[:MAX_ROWS]]
        self.table.set_rows(rows, keys=files[:MAX_ROWS])
        self.save_button.setEnabled(bool(files))

    def _add_file_actions(self, menu: QMenu, file: FileToCopy) -> None:
        add_place_actions(menu, self, self.session, file.file)

    def save(self) -> None:
        """Ask where to save the script, and tell how to run it."""
        plan = self._plan
        save_script_with_dialog(
            self,
            self.session,
            "hashtrail-copy",
            lambda file: save_script(plan, file),
            summary=f"{plural(len(plan.files), 'file')} ({format_size(plan.total_bytes)}) will be copied to {plan.target}.",
            line_means="don't want to copy a file",
            what_it_does="copies anything",
            what_next=what_next(plan),
        )
