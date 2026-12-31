"""The main window: navigation on the left, the chosen page on the right, menus and shortcuts."""

import os
import sqlite3
from collections.abc import Callable
from pathlib import Path

import structlog
from PyQt6.QtCore import QSettings, Qt, QTimer
from PyQt6.QtGui import QAction, QCloseEvent, QDragEnterEvent, QDropEvent, QKeySequence
from PyQt6.QtWidgets import (
    QApplication,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from hashtrail import __version__, finder_actions, notifications
from hashtrail.backups import describe_last_backup
from hashtrail.errors import HashtrailError
from hashtrail.gui.automatic_backups import AutomaticBackups
from hashtrail.gui.backups_dialog import BackupsDialog
from hashtrail.gui.copy_dialog import CopyDialog
from hashtrail.gui.dialogs import confirm, show_busy, show_error
from hashtrail.gui.discard_dialogs import DiscardDialog, DiscardsDialog
from hashtrail.gui.jobs import ReportProgress
from hashtrail.gui.log_view import ActivityLog, GuiLogHandler
from hashtrail.gui.pages.backup_check_page import BackupCheckPage
from hashtrail.gui.pages.cleanup_page import CleanupPage
from hashtrail.gui.pages.compare_page import ComparePage
from hashtrail.gui.pages.duplicates_page import DuplicatesPage
from hashtrail.gui.pages.find_file_page import FindFilePage
from hashtrail.gui.pages.history_page import HistoryPage
from hashtrail.gui.pages.import_page import ImportPage
from hashtrail.gui.pages.logs_page import LogsPage
from hashtrail.gui.pages.roots_page import RootsPage
from hashtrail.gui.pages.similar_folders_page import SimilarFoldersPage
from hashtrail.gui.rebuild_dialog import RebuildDialog
from hashtrail.gui.retire_dialog import RetireDialog
from hashtrail.gui.requests import ADD, CHECK, COMPARE, WHERE, Request, RequestInbox
from hashtrail.gui.session import Session
from hashtrail.gui.widgets import dropped_paths, set_tone
from hashtrail.logging_setup import configure_logging
from hashtrail.settings import log_file_for
from hashtrail.steps import StopCheck

log = structlog.get_logger(__name__)

MINIMUM_WIDTH = 1180  # in a narrower window, tables with many columns can't be read, e.g. the history
ABOUT = f"""<b>hashtrail {__version__}</b>
<p>Finds duplicate files and folders on all your disks, and checks whether a folder can be deleted without losing
anything. It never changes or deletes your files.</p>
<p>Based on an older tool. Extended and improved by Claude Code, the AI coding agent by Anthropic.</p>"""


class MainWindow(QMainWindow):
    """`settings` is where the window's size and place are remembered; None: they aren't."""

    def __init__(self, catalog_path: Path, settings: QSettings | None = None):
        super().__init__()
        self.setWindowTitle("hashtrail")
        self.resize(1240, 800)
        self.setMinimumWidth(MINIMUM_WIDTH)
        self.setAcceptDrops(True)
        self._settings = settings

        self.first_catalog = catalog_path
        self.session = Session(catalog_path)
        self._log_handler = GuiLogHandler()
        self._start_logging()
        self.automatic_backups = AutomaticBackups(self.session)
        self.backups_dialog = BackupsDialog(self, self.session, self.automatic_backups)
        self.backups_dialog.catalog_wanted.connect(self.open_catalog)
        self.copy_dialog = CopyDialog(self, self.session)
        self.rebuild_dialog = RebuildDialog(self, self.session)
        self.retire_dialog = RetireDialog(self, self.session)
        self.discard_dialog = DiscardDialog(self, self.session)
        self.discards_dialog = DiscardsDialog(self, self.session)
        self.session.discarding_wanted.connect(self.discard_dialog.ask)
        self.discard_dialog.list_wanted.connect(self._show_discards)
        self.discards_dialog.marking_wanted.connect(self._mark_something)

        self.roots_page = RootsPage(self.session)
        self.duplicates_page = DuplicatesPage(self.session)
        self.similar_folders_page = SimilarFoldersPage(self.session)
        self.compare_page = ComparePage(self.session)
        self.backup_check_page = BackupCheckPage(self.session)
        self.cleanup_page = CleanupPage(self.session)
        self.find_file_page = FindFilePage(self.session)
        self.history_page = HistoryPage(self.session)
        self.logs_page = LogsPage(self.session)
        self.import_page = ImportPage(self.session)
        self._pages = {
            "Roots": self.roots_page,
            "Duplicates": self.duplicates_page,
            "Similar folders": self.similar_folders_page,
            "Compare folders": self.compare_page,
            "Backup check": self.backup_check_page,
            "Clean up": self.cleanup_page,
            "Find a file": self.find_file_page,
            "History": self.history_page,
            "Logs": self.logs_page,
            "Import": self.import_page,
        }

        self.page_stack = QStackedWidget()
        self.navigation = QListWidget()
        self.navigation.setObjectName("Navigation")
        for title, page in self._pages.items():
            self.page_stack.addWidget(page)
            self.navigation.addItem(title)
        self.navigation.currentRowChanged.connect(self.page_stack.setCurrentIndex)
        self.navigation.setCurrentRow(0)
        self.similar_folders_page.check_wanted.connect(self.check_folder)
        self.duplicates_page.check_wanted.connect(self.check_folder)
        self.compare_page.check_wanted.connect(self.check_folder)
        self.similar_folders_page.comparison_wanted.connect(self.compare_folders)
        self.duplicates_page.details_wanted.connect(self.look_up_file)
        for page in (self.duplicates_page, self.similar_folders_page, self.backup_check_page.folder_tab):
            page.cleanup_wanted.connect(self.clean_up_folder)
        self.backup_check_page.folder_tab.copying_wanted.connect(self.copy_dialog.ask)
        self.similar_folders_page.copying_wanted.connect(lambda folder, target: self.copy_dialog.ask(folder, target=target))
        self.backup_check_page.disks_tab.retiring_wanted.connect(self.retire_dialog.ask)
        self.retire_dialog.copying_wanted.connect(lambda folder, without_roots: self.copy_dialog.ask(folder, without_roots=without_roots))
        self.backup_check_page.lost_tab.rebuilding_wanted.connect(self.rebuild_dialog.ask)
        self.history_page.rebuilding_wanted.connect(self.rebuild_dialog.ask)
        self.history_page.log_wanted.connect(self.show_scan_in_log)
        self.history_page.unreadable_wanted.connect(self.show_unreadable_in_log)

        # The activity log sits below the pages; the splitter lets the user resize it.
        self.activity_panel = self._make_activity_panel()
        self.activity_panel.hide()
        content = QSplitter(Qt.Orientation.Vertical)
        content.addWidget(self.page_stack)
        content.addWidget(self.activity_panel)
        content.setStretchFactor(0, 4)
        content.setStretchFactor(1, 1)

        central = QWidget()
        central.setObjectName("Content")
        layout = QHBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._make_sidebar())
        layout.addWidget(content, stretch=1)
        self.setCentralWidget(central)
        self._make_menus()
        self._restore_window()
        self._requests = RequestInbox(self, catalog_path)
        self._requests.received.connect(self.carry_out)

    # --- parts of the window -----------------------------------------------------------------

    def _make_sidebar(self) -> QWidget:
        """The left part of the window: the names of the pages, and which catalog is open."""
        sidebar = QWidget()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(210)
        title = QLabel("hashtrail")
        title.setObjectName("AppTitle")
        self._catalog_label = QLabel()
        self._catalog_label.setObjectName("SidebarFooter")
        self._catalog_label.setWordWrap(True)
        self.backups_link = QPushButton()
        self.backups_link.setObjectName("SidebarLink")
        self.backups_link.setCursor(Qt.CursorShape.PointingHandCursor)
        self.backups_link.setToolTip("Backups of the catalog and the log")
        self.backups_link.clicked.connect(self.backups_dialog.open)
        other_catalog_button = QPushButton("Open other catalog…")
        other_catalog_button.setObjectName("SidebarButton")
        other_catalog_button.clicked.connect(self.choose_catalog)

        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        layout.addWidget(title)
        layout.addWidget(self.navigation, stretch=1)
        layout.addWidget(self._catalog_label)
        layout.addWidget(self.backups_link)
        layout.addWidget(other_catalog_button)
        self._show_catalog_name()
        self._show_last_backup()
        self.automatic_backups.changed.connect(self._show_last_backup)
        return sidebar

    def _make_activity_panel(self) -> QWidget:
        panel = QWidget()
        panel.setObjectName("Page")
        title = QLabel("Activity")
        title.setObjectName("SectionTitle")
        self.activity_log = ActivityLog(self._log_handler)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(32, 4, 32, 16)
        layout.addWidget(title)
        layout.addWidget(self.activity_log)
        return panel

    def _make_menus(self) -> None:
        """The menus "Roots" and "View", with their shortcuts."""
        def add(menu: QMenu, text: str, action: Callable[[], None], shortcut: str) -> QAction:
            entry = menu.addAction(text, action)
            entry.setShortcut(QKeySequence(shortcut))  # "Ctrl" is the Command key on a Mac
            return entry

        roots_menu = self.menuBar().addMenu("Roots")
        add(roots_menu, "Add folder…", self._on_roots_page(self.roots_page.add_folder), "Ctrl+N")
        add(roots_menu, "Scan again", self._on_roots_page(self.roots_page.scan_selected_root), "Ctrl+R")
        add(roots_menu, "Scan all", self._on_roots_page(self.roots_page.scan_all_roots), "Ctrl+Shift+R")
        roots_menu.addSeparator()
        add(roots_menu, "Open other catalog…", self.choose_catalog, "Ctrl+O")
        self.backups_action = add(roots_menu, "Backups of the catalog…", self.backups_dialog.open, "Ctrl+B")
        roots_menu.addAction("Discarded on purpose…", self.discards_dialog.ask)
        self.notifications_action = roots_menu.addAction("Notifications about problems", self._switch_notifications)
        self.notifications_action.setCheckable(True)
        self.notifications_action.setVisible(notifications.is_possible())
        self._show_notifications_state()
        self.finder_action = roots_menu.addAction("Entries in the menu of the Finder", self._switch_finder_actions)
        self.finder_action.setCheckable(True)
        self.finder_action.setChecked(finder_actions.are_on())
        self.finder_action.setVisible(finder_actions.is_possible())
        if finder_actions.are_on():  # hashtrail can be somewhere else than when they were switched on
            self._in_background(finder_actions.update_if_needed)

        view_menu = self.menuBar().addMenu("View")
        for number, (title, page) in enumerate(self._pages.items(), start=1):
            add(view_menu, title, lambda page=page: self.show_page(page), f"Ctrl+{number % 10}")  # the tenth has a 0
        view_menu.addSeparator()
        self.activity_action = add(view_menu, "Activity log", self._toggle_activity, "Ctrl+L")
        self.activity_action.setCheckable(True)
        about_action = view_menu.addAction("About hashtrail", lambda: QMessageBox.about(self, "About hashtrail", ABOUT))
        about_action.setMenuRole(QAction.MenuRole.AboutRole)  # a Mac shows it in the menu with the name of the app

    def _show_discards(self) -> None:
        """One dialog after the other: a Mac shows them as sheets of the window, and there can only be one."""
        self.discard_dialog.close()
        self.discards_dialog.ask()

    def _mark_something(self, what: str) -> None:
        self.discards_dialog.close()
        self.discard_dialog.ask(what)

    def _show_notifications_state(self) -> None:
        self.notifications_action.setChecked(notifications.are_on(self.first_catalog))

    def _switch_notifications(self) -> None:
        """If they are switched on, macOS shows one right away: then the user sees whether it allows that."""
        catalog, is_on = self.first_catalog, self.notifications_action.isChecked()  # never a backup that is only looked at

        def work(db: sqlite3.Connection, report_progress: ReportProgress, should_stop: StopCheck) -> bool:  # runs in the background
            notifications.switch(catalog, is_on)
            return notifications.show_example() if is_on else True

        def fail(error: Exception) -> None:
            show_error(self, error)
            self._show_notifications_state()

        def finish(was_shown: bool) -> None:
            if not was_shown:
                show_error(self, HashtrailError("macOS didn't show a notification. The reason is in the log."))

        self.session.run_in_background(work, on_success=finish, on_failure=fail)

    def _switch_finder_actions(self) -> None:
        """Add the entries to the menu of the Finder, or remove them."""
        # They stay for a long time. So they are never about a backup or another catalog that is only open to look at it.
        catalog, is_on = self.first_catalog, self.finder_action.isChecked()

        def show_state() -> None:
            self.finder_action.setChecked(finder_actions.are_on())

        def explain() -> None:
            show_state()
            if is_on:
                titles = "\n".join(f"•  {action.title}" for action in finder_actions.ACTIONS)
                QMessageBox.information(
                    self,
                    "hashtrail",
                    f"Right-click a file or folder in the Finder, then Quick Actions:\n\n{titles}\n\nTo compare, select two folders "
                    "first. If the entries aren't there: System Settings > Keyboard > Keyboard Shortcuts > Services > Files and Folders.",
                )

        self._in_background(lambda: finder_actions.switch_on(catalog) if is_on else finder_actions.switch_off(), explain, show_state)

    def _in_background(
        self, action: Callable[[], None], on_success: Callable[[], None] = lambda: None, on_failure: Callable[[], None] = lambda: None
    ) -> None:
        """Do something that has nothing to do with the catalog, but can take a moment."""

        def fail(error: Exception) -> None:
            show_error(self, error)
            on_failure()

        self.session.run_in_background(
            lambda db, report_progress, should_stop: action(), on_success=lambda result: on_success(), on_failure=fail
        )

    def _on_roots_page(self, action: Callable[[], None]) -> Callable[[], None]:
        """The same action, but the page "Roots" is shown first: that is where its results appear."""

        def show_page_and_act() -> None:
            self.show_page(self.roots_page)
            action()

        return show_page_and_act

    def _toggle_activity(self) -> None:
        self.activity_panel.setVisible(self.activity_action.isChecked())

    # --- going to a page ---------------------------------------------------------------------

    def show_page(self, page: QWidget) -> None:
        self.navigation.setCurrentRow(self.page_stack.indexOf(page))

    def check_folder(self, folder: str) -> None:
        """Answer on the page "Backup check" whether a folder can be deleted."""
        self.show_page(self.backup_check_page)
        self.backup_check_page.check_folder(folder)

    def compare_folders(self, folder_a: str, folder_b: str) -> None:
        """Show on the page "Compare folders" what is different in these two."""
        self.show_page(self.compare_page)
        self.compare_page.look_up(folder_a, folder_b)

    def clean_up_folder(self, folder: str, keep: str) -> None:
        """Show on the page "Clean up" what could go from a folder, if there is a copy in `keep` ("": anywhere else)."""
        self.show_page(self.cleanup_page)
        self.cleanup_page.look_up(folder, keep)

    def look_up_file(self, file: str) -> None:
        """Show on the page "Find a file" where else a file is."""
        self.show_page(self.find_file_page)
        self.find_file_page.look_up(file)

    def show_scan_in_log(self, scan_id: int) -> None:
        """Show on the page "Logs" what was logged during a scan."""
        self.show_page(self.logs_page)
        self.logs_page.look_up(f"scan_id={scan_id}")

    def show_unreadable_in_log(self, scan_id: int, counts_cloud_files: bool) -> None:
        """Show on the page "Logs" which files a scan could not read, and why."""
        self.show_page(self.logs_page)
        self.logs_page.look_up_unreadable(scan_id, counts_cloud_files)

    def carry_out(self, request: Request) -> None:
        """Do what somebody has asked for outside of the window, e.g. in the menu of the Finder."""
        if QApplication.activeModalWidget() is not None:  # a question is on the screen: first things first
            QTimer.singleShot(500, lambda: self.carry_out(request))
            return
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.show()
        self.raise_()
        self.activateWindow()
        if self.session.shows_other_catalog():  # e.g. an old copy: nobody asks about that one from outside
            if not self.open_catalog(self.first_catalog):
                return  # something is being scanned with the other one, and the user was told to wait
        paths = list(request.paths)
        if not paths:
            return
        if request.action == WHERE:
            self.look_up_file(paths[0])
        elif request.action == CHECK:
            self.check_folder(paths[0])
        elif request.action == COMPARE:
            if len(paths) > 1:
                self.compare_folders(paths[0], paths[1])
            else:
                self.show_page(self.compare_page)
                self.compare_page.wait_for_second_folder(paths[0])
        elif request.action == ADD:
            self._on_roots_page(lambda: self.roots_page.add_folders([Path(path) for path in paths]))()
        else:
            self.receive([Path(path) for path in paths])

    # --- dropping files and folders ----------------------------------------------------------

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        self.receive(dropped_paths(event))

    def receive(self, paths: list[Path]) -> None:
        """Dropped folders are scanned, a dropped file is looked up. (Some pages have another use for them.)"""
        folders = [path for path in paths if path.is_dir()]
        if folders:
            self._on_roots_page(lambda: self.roots_page.add_folders(folders))()
        elif paths:
            self.look_up_file(str(paths[0]))

    # --- catalog -----------------------------------------------------------------------------

    def choose_catalog(self) -> None:
        """Open another catalog file, or create a new one."""
        if self.session.is_collecting():
            show_busy(self)
            return
        chosen, _ = QFileDialog.getSaveFileName(
            self,
            "Open or create a catalog",
            str(self.session.catalog_path),
            "Catalogs (*.db);;All files (*)",
            options=QFileDialog.Option.DontConfirmOverwrite,  # an existing file is opened, not replaced
        )
        if chosen:
            self.open_catalog(Path(chosen), may_be_new=True)

    def open_catalog(self, path: Path, may_be_new: bool = False) -> bool:
        """Show another catalog. If that isn't possible, say why, stay with this one, and return False."""
        try:
            self.session.open_other_catalog(path, may_be_new)
        except (HashtrailError, sqlite3.Error) as error:
            show_error(self, error)
            return False
        self._start_logging()
        self._show_catalog_name()
        self._show_last_backup()
        self.backups_action.setEnabled(not self.session.shows_other_catalog())
        return True

    def _start_logging(self) -> None:
        """Log to the terminal, to the JSON file next to the catalog, and to the activity panel."""
        configure_logging(log_file_for(self.session.catalog_path), extra_handlers=[self._log_handler])

    def _show_catalog_name(self) -> None:
        """A backup has the same name as the catalog itself, but it is in another folder. So that is shown, too."""
        path = self.session.catalog_path
        is_other = self.session.shows_other_catalog()
        self._catalog_label.setText(f"Other catalog\n{path.parent.name}/{path.name}" if is_other else f"Catalog\n{path.name}")
        self._catalog_label.setToolTip(str(path))

    def _show_last_backup(self) -> None:
        """There are no backups of a catalog that is only opened to look at it."""
        text, has_problem = describe_last_backup(self.session.catalog_path)
        self.backups_link.setText(text)
        set_tone(self.backups_link, "bad" if has_problem else "neutral")
        self.backups_link.setVisible(not self.session.shows_other_catalog())

    # --- opening and closing the window ------------------------------------------------------

    def _restore_window(self) -> None:
        """Open the window where and how it was closed the last time."""
        if self._settings is None:
            return
        geometry = self._settings.value("geometry")
        if geometry is not None:
            self.restoreGeometry(geometry)
        if self._settings.value("activity_visible", False, type=bool):
            self.activity_action.setChecked(True)
            self._toggle_activity()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.session.is_collecting() and not confirm(
            self,
            "Stop and quit?",
            "A scan or import is still running. Everything read so far is kept, and the next scan continues from "
            "there.",
            "Stop and quit",
        ):
            event.ignore()
            return
        self.roots_page.automatic_scans.stop()
        self.automatic_backups.stop()
        self._requests.close()
        if self._settings is not None:
            self._settings.setValue("geometry", self.saveGeometry())
            self._settings.setValue("activity_visible", self.activity_action.isChecked())
            self._settings.sync()
        if not self.session.stop_all_jobs():
            log.warning("gui.job_hangs")
            os._exit(1)  # the catalog doesn't mind: it is as after a crash, so the next scan goes on from there
        event.accept()
