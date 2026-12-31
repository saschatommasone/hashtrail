"""Page "History": every scan and import, and what the selected one changed."""

import sqlite3
from collections import Counter

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import QLabel, QMenu, QSplitter, QVBoxLayout, QWidget

from hashtrail.analysis.changes import ADDED, MODIFIED, MOVED, REMOVED, FileChange, changes_between
from hashtrail.catalog.roots import require_root
from hashtrail.catalog.scans import ABORTED, COMPLETE, list_scans, previous_scan_id
from hashtrail.gui.dialogs import error_text, export_with_dialog
from hashtrail.gui.jobs import ReportProgress
from hashtrail.gui.pages.logs_page import show_unreadable_text
from hashtrail.gui.session import LatestSearch, Session
from hashtrail.gui.tables import DataTable
from hashtrail.gui.widgets import RootChoice, page_layout, row_of
from hashtrail.output import Column
from hashtrail.paths import location
from hashtrail.steps import StopCheck
from hashtrail.timestamps import format_local
from hashtrail.units import format_count, format_size

MAX_CHANGES_SHOWN = 2000  # a first scan "adds" every file; that many rows are enough to look at
NO_SCAN_SELECTED = "Select a scan to see what it changed."


class HistoryPage(QWidget):
    """The page that lists all scans, and shows what one of them changed."""

    log_wanted = pyqtSignal(int)  # what was logged during this scan?
    rebuilding_wanted = pyqtSignal(str, int)  # what can be brought back of this folder (ROOT:PATH), as it was after this scan?
    unreadable_wanted = pyqtSignal(int, bool)  # which files could this scan not read? (see LogsPage.look_up_unreadable)

    def __init__(self, session: Session):
        super().__init__()
        self.session = session
        self._comparison = LatestSearch(session)
        self._scans: dict[tuple[str, int], dict] = {}  # (root, number of the scan) -> what is known about it

        layout = page_layout(
            self,
            "History",
            "Every scan and import, the newest first. Select one to see what it changed. With a right-click, you "
            "can see its log, or export the files as they were back then.",
        )
        self.root_choice = RootChoice(session, first_choice="All roots")
        layout.addLayout(row_of(QLabel("Scans of"), self.root_choice, None))
        self.table = DataTable(
            [
                Column("id", "Scan", align_right=True),
                Column("scanned_part", "Root"),
                Column("what", "Kind"),
                Column("started_at", "Started", format_local),
                Column("added", "Added", format_count, align_right=True),
                Column("modified", "Changed", format_count, align_right=True),
                Column("removed", "Removed", format_count, align_right=True),
                Column("bytes_hashed", "Read", format_size, align_right=True),
                Column("only_in_cloud", "Only in cloud", format_count, align_right=True),
                Column("errors", "Unreadable", format_count, align_right=True),
            ],
            stretch=["scanned_part"],  # it can be a long path
            places=["scanned_part"],
            empty_text="Nothing was scanned yet.",
        )
        self.table.set_row_menu(self._add_scan_actions)

        self.changes_title = QLabel(NO_SCAN_SELECTED)
        self.changes_title.setObjectName("SectionTitle")
        self.changes_table = DataTable(
            [
                Column("change", "Change"),
                Column("path", "Path"),
                Column("was_at", "Was at", lambda path: path or ""),
                Column("size", "Size", format_size, align_right=True),
            ],
            stretch=["path", "was_at"],
        )
        changes_panel = QWidget()
        changes_layout = QVBoxLayout(changes_panel)
        changes_layout.setContentsMargins(0, 8, 0, 0)
        changes_layout.addWidget(self.changes_title)
        changes_layout.addWidget(self.changes_table)

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(self.table)
        splitter.addWidget(changes_panel)
        layout.addWidget(splitter, stretch=1)

        self.root_choice.currentIndexChanged.connect(self.refresh)
        self.table.itemSelectionChanged.connect(self._compare_selected_scan)
        session.catalog_changed.connect(self.refresh)
        self.refresh()

    def refresh(self) -> None:
        root_name = self.root_choice.value()
        with self.session.catalog() as db:
            root_id = require_root(db, root_name).id if root_name else None
            scans = list_scans(db, root_id)
        scans.sort(key=lambda scan: (scan["started_at"], scan["id"]), reverse=True)  # newest first
        rows = [{**scan, "scanned_part": _scanned_part(scan), "what": _what(scan)} for scan in scans]
        self._scans = {(scan["root"], scan["id"]): scan for scan in scans}
        self.table.set_rows(rows, keys=list(self._scans))

    # --- what a scan changed -----------------------------------------------------------------

    def _compare_selected_scan(self) -> None:
        """Show what the selected scan has changed."""
        self._comparison.drop()
        self.changes_table.set_rows([])
        selected = self.table.selected_key()
        if selected is None:
            self.changes_title.setText(NO_SCAN_SELECTED)
            return
        root_name, scan_id = selected
        self.changes_title.setText(f"Loading the changes of scan {scan_id}…")

        def work(db: sqlite3.Connection, report_progress: ReportProgress, should_stop: StopCheck) -> tuple[int, list[FileChange]]:
            # Runs in the background.
            root = require_root(db, root_name)
            previous = previous_scan_id(db, root.id, scan_id)
            return previous, changes_between(db, root.id, previous, scan_id)

        self._comparison.start(
            work, self._show_changes, on_failure=lambda error: self.changes_title.setText(error_text(error))
        )

    def _show_changes(self, result: tuple[int, list[FileChange]]) -> None:
        previous, changes = result
        kinds = Counter(change.kind for change in changes)
        compared_with = f"Changes since scan {previous}" if previous else "The first scan of this root"
        counts = ", ".join(f"{kinds[kind]:,} {kind}" for kind in (ADDED, MODIFIED, MOVED, REMOVED) if kinds[kind])
        shown = f" (the first {MAX_CHANGES_SHOWN:,} are listed)" if len(changes) > MAX_CHANGES_SHOWN else ""
        self.changes_title.setText(f"{compared_with}: {counts or 'none'}{shown}")
        self.changes_table.set_rows(
            [
                {"change": change.kind, "path": change.path, "was_at": change.old_path, "size": change.size}
                for change in changes[:MAX_CHANGES_SHOWN]
            ]
        )

    def _add_scan_actions(self, menu: QMenu, key: tuple[str, int]) -> None:
        root_name, scan_id = key
        menu.addAction("Show this scan in the log", lambda: self.log_wanted.emit(scan_id))
        scan = self._scans[key]
        if scan.get("errors"):
            counts_cloud_files = scan.get("only_in_cloud") is None  # as in older versions
            menu.addAction(
                show_unreadable_text(scan["errors"]),
                lambda: self.unreadable_wanted.emit(scan_id, counts_cloud_files),
            )
        menu.addAction(
            "Export the files as they were after this scan…",
            lambda: export_with_dialog(self, self.session, root_name, after_scan=scan_id),
        )
        folder = location(root_name, scan["subtree"])
        menu.addAction("Rebuild a folder as it was after this scan…", lambda: self.rebuilding_wanted.emit(folder, scan_id))


def _scanned_part(scan: dict) -> str:
    """The root, or the part of it that was scanned: "pool", or "pool:Photos/2019"."""
    return location(scan["root"], scan["subtree"]) if scan["subtree"] else scan["root"]


def _what(scan: dict) -> str:
    """The kind of scan, and whether it isn't complete: "scan", "automatic scan", or "verify, stopped"."""
    kind = f"automatic {scan['kind']}" if scan.get("is_automatic") else scan["kind"]
    if scan["status"] == COMPLETE:
        return kind
    return f"{kind}, {'stopped' if scan['status'] == ABORTED else scan['status']}"
