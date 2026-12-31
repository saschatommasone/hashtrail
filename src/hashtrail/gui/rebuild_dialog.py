"""The dialog for rebuilding a folder as it was before (see analysis/rebuilding.py), and saving a script for that."""

import sqlite3

from PyQt6.QtWidgets import QComboBox, QDialog, QFileDialog, QFormLayout, QLineEdit, QPushButton, QWidget

from hashtrail.analysis.copying import folder_for_copies
from hashtrail.analysis.rebuilding import FolderState, RebuildPlan, folder_states, fullest, plan_rebuilding, state_after
from hashtrail.gui.dialogs import error_text, save_script_with_dialog
from hashtrail.gui.jobs import ReportProgress
from hashtrail.gui.session import LatestSearch, Session
from hashtrail.gui.tables import DataTable
from hashtrail.gui.widgets import (
    STOPPED,
    BusyLine,
    Choice,
    PathLabel,
    VerdictLabel,
    close_button_of,
    dialog_layout,
    hint_label,
    primary_button,
    row_of,
)
from hashtrail.output import Column
from hashtrail.rebuild_script import save_script, what_next
from hashtrail.scan.targets import resolve_location
from hashtrail.steps import StopCheck
from hashtrail.timestamps import format_local
from hashtrail.units import format_size, plural

MAX_ROWS = 2000  # more files than this are in the script, but not in the list
MAX_STATES = 300  # a folder that changes every day has many. The newest ones are offered, and the fullest one
NO_TARGET = "Where shall the files go? Choose a folder."


class RebuildDialog(QDialog):
    """Belongs to the window, and is only hidden when it is closed: an answer can still be on its way."""

    def __init__(self, parent: QWidget, session: Session):
        super().__init__(parent)
        self.session = session
        self._search = LatestSearch(session)
        self._target = ""
        self._after_scan: int | None = None  # what was asked for; None: when it had the most files
        self._plan: RebuildPlan | None = None
        self.setWindowTitle("Rebuild a folder as it was")
        self.resize(900, 560)

        self.folder = QLineEdit()
        self.folder.setPlaceholderText("A folder that was scanned once, e.g. usb:Photos/2019")
        self.folder.returnPressed.connect(self._look_at_another_folder)
        self.state = Choice()
        self.state.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)  # it is filled when the dialog is open already
        self.state.currentIndexChanged.connect(self._choose_state)
        self.target_label = PathLabel()
        self.target_button = QPushButton("Choose folder…")
        self.target_button.clicked.connect(self.choose_target)
        target_row = row_of(self.target_label, self.target_button)
        target_row.setStretchFactor(self.target_label, 1)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        form.addRow("Folder", self.folder)
        form.addRow("As it was", self.state)
        form.addRow("New files in", target_row)

        self.verdict = VerdictLabel()
        self.remarks = hint_label()
        self.table = DataTable(
            [
                Column("path", "File"),
                Column("size", "Size", format_size, align_right=True),
                Column("copy", "From this copy", lambda copy: copy or ""),
                Column("problem", "Can't be brought back"),
            ],
            stretch=["path", "copy", "problem"],
            places=["copy"],
        )
        self.save_button = primary_button("Save the script…")
        self.save_button.clicked.connect(self.save)
        close_button = close_button_of(self)

        layout = dialog_layout(self)
        layout.addLayout(form)
        self.busy_line = BusyLine(self._search)
        self.busy_line.stopped.connect(lambda: self._show(STOPPED, "neutral", None))
        layout.addWidget(self.verdict)
        layout.addWidget(self.busy_line)
        layout.addWidget(self.remarks)
        layout.addWidget(self.table, stretch=1)
        layout.addWidget(
            hint_label(
                "hashtrail copies nothing itself: it writes a script that you can look through and run. The script never "
                "replaces a file, and checks the hash of each new one."
            )
        )
        layout.addLayout(row_of(None, close_button, self.save_button))
        session.catalog_changed.connect(self._look_again)

    def ask(self, folder: str = "", after_scan: int | None = None) -> None:
        """Show what can be brought back of `folder` (ROOT:PATH), as it was after a scan, or when it had the most files."""
        self.folder.setText(folder)
        self._after_scan = after_scan
        self.open()
        self._look()

    def choose_target(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Where shall the files go?")
        if chosen:
            self._target = chosen
            self._look()

    def _look_at_another_folder(self) -> None:
        self._after_scan = None
        self._look()

    def _choose_state(self) -> None:
        self._after_scan = self.state.value()
        self._look()

    def _look_again(self) -> None:
        """Something was scanned: maybe the script was run, or a disk is connected now."""
        if self.isVisible():
            self._look()

    def _look(self) -> None:
        """Look for what can be brought back, in the background."""
        folder_text, target, after_scan = self.folder.text(), self._target, self._after_scan
        self.target_label.setText(target)
        if not folder_text.strip():
            self._search.drop()
            self._show("Which folder do you want back?", "neutral", None)
            return

        def work(
            db: sqlite3.Connection, report_progress: ReportProgress, should_stop: StopCheck
        ) -> tuple[list[FolderState], FolderState, RebuildPlan | None]:
            # Runs in the background.
            root, folder = resolve_location(db, folder_text)
            states = folder_states(db, root, folder)
            state = fullest(states) if after_scan is None else state_after(states, after_scan)
            if not target:
                return states, state, None
            return states, state, plan_rebuilding(db, root, folder, folder_for_copies(db, target), state.scan_id, should_stop)

        self._show("Looking at the files…", "neutral", None)
        self._search.start(work, self._show_answer, on_failure=lambda error: self._show(error_text(error), "bad", None))

    def _show_answer(self, answer: tuple[list[FolderState], FolderState, RebuildPlan | None]) -> None:
        """Show the plan, and offer all states of the folder. Without a target folder, there is no plan yet."""
        states, chosen, plan = answer
        offered = [state for state in states if state.files][:MAX_STATES]
        if chosen not in offered:
            offered.append(chosen)
        self.state.blockSignals(True)  # that isn't the user choosing something
        self.state.set_items(
            [
                (f"{format_local(state.started_at)}: {plural(state.files, 'file')} ({format_size(state.bytes)})", state.scan_id)
                for state in offered
            ]
        )
        self.state.choose(chosen.scan_id)
        self.state.blockSignals(False)
        if plan is None:
            self._show(NO_TARGET, "neutral", None)
        else:
            self._show(plan.verdict, "neutral" if plan.missing else "good", plan)

    def _show(self, verdict: str, tone: str, plan: RebuildPlan | None) -> None:
        self._plan = plan
        self.verdict.show_verdict(verdict, tone)
        remarks = list(plan.remarks) if plan else []
        rows = [{"path": file.path, "size": file.size, "problem": file.why} for file in plan.missing[:MAX_ROWS]] if plan else []
        rows += [{"path": file.path, "size": file.size, "copy": file.copy.label, "problem": ""} for file in plan.files[:MAX_ROWS]] if plan else []
        count = len(plan.missing) + len(plan.files) if plan else 0
        if count > MAX_ROWS:
            remarks.append(f"The first {MAX_ROWS:,} of {count:,} files are listed. The script has all that can be brought back.")
        self.remarks.setText("\n".join(f"•  {remark}" for remark in remarks))
        self.remarks.setVisible(bool(remarks))
        self.table.set_rows(rows[:MAX_ROWS])
        self.save_button.setEnabled(plan is not None and bool(plan.files))

    def save(self) -> None:
        """Ask where to save the script, and tell how to run it."""
        plan = self._plan
        save_script_with_dialog(
            self,
            self.session,
            "hashtrail-rebuild",
            lambda file: save_script(plan, file),
            summary=f"{plural(len(plan.files), 'file')} ({format_size(plan.total_bytes)}) will be copied to {plan.target}.",
            line_means="don't want to have a file back",
            what_it_does="copies anything",
            what_next=what_next(plan),
        )
