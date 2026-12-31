"""Page "Roots": the scanned folder trees. Add a folder, scan or verify a root, manage it."""

import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QTimer, pyqtSignal
from PyQt6.QtGui import QAction
from PyQt6.QtWidgets import QDialog, QFileDialog, QFrame, QInputDialog, QLabel, QMenu, QPushButton, QStackedWidget, QVBoxLayout, QWidget

from hashtrail.analysis.locations import Location
from hashtrail.catalog.lock import catalog_lock
from hashtrail.catalog.roots import (
    SILENT_DISK,
    default_root_name,
    describe_state,
    forget_root,
    get_root,
    list_roots,
    rename_root,
    require_root,
    root_summaries,
    set_root_backup,
    set_root_excludes,
    set_root_note,
    set_root_schedule,
    suggest_root_name,
)
from hashtrail.catalog.unreadable import UnreadablePath, list_unreadable
from hashtrail.errors import HashtrailError
from hashtrail.gui.automatic_scans import AutomaticScans
from hashtrail.gui.automatic_scans_bar import AutomaticScansBar
from hashtrail.gui.desktop import file_manager_name
from hashtrail.gui.dialogs import confirm, error_text, export_with_dialog, show_busy, show_error, show_place
from hashtrail.gui.jobs import ReportProgress
from hashtrail.gui.new_root_dialog import NewRootDialog
from hashtrail.gui.root_dialogs import ScanOptionsDialog, SkippedNamesDialog, show_unreadable_files
from hashtrail.gui.scan_runner import ScanRequest, ScanRunner
from hashtrail.gui.session import LatestSearch, Session
from hashtrail.gui.skipped_dialog import SkippedDialog
from hashtrail.gui.tables import DataTable
from hashtrail.gui.widgets import hint_label, page_layout, primary_button, row_of
from hashtrail.output import Column
from hashtrail.paths import location
from hashtrail.scan.excludes import ExcludeRules
from hashtrail.scan.scanner import RootsToScan, roots_to_scan_again
from hashtrail.scan.schedule import SCHEDULES, describe_schedule
from hashtrail.scan.targets import find_root_containing, roots_inside
from hashtrail.steps import StopCheck
from hashtrail.timestamps import format_day, format_local
from hashtrail.units import format_count, format_size, plural

LOOK_AGAIN_AFTER_MS = 30_000  # if a disk hasn't answered: it may only have been asleep
CLOUD_COLUMN, NOTE_COLUMN = 4, 8  # only shown if there is something in them


class RootsPage(QWidget):
    """The page with the scanned folders: add, scan, rename and remove them."""

    def __init__(self, session: Session):
        super().__init__()
        self.session = session
        self.scans = ScanRunner(session, page=self)
        self.skipped_dialog = SkippedDialog(self, session)
        self.automatic_scans = AutomaticScans(session, self.scans)
        self._refreshing = LatestSearch(session)
        self._summaries: dict[str, dict] = {}  # name -> what is known about the root
        self._look_again_timer = QTimer(self, singleShot=True, interval=LOOK_AGAIN_AFTER_MS)
        self._look_again_timer.timeout.connect(self.refresh)

        layout = page_layout(
            self,
            "Roots",
            "The folders in the catalog. Scanning again only reads new and changed files. Your files are never "
            "changed or deleted.",
        )
        self.add_button = primary_button("Add folder…")
        self.add_remote_button = QPushButton("Add remote folder…")
        self.add_remote_button.setToolTip("A folder on another machine, reached over SSH, e.g. a NAS.")
        self.scan_button = QPushButton("Scan again")
        self.scan_all_button = QPushButton("Scan all")
        self.scan_all_button.setToolTip("Scan all roots again whose disks are connected.")
        self.more_button = QPushButton("More")
        self.more_button.setMenu(QMenu(self))
        layout.addLayout(
            row_of(self.add_button, self.add_remote_button, None, self.scan_button, self.scan_all_button, self.more_button)
        )
        layout.addWidget(self.scans.card)

        self.table = DataTable(
            [
                Column("name", "Root"),
                Column("address", "Folder"),
                Column("files", "Files", format_count, align_right=True),
                Column("bytes", "Size", format_size, align_right=True),
                Column("only_in_cloud", "Only in cloud", format_count, align_right=True),
                Column("last_scan", "Last scan", format_local),
                Column("last_verify", "Verified", lambda moment: format_day(moment) or "never"),
                Column("schedule_text", "Schedule"),
                Column("note", "Note", lambda note: note or ""),
                Column("state", "State"),
            ],
            stretch=["address"],
            empty_text="Loading…",
        )
        self.table.set_row_menu(self._add_root_actions)
        self.welcome = _Welcome()
        self.content = QStackedWidget()
        self.content.addWidget(self.table)
        self.content.addWidget(self.welcome)
        layout.addWidget(self.content, stretch=1)
        self.automatic_scans_bar = AutomaticScansBar(session)
        layout.addWidget(self.automatic_scans_bar)

        self.add_button.clicked.connect(self.add_folder)
        self.welcome.folder_wanted.connect(self.add_folder)
        self.add_remote_button.clicked.connect(self.add_remote_folder)
        self.scan_button.clicked.connect(self.scan_selected_root)
        self.scan_all_button.clicked.connect(self.scan_all_roots)
        self.more_button.menu().aboutToShow.connect(self._fill_more_menu)
        self.table.itemSelectionChanged.connect(self._update_buttons)
        self.table.doubleClicked.connect(lambda: self.show_selected_root())
        session.catalog_changed.connect(self.refresh)
        session.collecting_changed.connect(self._update_buttons)
        self.refresh()

    # --- the list ----------------------------------------------------------------------------

    def refresh(self) -> None:
        def work(db: sqlite3.Connection, report_progress: ReportProgress, should_stop: StopCheck) -> list[dict]:
            # In the background, because a network share can take long to answer.
            return [
                {
                    **summary,
                    "state": describe_state(summary),
                    "schedule_text": describe_schedule(summary["schedule"]) if _can_be_scanned(summary) else "",
                }
                for summary in root_summaries(db)
            ]

        self._refreshing.start(work, self._show_roots, on_failure=lambda error: show_error(self, error))
        self._update_buttons()

    def _show_roots(self, summaries: list[dict]) -> None:
        self._summaries = {summary["name"]: summary for summary in summaries}
        self.table.set_rows(summaries, keys=list(self._summaries))
        self.table.setColumnHidden(CLOUD_COLUMN, not any(summary["only_in_cloud"] for summary in summaries))
        self.table.setColumnHidden(NOTE_COLUMN, not any(summary["note"] for summary in summaries))
        if len(summaries) == 1:
            self.table.selectRow(0)
        self.content.setCurrentWidget(self.table if summaries else self.welcome)
        self._update_buttons()
        if any(SILENT_DISK in summary["state"] for summary in summaries):
            self._look_again_timer.start()

    def selected_root(self) -> dict | None:
        """What is known about the selected root (see root_summaries)."""
        return self._summaries.get(self.table.selected_key())

    def _can_scan(self) -> bool:
        """Scans wait in line for each other, but not for an import, or for the removal of a root."""
        return self.scans.is_running() or not self.session.is_collecting()

    def _update_buttons(self) -> None:
        can_scan = self._can_scan()
        root = self.selected_root()
        for button in (self.add_button, self.add_remote_button, self.welcome.button):
            button.setEnabled(can_scan)
        self.scan_button.setEnabled(can_scan and _can_be_scanned(root))
        self.scan_all_button.setEnabled(can_scan and any(map(_can_be_scanned, self._summaries.values())))
        self.more_button.setEnabled(root is not None)

    def _fill_more_menu(self) -> None:
        menu = self.more_button.menu()
        menu.clear()
        self._add_root_actions(menu, self.table.selected_key())

    def _add_root_actions(self, menu: QMenu, root_name: str) -> None:
        """Everything that can be done with the selected root: for the "More" button and the right-click menu."""
        root = self._summaries[root_name]
        can_scan = self._can_scan()
        idle = not self.session.is_collecting()
        on_this_computer = root["address"] == root["path"] and _can_be_scanned(root)

        def add(text: str, action: Callable[[], None], enabled: bool) -> None:
            menu.addAction(text, lambda: self._carry_out(action)).setEnabled(enabled)

        add("Scan again", self.scan_selected_root, can_scan and _can_be_scanned(root))
        add("Scan with options…", self.scan_with_options, can_scan and _can_be_scanned(root))
        add("Verify every file…", self.verify_selected_root, can_scan and _can_be_scanned(root))
        add("Download from the cloud and scan…", self.download_selected_root, can_scan and on_this_computer and root["only_in_cloud"] > 0)
        add("Folder is somewhere else now…", self.relocate_selected_root, can_scan)
        menu.addSeparator()
        schedule_menu = menu.addMenu("Scan automatically")
        schedule_menu.setEnabled(idle and _can_be_scanned(root))
        for schedule in (None, *SCHEDULES):
            entry: QAction = schedule_menu.addAction(
                describe_schedule(schedule).capitalize(),
                lambda schedule=schedule: self._carry_out(lambda: self.set_schedule(schedule)),
            )
            entry.setCheckable(True)
            entry.setChecked(root["schedule"] == schedule)
        menu.addSeparator()
        add(f"Show in {file_manager_name()}", self.show_selected_root, on_this_computer)
        add("Files that could not be read…", self.show_unreadable_files, root["unreadable"] + root["only_in_cloud"] > 0)
        add("What was skipped…", self.show_skipped, _can_be_scanned(root))
        add("Skipped names…", self.edit_skipped_names, idle)
        add("Export a list of hashes…", self.export_selected_root, True)
        menu.addSeparator()
        add("Rename…", self.rename_selected_root, idle)
        add("Note, e.g. where its disk is…", self.edit_note, idle)
        add("Backup: copies in here are wanted", self.switch_backup, idle)
        menu.actions()[-1].setCheckable(True)
        menu.actions()[-1].setChecked(bool(root["is_backup"]))
        add("Remove from the catalog…", self.remove_selected_root, idle)

    def _carry_out(self, action: Callable[[], None]) -> None:
        """Do something with the selected root. It can be gone: hashtrail on the command line changes the catalog, too."""
        try:
            if self.selected_root() is not None:
                action()
        except HashtrailError as error:
            show_error(self, error)
            self.session.catalog_changed.emit()  # show what is there now

    # --- adding folders ----------------------------------------------------------------------

    def add_folder(self) -> None:
        if not self._can_scan():  # the button is disabled then, but not the shortcut
            show_busy(self)
            return
        chosen = QFileDialog.getExistingDirectory(self, "Choose a folder to scan")
        if chosen:
            self.add_folders([Path(chosen)])

    def add_folders(self, folders: Sequence[Path]) -> None:
        """Scan folders: as new roots, or as parts of the roots they lie in.

        Several new folders at once are named after their folders. A single one is asked about, and
        so is one whose name another root has already, or that contains a root. Nothing is asked
        about a new folder that is in line already, on its own or as part of another one.
        """
        if not self._can_scan():
            show_busy(self)
            return
        requests: list[ScanRequest] = []
        for folder in folders:
            folder = folder.resolve()
            in_line = [*self.scans.unfinished(), *requests]
            with self.session.catalog() as db:
                roots = list_roots(db)
                is_known = find_root_containing(db, folder) is not None
                has_namesake = get_root(db, default_root_name(folder)) is not None
            is_free = not has_namesake and not roots_inside(roots, folder, host=None)
            if is_known:
                requests.append(ScanRequest(str(folder)))
            elif any(folder.is_relative_to(request.address) for request in in_line):
                continue
            elif len(folders) > 1 and is_free:
                taken_names = [*(root.name for root in roots), *_names_and_places(in_line)]
                requests.append(ScanRequest(str(folder), suggest_root_name(folder, taken_names)))
            else:
                dialog = NewRootDialog(self, roots, str(folder), _names_and_places(in_line))
                if dialog.exec():
                    requests.append(_request_from(dialog))
        if requests:
            self.scans.run(requests)

    def add_remote_folder(self) -> None:
        with self.session.catalog() as db:
            roots = list_roots(db)
        dialog = NewRootDialog(self, roots, names_in_line=_names_and_places(self.scans.unfinished()))
        if dialog.exec():
            self.scans.run([_request_from(dialog)])

    # --- scanning ----------------------------------------------------------------------------

    def scan_selected_root(self) -> None:
        root = self.selected_root()
        if _can_be_scanned(root) and self._can_scan():
            self.scans.run([_scan_again(root["address"], root["name"])])

    def scan_with_options(self) -> None:
        root = self.selected_root()
        dialog = ScanOptionsDialog(self, root["name"], root["only_in_cloud"] > 0 and root["address"] == root["path"])
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        part = _part_meant(dialog.part.text(), root)
        options = {
            "jobs": dialog.jobs.value(),
            "stop_after": dialog.stop_after.value(),
            "verify": dialog.verify.isChecked(),
            "download": dialog.from_cloud.isChecked(),
        }
        self.scans.run([_scan_again(f"{root['address'].rstrip('/')}/{part}" if part else root["address"], root["name"], **options)])

    def scan_all_roots(self) -> None:
        """Scan every root that is connected, one after the other."""
        if not self._can_scan():
            return
        catalog = self.session.catalog_path

        def start(roots: RootsToScan) -> None:
            if self.session.catalog_path != catalog:
                return  # another one was opened in the meantime, and these roots don't belong there
            remarks = [f"{root.name}: skipped, because its disk is not connected." for root in roots.not_connected]
            remarks += [
                f"{root.name}: skipped, because its folder doesn't exist anymore. If you deleted it, record that: "
                "select it, and choose “Scan again”."
                for root in roots.gone
            ]
            self.scans.run([_scan_again(root.address, root.name) for root in roots.connected], remarks)

        self.session.run_in_background(  # looking for all the disks can take a moment
            lambda db, report_progress, should_stop: roots_to_scan_again(db),
            on_success=start,
            on_failure=lambda error: show_error(self, error),
        )

    def verify_selected_root(self) -> None:
        root = self.selected_root()
        if confirm(
            self,
            "Verify every file?",
            f"Verifying reads all {plural(root['files'], 'file')} of {root['name']} again "
            f"({format_size(root['bytes'])}), so it takes as long as the first scan.\n\nIt finds files whose content "
            "changed without being saved, e.g. because of a failing disk.",
            "Verify",
        ):
            self.scans.run([_scan_again(root["address"], root["name"], verify=True)])

    def download_selected_root(self) -> None:
        """Also read the files that are only in the cloud. Normal scans never do that."""
        root = self.selected_root()
        if confirm(
            self,
            "Download files from the cloud?",
            f"{plural(root['only_in_cloud'], 'file')} of {root['name']} {'is' if root['only_in_cloud'] == 1 else 'are'} only in the "
            "cloud, and not on this Mac. To know what is in them, hashtrail has to read them, so macOS downloads them.\n\n"
            "That can take long, and they take space on this Mac after that. If there isn't enough, nothing is downloaded.",
            "Download and scan",
        ):
            self.scans.run([_scan_again(root["address"], root["name"], download=True)])

    def relocate_selected_root(self) -> None:
        """The root's files are in another folder now, e.g. because the disk has another name."""
        root = self.selected_root()
        chosen = QFileDialog.getExistingDirectory(self, f"Where are the files of {root['name']} now?")
        if chosen:
            self.scans.run([_scan_again(chosen, root["name"], allow_relocation=True)])

    # --- managing a root ---------------------------------------------------------------------

    def show_selected_root(self) -> None:
        root = self.selected_root()
        if root is not None:
            show_place(self, self.session, Location(root["name"], Path(root["path"]), ""))

    def show_unreadable_files(self) -> None:
        name = self.table.selected_key()
        with self.session.catalog() as db:
            problems = list_unreadable(db, require_root(db, name).id)
        show_unreadable_files(self, [UnreadablePath(location(name, problem.path), problem.reason) for problem in problems])

    def set_schedule(self, schedule: str | None) -> None:
        """Let the selected root be scanned every day, week or month, or only when asked to (None)."""
        with self.session.catalog() as db, catalog_lock(db):
            set_root_schedule(db, require_root(db, self.table.selected_key()), schedule)
        self.session.catalog_changed.emit()
        self.automatic_scans_bar.schedule_changed()
        self.automatic_scans.look_soon()  # it can be due already

    def show_skipped(self) -> None:
        """E.g. if a NAS counts more files than hashtrail."""
        with self.session.catalog() as db:
            root = require_root(db, self.table.selected_key())
        self.skipped_dialog.ask(root.name, can_look=not root.is_remote)

    def edit_skipped_names(self) -> None:
        with self.session.catalog() as db:
            root = require_root(db, self.table.selected_key())
            dialog = SkippedNamesDialog(self, root.name, ExcludeRules.from_text(root.excludes))
            if dialog.exec():
                self._change_catalog(set_root_excludes, root, dialog.skipped_names.rules().to_text())

    def export_selected_root(self) -> None:
        export_with_dialog(self, self.session, self.table.selected_key())

    def rename_selected_root(self) -> None:
        old_name = self.table.selected_key()
        new_name, accepted = QInputDialog.getText(self, "Rename", f"A new name for {old_name}:", text=old_name)
        new_name = new_name.strip()
        if accepted and new_name != old_name:
            with self.session.catalog() as db:
                root = require_root(db, old_name)
            self._change_catalog(rename_root, root, new_name)

    def edit_note(self) -> None:
        """What the user wants to know about a root, e.g. where its disk is."""
        with self.session.catalog() as db:
            root = require_root(db, self.table.selected_key())
        question = (
            f"A note about {root.name}, e.g. “the blue one, in the drawer”.\n"
            "It is shown whenever this disk is needed, but isn't connected."
        )
        note, accepted = QInputDialog.getText(self, "Note", question, text=root.note or "")
        if accepted and note.strip() != (root.note or ""):
            self._change_catalog(set_root_note, root, note)

    def switch_backup(self) -> None:
        """Copies in a backup are wanted: the lists of duplicates and of similar folders leave them out."""
        with self.session.catalog() as db:
            root = require_root(db, self.table.selected_key())
        self._change_catalog(set_root_backup, root, not root.is_backup)

    def remove_selected_root(self) -> None:
        """Remove it from the catalog, if the user agrees. The files stay."""
        root = self.selected_root()
        if not confirm(
            self,
            f"Remove {root['name']} from the catalog?",
            f"The catalog forgets {root['name']} ({plural(root['files'], 'file')}). The files themselves are not "
            f"touched: they stay in {root['address']}.\n\nIts history is kept: a copy of the whole catalog, as it is "
            "now, is saved next to it.",
            "Remove",
        ):
            return
        if self.session.is_collecting():  # an automatic scan can have begun while the question was on the screen
            show_busy(self)
            return

        def work(db: sqlite3.Connection, report_progress: ReportProgress, should_stop: StopCheck) -> Path | None:
            # Runs in the background: it can take a while.
            with catalog_lock(db):
                return forget_root(db, require_root(db, root["name"]))

        def show_result(copy: Path | None) -> None:
            history = f" Its history is in {copy.name}: see it with “Open other catalog…”." if copy else ""
            self.scans.card.show_result(f"{root['name']} was removed", f"Its files were not touched.{history}")
            self.session.catalog_changed.emit()

        def show_failure(error: Exception) -> None:
            self.scans.card.show_result(f"{root['name']} was not removed", error_text(error), "bad")
            self.session.catalog_changed.emit()

        self.scans.card.start(f"Removing {root['name']} from the catalog", can_be_cancelled=False)
        self.session.run_in_background(work, on_success=show_result, on_failure=show_failure, collects=True)

    def _change_catalog(self, change: Callable[..., object], *arguments: Any) -> None:
        """Make a quick change to a root, such as `rename_root(db, root, new_name)`."""
        try:
            with self.session.catalog() as db, catalog_lock(db):
                change(db, *arguments)
        except HashtrailError as error:
            show_error(self, error)
        else:
            self.session.catalog_changed.emit()


class _Welcome(QFrame):
    """Shown instead of the list as long as the catalog is empty: how to begin."""

    folder_wanted = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.setObjectName("Card")
        title = QLabel("Start with a folder")
        title.setObjectName("CardValue")
        self.button = primary_button("Choose a folder…")
        self.button.clicked.connect(self.folder_wanted)
        steps = hint_label(
            "1.  Scan the folders, disks and NAS shares you want to compare. hashtrail reads each file once and "
            "remembers its hash.\n\n"
            "2.  Look at “Duplicates” and “Similar folders” to see what exists more than once.\n\n"
            "3.  Before you delete a folder, “Backup check” tells you whether everything in it also exists "
            "somewhere else.\n\n"
            "hashtrail never changes or deletes your files."
        )
        steps.setMaximumWidth(560)
        column = QVBoxLayout()
        column.setSpacing(16)
        column.addWidget(title)
        column.addWidget(steps)
        drag_hint = hint_label("or drag folders into this window")
        drag_hint.setWordWrap(False)
        column.addLayout(row_of(self.button, drag_hint, None, spacing=14))
        centered = row_of(None)
        centered.addLayout(column)
        centered.addStretch()
        layout = QVBoxLayout(self)
        layout.addStretch()
        layout.addLayout(centered)
        layout.addStretch()


def _can_be_scanned(root: dict | None) -> bool:
    """Imported roots only exist in manifests: there is no folder to scan."""
    return root is not None and root["host"] is not None


def _scan_again(address: str, root_name: str, **options: Any) -> ScanRequest:
    """A scan of a root that is in the catalog already. (Another program can remove it before it is its turn.)"""
    return ScanRequest(address, root_name, root_must_exist=True, **options)


def _part_meant(text: str, root: dict) -> str:
    """The folder in a root that somebody has typed, or pasted from elsewhere: Photos/2024, nas:Photos/2024 or /Volumes/nas/Photos/2024."""
    part = text.strip().rstrip("/") + "/"
    for beginning in (f"{root['name']}:", f"{root['address'].rstrip('/')}/", f"{root['path'].rstrip('/')}/"):
        if part.startswith(beginning):
            part = part.removeprefix(beginning)
            break
    return part.strip("/")


def _names_and_places(requests: Sequence[ScanRequest]) -> dict[str, str]:
    """The names of roots that are going to be scanned, and where these are."""
    return {request.root_name: request.address for request in requests if request.root_name is not None}


def _request_from(dialog: NewRootDialog) -> ScanRequest:
    moved_root, download = dialog.moved_root(), dialog.from_cloud.isChecked()
    if moved_root is not None:
        return _scan_again(dialog.address(), moved_root.name, allow_relocation=True, download=download)
    if dialog.known_root() is not None:
        return ScanRequest(dialog.address(), download=download)
    return ScanRequest(dialog.address(), dialog.root_name() or None, excludes=dialog.skipped_names.rules(), download=download)
