"""The dialog for a disk that is about to go: what is still missing elsewhere, copying that, and removing its roots from the catalog."""

import sqlite3
from collections.abc import Collection

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import QDialog, QFrame, QPushButton, QScrollArea, QWidget

from hashtrail.analysis.retiring import RetirePlan, RootToRetire, plan_retiring
from hashtrail.catalog.lock import catalog_lock
from hashtrail.catalog.roots import forget_root, require_root
from hashtrail.gui.dialogs import confirm, error_text, show_busy, show_error
from hashtrail.gui.jobs import ReportProgress
from hashtrail.gui.session import LatestSearch, Session
from hashtrail.gui.tables import DataTable
from hashtrail.gui.widgets import (
    STOPPED,
    BestBefore,
    BusyLine,
    VerdictLabel,
    close_button_of,
    dialog_layout,
    hint_label,
    primary_button,
    row_of,
)
from hashtrail.output import Column
from hashtrail.steps import StopCheck
from hashtrail.units import format_count, format_size

STEPS = (
    "1.  Copy what is only on this disk: select a root, and click “Copy these first…”. Run the script, and scan the folder with the copies.\n"
    "2.  When all roots are fine, erase the disk, or put it away.\n"
    "3.  Remove its roots from the catalog. Their history is kept in a copy of it."
)


class RetireDialog(QDialog):
    """Belongs to the window, and is only hidden when it is closed: an answer can still be on its way."""

    copying_wanted = pyqtSignal(str, list)  # copy what is only in this folder (ROOT:PATH); copies in these roots don't count

    def __init__(self, parent: QWidget, session: Session):
        super().__init__(parent)
        self.session = session
        self._search = LatestSearch(session)
        self._disk_name = ""
        self._plan: RetirePlan | None = None
        self.resize(820, 520)
        self.verdict = VerdictLabel()
        self.best_before = BestBefore(self.verdict, "Please close this, and ask again before you erase the disk.")
        self.remarks = hint_label()  # there can be many, if the disk has many roots
        self.remarks_area = QScrollArea()
        self.remarks_area.setWidget(self.remarks)
        self.remarks_area.setWidgetResizable(True)
        self.remarks_area.setFrameShape(QFrame.Shape.NoFrame)
        self.remarks_area.setMinimumHeight(110)
        self.remarks.setAlignment(Qt.AlignmentFlag.AlignTop)
        for part in (self.remarks, self.remarks_area.viewport()):
            part.setAutoFillBackground(False)  # else, it is a gray box
        self.table = DataTable(
            [
                Column("name", "Root"),
                Column("missing", "Only here", format_count, align_right=True),
                Column("missing_bytes", "Size", format_size, align_right=True),
                Column("state", "State"),
            ],
            stretch=["state"],
        )
        self.table.itemSelectionChanged.connect(self._update_buttons)
        self.copy_button = QPushButton("Copy these first…")
        self.copy_button.clicked.connect(self._copy)
        self.remove_button = primary_button("Remove its roots from the catalog…")
        self.remove_button.clicked.connect(self.remove)
        close_button = close_button_of(self)
        layout = dialog_layout(self)
        self.busy_line = BusyLine(self._search)
        self.busy_line.stopped.connect(lambda: self._show(STOPPED, "neutral", None))
        layout.addWidget(self.verdict)
        layout.addWidget(self.busy_line)
        layout.addWidget(self.table, stretch=1)
        layout.addWidget(self.remarks_area, stretch=1)
        layout.addWidget(hint_label(STEPS))
        layout.addLayout(row_of(self.copy_button, None, close_button, self.remove_button))
        session.catalog_changed.connect(self._look_again)

    def ask(self, disk_name: str) -> None:
        self._disk_name = disk_name
        self.setWindowTitle(f"Retire {disk_name}")
        self.open()
        self._look()

    def _look_again(self) -> None:
        if self.isVisible():
            self._look()

    def _look(self) -> None:
        name, could_go = self._disk_name, list(self.session.could_go)
        self._show("Looking at the files…", "neutral", None)
        self._search.start(
            lambda db, report_progress, should_stop: plan_retiring(db, name, should_stop, could_go),
            lambda plan: self._show(plan.verdict, plan.tone, plan),
            lambda error: self._show(error_text(error), "bad", None),
        )

    def _show(self, verdict: str, tone: str, plan: RetirePlan | None) -> None:
        """If the disk can go, all of its folders can. The session remembers that for the next answers (see `could_go`)."""
        self._plan = plan
        self.verdict.show_verdict(verdict, tone)
        self.best_before.stop()
        if plan is not None and plan.can_go:
            self.best_before.begin()
            folders = [root.report.folder for root in plan.roots if root.report]
            self.session.could_go += [folder for folder in folders if folder not in self.session.could_go]
        remarks = plan.remarks if plan else []
        self.remarks.setText("\n".join(f"•  {remark}" for remark in remarks))
        self.remarks_area.setVisible(bool(remarks))
        roots = plan.roots if plan else ()
        rows = [{"name": root.name, "missing": root.missing, "missing_bytes": root.missing_bytes, "state": root.state} for root in roots]
        self.table.set_rows(rows, keys=roots)
        first = next((root for root in roots if root.missing), None)
        if first is not None:
            self.table.select_key(first)
        self._update_buttons()

    def _update_buttons(self) -> None:
        root: RootToRetire | None = self.table.selected_key()
        self.copy_button.setEnabled(root is not None and root.missing > 0)
        self.remove_button.setEnabled(self._plan is not None and self._plan.can_go)

    def _copy(self) -> None:
        root: RootToRetire = self.table.selected_key()
        self.copying_wanted.emit(f"{root.name}:", [other.name for other in self._plan.roots])

    def remove(self) -> None:
        """Let the catalog forget all roots on this disk, if the user really wants that."""
        plan = self._plan
        names: Collection[str] = [root.name for root in plan.roots]
        doubt = "" if plan.tone == "good" else "Some copies can't be looked at right now: they are only known from the last scans.\n\n"
        if not confirm(
            self,
            f"Remove {', '.join(names)} from the catalog?",
            f"{doubt}The catalog forgets everything that is on {plan.disk_name}. The files themselves are not touched. The history is "
            "kept: a copy of "
            "the whole catalog, as it is now, is saved next to it.",
            "Remove",
        ):
            return
        if self.session.is_collecting():
            show_busy(self)
            return

        def work(db: sqlite3.Connection, report_progress: ReportProgress, should_stop: StopCheck) -> None:  # runs in the background
            with catalog_lock(db):
                for name in names:
                    forget_root(db, require_root(db, name))

        def done(result: None) -> None:
            self.close()
            self.session.catalog_changed.emit()

        def failed(error: Exception) -> None:
            show_error(self, error)
            self.session.catalog_changed.emit()

        self.remove_button.setEnabled(False)
        self.session.run_in_background(work, on_success=done, on_failure=failed, collects=True)
