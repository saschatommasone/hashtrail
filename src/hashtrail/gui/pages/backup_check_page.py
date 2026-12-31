"""Page "Backup check": is a folder backed up, which files have no backup, what got lost, and what is damaged.

Each question is a tab of its own (a small class below), and calls the same functions as
the commands `hashtrail covered`, `unique`, `lost` and `damaged`.
"""

import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtGui import QDragEnterEvent, QDropEvent
from PyQt6.QtWidgets import QCheckBox, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QPushButton, QTabWidget, QVBoxLayout, QWidget

from hashtrail.analysis.backup_checks import describe_losses, files_without_copy_in_other_roots, find_lost_contents
from hashtrail.analysis.blind_spots import doubts_about_backups, doubts_about_losses
from hashtrail.analysis.coverage import CoverageReport, check_coverage, check_outside_folder
from hashtrail.analysis.damage import DamageReport, find_damaged_files
from hashtrail.analysis.disk_risks import (
    DiskRisk,
    describe_risks,
    doubts_about_risks,
    doubts_about_same_disk,
    files_only_on,
    what_if_disks_die,
)
from hashtrail.analysis.locations import FileInfo, Location
from hashtrail.analysis.outside import OutsideFolder, ReadingProgress, read_outside_folder
from hashtrail.catalog.database import one_moment
from hashtrail.catalog.roots import require_root
from hashtrail.catalog.unreadable import hints_for
from hashtrail.gui.dialogs import add_place_actions, error_text, save_script_with_dialog, show_place
from hashtrail.gui.jobs import ReportProgress, Work
from hashtrail.gui.session import LatestSearch, Session
from hashtrail.gui.tables import DataTable
from hashtrail.gui.widgets import (
    STOPPED,
    BestBefore,
    BusyLine,
    RootChoice,
    VerdictLabel,
    dropped_paths,
    hint_label,
    page_layout,
    primary_button,
    row_of,
)
from hashtrail.output import Column
from hashtrail.paths import location, split
from hashtrail.repair_script import save_script, what_next
from hashtrail.scan.targets import folder_outside, resolve_location
from hashtrail.steps import StopCheck
from hashtrail.timestamps import format_day, format_local
from hashtrail.units import format_count, format_size, plural

MAX_ROWS = 2000  # more files than this are counted, but not listed
OUTDATED = "The catalog has changed since. Please check again."


class BackupCheckPage(QWidget):
    """The page with one tab for each of the questions."""

    def __init__(self, session: Session):
        super().__init__()
        layout = page_layout(
            self,
            "Backup check",
            "Is your data safe? Check a folder before you delete it, look for files without a backup, and for files "
            "that got lost or damaged. And what would be gone if a disk broke?",
        )
        self.folder_tab = _FolderTab(session)
        self.without_backup_tab = _WithoutBackupTab(session)
        self.lost_tab = _LostFilesTab(session)
        self.damaged_tab = _DamagedFilesTab(session)
        self.disks_tab = _DisksTab(session)
        self.tabs = QTabWidget()
        self.tabs.addTab(self.folder_tab, "Can I delete a folder?")
        self.tabs.addTab(self.without_backup_tab, "Files without backup")
        self.tabs.addTab(self.lost_tab, "Lost files")
        self.tabs.addTab(self.damaged_tab, "Damaged files")
        self.tabs.addTab(self.disks_tab, "If a disk dies")
        layout.addWidget(self.tabs, stretch=1)

    def check_folder(self, folder: str | Path) -> None:
        """Answer whether this folder (a path, or ROOT:PATH) can be deleted."""
        self.tabs.setCurrentWidget(self.folder_tab)
        self.folder_tab.folder.setText(str(folder))
        self.folder_tab.check()


class _CheckTab(QWidget):
    """What the tabs share: a row of controls, the verdict, remarks, and a list of files."""

    def __init__(self, session: Session, controls: QHBoxLayout, table: DataTable):
        super().__init__()
        self.session = session
        self._search = LatestSearch(session)
        self.busy_line = BusyLine(self._search)
        self.busy_line.stopped.connect(lambda: self._show(STOPPED, "neutral"))
        self.verdict = VerdictLabel()
        self.best_before = BestBefore(self.verdict, "Please check again before you delete anything.")  # only used by answers that allow it
        self.remarks = hint_label()
        self.table = table
        self.table.set_row_menu(lambda menu, place: add_place_actions(menu, self, session, place))
        self.table.doubleClicked.connect(lambda: show_place(self, session, self.table.selected_key()))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 14, 0, 0)
        layout.setSpacing(12)
        layout.addLayout(controls)
        self.verdict_row = row_of(self.verdict)
        self.verdict_row.setStretchFactor(self.verdict, 1)
        layout.addLayout(self.verdict_row)
        layout.addWidget(self.busy_line)
        layout.addWidget(self.remarks)
        layout.addWidget(self.table, stretch=1)
        self._show("", "neutral")
        session.catalog_changed.connect(self._drop_old_answer)

    def _drop_old_answer(self) -> None:
        """Somebody might delete a folder because of an answer that isn't true anymore."""
        self._search.drop()
        if self.verdict.text():
            self._show(OUTDATED, "neutral")

    def start_check(self, work: Work, on_success: Callable[[Any], None], on_progress: ReportProgress = lambda progress: None) -> None:
        """Look for the answer in the background. `on_success` shows it."""
        self._show("Checking…", "neutral")
        self._search.start(work, on_success, lambda error: self._show(error_text(error), "bad"), on_progress)

    def _show(
        self,
        verdict: str,
        tone: str,
        remarks: Sequence[str] = (),
        rows: Sequence[dict] = (),
        places: Sequence[Location] = (),
        count: int | None = None,
    ) -> None:
        """Show an answer. `rows` are the files to list, and `places` says where they are.

        If there are more than MAX_ROWS, only that many are needed, and `count` says how many there are. (To make a million rows takes a while.)
        """
        self.best_before.stop()
        self.verdict.show_verdict(verdict, tone)
        count = len(rows) if count is None else count
        if count > MAX_ROWS:
            remarks = [*remarks, f"The first {MAX_ROWS:,} of {count:,} files are listed."]
        self.remarks.setText("\n".join(f"•  {remark}" for remark in remarks))
        self.remarks.setVisible(bool(remarks))
        self.table.set_rows(rows[:MAX_ROWS], keys=places[:MAX_ROWS])


class _FolderTab(_CheckTab):
    """Does every file in a folder also exist somewhere else? Then it could be deleted."""

    cleanup_wanted = pyqtSignal(str, str)  # what could go from this folder, if there is a copy in the other one?
    copying_wanted = pyqtSignal(str, str)  # what has to be copied from this folder, if only copies in this root count ("": in any)?

    def __init__(self, session: Session):
        self.folder = QLineEdit()
        self.folder.setPlaceholderText("Choose a folder or drag it here, also one that was never scanned, e.g. a memory card")
        self.folder.setClearButtonEnabled(True)
        choose_button = QPushButton("Choose folder…")
        self.copies_in = RootChoice(session, first_choice="anywhere", entry="in {}")
        self.copies_in.setToolTip("Which copies count.")
        self.check_button = primary_button("Check")
        controls = row_of(self.folder, choose_button, QLabel("with copies"), self.copies_in, self.check_button)
        controls.setStretch(0, 1)
        columns = [
            Column("location", "Without a copy"),
            Column("size", "Size", format_size, align_right=True),
            Column("note", "Why"),
        ]
        self.cleanup_button = QPushButton("Clean up the others…")
        self.cleanup_button.setToolTip("Make a list of the files in this folder that could go, because there is a copy.")
        self.copy_button = QPushButton("Copy these first…")
        self.copy_button.setToolTip("Make a script that copies the files below to another folder. After that, this one can go.")
        super().__init__(session, controls, DataTable(columns, stretch=["location", "note"], places=["location"]))
        self.verdict_row.addWidget(self.copy_button)
        self.verdict_row.addWidget(self.cleanup_button)
        self.setAcceptDrops(True)

        choose_button.clicked.connect(self._choose_folder)
        self.check_button.clicked.connect(self.check)
        self.folder.returnPressed.connect(self.check)
        self.cleanup_button.clicked.connect(lambda: self.cleanup_wanted.emit(*self._cleanup))
        self.copy_button.clicked.connect(lambda: self.copying_wanted.emit(*self._copying))

    def check(self) -> None:
        # As it is, with spaces at the end: "Old " and "Old" can be two folders, and the answer must be about
        # the one that was asked about.
        text = self.folder.text()
        if not text.strip():
            return
        copy_root = self.copies_in.value()
        copy_roots, known, could_go = [copy_root] if copy_root else [], self.session.outside_folder, list(self.session.could_go)

        def work(db: sqlite3.Connection, report_progress: ReportProgress, should_stop: StopCheck) -> tuple[CoverageReport, OutsideFolder | None]:
            # Runs in the background.
            path = folder_outside(db, text)
            if path is not None:  # e.g. a memory card
                outside = read_outside_folder(db, path, known, report_progress, should_stop, copy_roots)
                return check_outside_folder(db, outside, copy_roots, should_stop, could_go), outside
            root, folder = resolve_location(db, text)
            return check_coverage(db, root, folder, copy_roots, should_stop=should_stop, could_go=could_go), None

        def show_progress(progress: ReadingProgress) -> None:
            self.verdict.show_verdict(f"Reading its files: {format_size(progress.bytes_read)} of {format_size(progress.bytes_to_read)}…")

        self.start_check(work, lambda answer: self._show_answer(*answer, copy_root), show_progress)

    def _show_answer(self, report: CoverageReport, outside: OutsideFolder | None, copy_root: str) -> None:
        if outside is not None:
            self.session.outside_folder = outside  # so that its files aren't read again right after that
        self._show_report(report, copy_root)
        if outside is not None:
            self.cleanup_button.hide()  # only possible in folders that the catalog knows
        elif report.is_covered and report.folder not in self.session.could_go:
            self.session.could_go.append(report.folder)
        if report.is_covered:
            self.best_before.begin()

    def _show(self, *answer: Any, **details: Any) -> None:
        super()._show(*answer, **details)
        for button in (self.copy_button, self.cleanup_button):
            button.hide()  # until it is known that there is anything to copy or to clean up

    def _show_report(self, report: CoverageReport, copy_root: str) -> None:
        """`copy_root` is what was asked for. Something else can be chosen by now."""
        self._cleanup = (report.folder.label, location(copy_root, "") if copy_root else "")
        self._copying = (report.folder.label, copy_root)
        self._show(
            report.verdict,
            report.tone,
            report.remarks + hints_for(report.unreadable),
            [{"location": file.location.label, "size": file.size, "note": file.note} for file in report.uncovered[:MAX_ROWS]],
            [file.location for file in report.uncovered[:MAX_ROWS]],
            len(report.uncovered),
        )
        # The folder has to stay, but only until these files are copied, and not all that is in it.
        self.copy_button.setVisible(bool(report.uncovered) and report.checked_now)
        self.cleanup_button.setVisible(bool(report.uncovered) and report.covered_count > 0)

    def _choose_folder(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Choose a folder to check")
        if chosen:
            self.folder.setText(chosen)
            self.check()

    # Folders dropped here are checked. Anything else is left to the window (see MainWindow.receive).

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if any(path.is_dir() for path in dropped_paths(event)):
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        folder = next(path for path in dropped_paths(event) if path.is_dir())
        self.folder.setText(str(folder))
        self.check()


class _WithoutBackupTab(_CheckTab):
    """Which files of a root exist in no other root?"""

    def __init__(self, session: Session):
        self.root_choice = RootChoice(session)
        self.backups_in = RootChoice(session, first_choice="in any other root", entry="in {}")
        self.check_button = primary_button("Check")
        controls = row_of(
            QLabel("Files of"), self.root_choice, QLabel("without a copy"), self.backups_in, None, self.check_button
        )
        columns = [Column("location", "Without backup"), Column("size", "Size", format_size, align_right=True)]
        super().__init__(session, controls, DataTable(columns, stretch=["location"], places=["location"]))
        self.check_button.clicked.connect(self.check)

    def check(self) -> None:
        root_name = self.root_choice.value()
        backup_root = self.backups_in.value()
        if not root_name:
            return

        def work(db: sqlite3.Connection, report_progress: ReportProgress, should_stop: StopCheck) -> tuple:  # runs in the background
            others = [backup_root] if backup_root else []
            with one_moment(db):
                root = require_root(db, root_name)
                doubts = doubts_about_same_disk(db, root, others) + doubts_about_backups(db, root, others)
                files = files_without_copy_in_other_roots(db, root, others)
            where = backup_root or "another root"
            if files:
                total = format_size(sum(file.size or 0 for file in files))
                verdict = f"{plural(len(files), 'file')} of {root_name} ({total}) without a copy in {where}."
            else:
                verdict = f"Every file of {root_name} also exists in {where}."
            rows = [{"location": file.location.label, "size": file.size} for file in files[:MAX_ROWS]]
            tone = "bad" if files else "neutral" if doubts else "good"
            return verdict, tone, doubts, rows, [file.location for file in files[:MAX_ROWS]], len(files)

        self.start_check(work, lambda answer: self._show(*answer))


class _LostFilesTab(_CheckTab):
    """Which contents existed before, but exist nowhere now?"""

    rebuilding_wanted = pyqtSignal(str)  # what can be brought back of this folder (ROOT:PATH)? "": the user says which one

    def __init__(self, session: Session):
        self.root_choice = RootChoice(session, first_choice="all roots")
        self.include_changed = QCheckBox("also old contents of changed files")
        self.check_button = primary_button("Check")
        self.rebuild_button = QPushButton("Rebuild a folder…")
        self.rebuild_button.setToolTip("Bring back a folder as it was before, from copies of its files on all disks.")
        self.discard_button = QPushButton("Discarded on purpose…")
        self.discard_button.setToolTip("Say that a file or folder was thrown away on purpose, so that it isn't listed here.")
        controls = row_of(
            QLabel("Files lost from"), self.root_choice, self.include_changed, None, self.discard_button, self.rebuild_button, self.check_button
        )
        columns = [
            Column("location", "Last seen at"),
            Column("size", "Size", format_size, align_right=True),
            Column("gone_since", "Gone since", format_local),
            Column("how", "How"),
        ]
        super().__init__(session, controls, DataTable(columns, stretch=["location"], places=["location"]))
        self.rebuild_button.clicked.connect(lambda: self.rebuilding_wanted.emit(self._folder_of_selected_file()))
        self.discard_button.clicked.connect(lambda: session.discarding_wanted.emit(self._folder_of_selected_file()))
        self.check_button.clicked.connect(self.check)

    def _folder_of_selected_file(self) -> str:
        place: Location | None = self.table.selected_key()
        return location(place.root_name, split(place.path)[0]) if place else ""

    def check(self) -> None:
        root_name = self.root_choice.value()
        include_changed = self.include_changed.isChecked()

        def work(db: sqlite3.Connection, report_progress: ReportProgress, should_stop: StopCheck) -> tuple:  # runs in the background
            root_names = [root_name] if root_name else []
            with one_moment(db):
                everything, doubts = find_lost_contents(db, root_names, include_changed=True), doubts_about_losses(db, root_names)
            contents, verdict, remarks = describe_losses(everything, include_changed)
            rows: list[dict[str, Any]] = [
                {
                    "location": content.last_location.label,
                    "size": content.size,
                    "gone_since": content.gone_since,
                    "how": content.how,
                }
                for content in contents[:MAX_ROWS]
            ]
            places = [content.last_location for content in contents[:MAX_ROWS]]
            is_uncertain = doubts or any(content.may_be_skipped for content in everything)
            return verdict, "bad" if contents else "neutral" if is_uncertain else "good", doubts + remarks, rows, places, len(contents)

        self.start_check(work, lambda answer: self._show(*answer))


class _DamagedFilesTab(_CheckTab):
    """Which files are damaged, according to the last verify, and where is an intact copy?"""

    def __init__(self, session: Session):
        self.root_choice = RootChoice(session, first_choice="all roots")
        self.check_button = primary_button("Check")
        controls = row_of(QLabel("Damaged files in"), self.root_choice, None, self.check_button)
        columns = [
            Column("location", "Damaged"),
            Column("size", "Size", format_size, align_right=True),
            Column("found_at", "Found", format_local),
            Column("copies", "Intact copies"),
        ]
        self.repair_button = QPushButton("Replace them by intact copies…")
        self.repair_button.setToolTip("Make a script for that. It keeps the damaged files under another name.")
        super().__init__(session, controls, DataTable(columns, stretch=["location", "copies"], places=["location"]))
        self.verdict_row.addWidget(self.repair_button)
        self.check_button.clicked.connect(self.check)
        self.repair_button.clicked.connect(self._save_script)

    def check(self) -> None:
        root_name = self.root_choice.value()

        def work(db: sqlite3.Connection, report_progress: ReportProgress, should_stop: StopCheck) -> DamageReport:  # runs in the background
            return find_damaged_files(db, [root_name] if root_name else [], should_stop)

        self.start_check(work, self._show_report)

    def _show(self, *answer: Any, **details: Any) -> None:
        super()._show(*answer, **details)
        self.repair_button.hide()

    def _show_report(self, report: DamageReport) -> None:
        self._report = report
        *others, about_verifying = report.remarks
        remarks = [*others, f"{about_verifying} (Right-click a root, “Verify every file…”.)"]
        if report.files:
            remarks.insert(0, "Their content has changed, but not their date: they may be damaged, or a program kept the old date on purpose.")
        rows = [
            {
                "location": file.location.label,
                "size": file.size,
                "found_at": file.found_at,
                "copies": f"{file.copies}  ({file.problem})" if file.problem else file.copies,
            }
            for file in report.files
        ]
        self._show(report.verdict, report.tone, remarks, rows, [file.location for file in report.files])
        self.repair_button.setVisible(bool(report.repairable))

    def _save_script(self) -> None:
        report = self._report
        save_script_with_dialog(
            self,
            self.session,
            "hashtrail-repair",
            lambda file: save_script(report, file),
            summary=f"{plural(len(report.repairable), 'file')} will be replaced by an intact copy. The damaged ones get another name.",
            line_means="don't want to replace a file",
            what_it_does="replaces anything",
            what_next=what_next(report),
        )


class _DisksTab(_CheckTab):
    """What would be lost if a disk broke? The disks are above, and the files that are only on the selected one below."""

    retiring_wanted = pyqtSignal(str)  # can this disk go?

    def __init__(self, session: Session):
        self.check_button = primary_button("Check")
        self.retire_button = QPushButton("Retire this disk…")
        self.retire_button.setToolTip("Copy what exists only there, and then remove its roots from the catalog.")
        self.retire_button.setEnabled(False)
        controls = row_of(QLabel("What exists only on one disk, and would be gone with it?"), None, self.retire_button, self.check_button)
        self.disks = DataTable(
            [
                Column("name", "Disk"),
                Column("roots", "Roots on it"),
                Column("only_here", "Only there", format_count, align_right=True),
                Column("only_here_bytes", "Size", format_size, align_right=True),
                Column("contents", "Contents on it", format_count, align_right=True),
                Column("last_scan", "Last scan", lambda moment: format_day(moment) or "never"),
                Column("state", "State"),
            ],
            stretch=["roots"],
        )
        self.disks.setMaximumHeight(210)
        self._files = LatestSearch(session)
        columns = [Column("location", "Only there"), Column("size", "Size", format_size, align_right=True)]
        super().__init__(session, controls, DataTable(columns, stretch=["location"], places=["location"]))
        self.layout().insertWidget(self.layout().count() - 1, self.disks)
        self.check_button.clicked.connect(self.check)
        self.disks.itemSelectionChanged.connect(self._list_files)
        self.retire_button.clicked.connect(lambda: self.retiring_wanted.emit(self.disks.selected_key().name))

    def check(self) -> None:
        def work(db: sqlite3.Connection, report_progress: ReportProgress, should_stop: StopCheck) -> tuple[list[DiskRisk], list[str]]:
            # Runs in the background.
            with one_moment(db):
                risks = what_if_disks_die(db)
                return risks, doubts_about_risks(db, risks)

        self.start_check(work, lambda answer: self._show_risks(*answer))

    def _show(self, *answer: Any, **details: Any) -> None:
        super()._show(*answer, **details)
        self._files.drop()
        self.disks.set_rows([])

    def _show_risks(self, risks: list[DiskRisk], doubts: list[str]) -> None:
        is_bad = any(risk.only_here for risk in risks)
        self._show(describe_risks(risks), "bad" if is_bad else "neutral" if doubts or not risks else "good", doubts)
        rows = [
            {**vars(risk), "roots": ", ".join(risk.roots), "state": risk.state}
            for risk in risks
        ]
        self.disks.set_rows(rows, keys=risks)
        if is_bad:
            self.disks.selectRow(0)

    def _list_files(self) -> None:
        """List what is only on the selected disk."""
        risk: DiskRisk | None = self.disks.selected_key()
        self.retire_button.setEnabled(risk is not None)
        self.table.set_rows([])
        if risk is None or not risk.only_here:
            self._files.drop()
            return

        self.table.set_empty_text("Looking which files these are…")

        def show(files: list[FileInfo]) -> None:
            self.table.set_empty_text("")
            self.table.set_rows([{"location": file.location.label, "size": file.size} for file in files], keys=[file.location for file in files])

        self._files.start(
            lambda db, report_progress, should_stop: files_only_on(db, risk.name, MAX_ROWS),
            on_success=show,
            on_failure=lambda error: self._show(error_text(error), "bad"),
        )
