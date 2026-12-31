"""Tests of the GUI, run without a screen (Qt's "offscreen" platform).

Skipped if PyQt6 (the `gui` extra) is not installed.
"""

import gc
import os
import re
import shutil
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from itertools import product
from pathlib import Path
from types import SimpleNamespace

import pytest
import structlog

pytest.importorskip("PyQt6.QtWidgets", reason="the GUI extra (PyQt6) is not installed")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QMimeData, QPointF, QSettings, Qt, QTimer, QUrl  # noqa: E402  (needs the platform set first)
from PyQt6.QtGui import QDragEnterEvent, QDropEvent, QFont, QFontMetrics  # noqa: E402
from PyQt6.QtWidgets import QAbstractButton, QApplication, QComboBox, QDialog, QFileDialog, QInputDialog, QMenu, QMessageBox, QWidget  # noqa: E402

from hashtrail import __version__  # noqa: E402
from hashtrail.analysis import disk_risks  # noqa: E402
from hashtrail.analysis.comparing import Comparison, Difference  # noqa: E402
from hashtrail.analysis.structure import Structure  # noqa: E402
from hashtrail.catalog import roots  # noqa: E402
from hashtrail.catalog.database import open_catalog  # noqa: E402
from hashtrail.catalog.roots import forget_root, list_roots, require_root  # noqa: E402
from hashtrail.catalog.unreadable import UnreadablePath  # noqa: E402
from hashtrail.errors import HashtrailError  # noqa: E402
from hashtrail.mounted_disks import DiskBehind  # noqa: E402
from hashtrail.gui import app, copy_dialog, dialogs, discard_dialogs, log_view, main_window, rebuild_dialog, retire_dialog, scan_runner, session, skipped_dialog, widgets  # noqa: E402
from hashtrail.gui.main_window import MainWindow  # noqa: E402
from hashtrail.scan.scanner import scan_address  # noqa: E402
from hashtrail.gui.new_root_dialog import NewRootDialog  # noqa: E402
from hashtrail.gui.pages import backup_check_page, cleanup_page, compare_page, find_file_page, roots_page, similar_folders_page  # noqa: E402
from hashtrail.gui.pages.roots_page import _part_meant  # noqa: E402
from hashtrail.gui.root_dialogs import ScanOptionsDialog, SkippedNamesDialog, show_unreadable_files  # noqa: E402
from hashtrail.gui.scan_runner import ScanRequest  # noqa: E402
from hashtrail.gui.tables import DataTable, PlacePainter  # noqa: E402
from hashtrail.importing.manifest import import_manifests  # noqa: E402
from hashtrail.output import Column  # noqa: E402
from hashtrail.remote import connection  # noqa: E402
from hashtrail.scan import hashing, results  # noqa: E402
from hashtrail.scan.excludes import ExcludeRules  # noqa: E402
from hashtrail.scan.results import ScanCancelled  # noqa: E402
from hashtrail.steps import tell  # noqa: E402
from hashtrail.timestamps import format_day  # noqa: E402

from helpers import (  # noqa: E402
    catalog_state,
    copy_folder,
    let_days_pass,
    move_to_cloud,
    scan_tree,
    set_mtime,
    sha256,
    simulate_cloud,
    unplug,
    write_files,
)


@pytest.fixture(autouse=True)
def no_unexpected_dialogs(monkeypatch):
    """A dialog would wait for a click forever. Tests replace those they expect; any other one is an error."""
    shown = []
    for kind in ("information", "warning", "critical"):
        monkeypatch.setattr(QMessageBox, kind, lambda parent, title, text: shown.append(text))
    monkeypatch.setattr(QMessageBox, "exec", lambda box: shown.append(box.text()))
    monkeypatch.setattr(QDialog, "exec", lambda dialog: shown.append(dialog.windowTitle()))
    yield
    assert not shown


def wait_until(condition, timeout=10.0):
    """Let Qt deliver its events (e.g. results of background jobs) until `condition()` is true."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        QApplication.processEvents()
        time.sleep(0.005)


def wait_for_quiet(window):
    """Wait until no background job is running anymore."""
    wait_until(lambda: not window.session.is_busy())


def column_texts(table, column=0) -> list[str]:
    return [table.item(row, column).text() for row in range(table.rowCount())]


def column_titled(table, title) -> list[str]:
    titles = [table.horizontalHeaderItem(column).text() for column in range(table.columnCount())]
    return column_texts(table, titles.index(title))


def menu_texts(menu) -> list[str]:
    return [action.text() for action in menu.actions() if action.isEnabled() and action.text()]


@pytest.fixture
def window(qt_app, tmp_path):
    """The main window on a catalog with one scanned root: two copies of one content."""
    data = tmp_path / "data"
    write_files(data, {"a.txt": "same", "b/c.txt": "same", "d.txt": "other"})
    catalog = tmp_path / "catalog.db"
    db = open_catalog(catalog)
    scan_tree(db, data.resolve(), "data")
    db.close()

    window = MainWindow(catalog)
    wait_for_quiet(window)
    yield window
    window.session.stop_all_jobs()  # so closing doesn't ask about running jobs
    window.close()


def scan_again(window):
    """Scan the (only) root "data" with the button."""
    window.roots_page.table.select_key("data")
    window.roots_page.scan_selected_root()
    assert window.roots_page.scans.is_running()
    wait_for_quiet(window)


def test_all_tests_share_one_application():
    """A second QApplication would crash other tests now and then: see `qt_app` in conftest.py."""
    creates_one = "QApplication" + "(["
    files = Path(__file__).parent.glob("*.py")
    assert [file.name for file in files if creates_one in file.read_text(encoding="utf-8")] == ["conftest.py"]


# --- roots: the list and scanning ----------------------------------------------------------


def test_roots_page_lists_the_roots(window):
    table = window.roots_page.table
    assert column_texts(table, 0) == ["data"] and column_texts(table, 2) == ["3"]


def test_empty_catalog_explains_how_to_begin(qt_app, tmp_path):
    window = MainWindow(tmp_path / "new.db")
    wait_for_quiet(window)
    page = window.roots_page
    assert page.content.currentWidget() is page.welcome
    write_files(tmp_path / "first", {"a.txt": "a"})
    page.scans.run([ScanRequest(str(tmp_path / "first"))])
    wait_for_quiet(window)
    assert page.content.currentWidget() is page.table and column_texts(page.table) == ["first"]
    window.close()


def test_scan_updates_roots_history_and_activity(window, tmp_path):
    write_files(tmp_path / "data", {"new.txt": "new"})
    scan_again(window)
    assert "data is scanned\n1 new, 3 unchanged files" in window.roots_page.scans.card.text()
    assert column_texts(window.roots_page.table, 2) == ["4"]
    assert window.roots_page.table.selected_key() == "data"  # still selected, for the next action
    assert window.history_page.table.rowCount() == 2
    wait_until(lambda: "scan.finished" in window.activity_log.toPlainText())


def test_scans_wait_in_line_for_each_other(window, tmp_path, monkeypatch):
    monkeypatch.setattr(NewRootDialog, "exec", lambda dialog: True)  # takes the suggested names
    page = window.roots_page
    for place in ("usb1", "usb2"):
        write_files(tmp_path / place / "Bilder", {f"{place}.jpg": place})
    page.table.select_key("data")
    page.scan_selected_root()
    page.scan_selected_root()  # it is in line already, so it isn't scanned twice
    window.receive([tmp_path / "usb1/Bilder"])
    window.receive([tmp_path / "usb2/Bilder"])
    window.receive([tmp_path / "usb2/Bilder"])  # dropped again, because it isn't in the table yet
    assert "Scanning data (2 more to come)" in page.scans.card.text()
    wait_for_quiet(window)
    assert column_texts(page.table) == ["Bilder", "data", "usb2-Bilder"]
    assert "3 roots are scanned" in page.scans.card.text()


def test_scans_and_imports_exclude_each_other(window, tmp_path, monkeypatch):
    roots, importing = window.roots_page, window.import_page
    (tmp_path / "old.sha256").write_text(f"{sha256('x').hex()}  x.txt\n")
    importing.add_files([str(tmp_path / "old.sha256")])
    importing.root_choice.setCurrentText("old")
    importing.prefix.setText(".")
    assert importing.import_button.isEnabled()

    roots.table.select_key("data")
    roots.scan_selected_root()
    assert not importing.import_button.isEnabled() and roots.scan_button.isEnabled()
    assert "Rename…" not in menu_texts(roots.table.row_menu(0))
    wait_for_quiet(window)
    assert importing.import_button.isEnabled()

    import_can_finish = threading.Event()
    window.session.run_in_background(lambda *arguments: import_can_finish.wait(5), print, print, collects=True)
    for button in (roots.add_button, roots.scan_button, roots.scan_all_button, importing.import_button):
        assert not button.isEnabled()
    pages_that_said_so = []
    monkeypatch.setattr(roots_page, "show_busy", pages_that_said_so.append)
    window.receive([tmp_path])
    assert pages_that_said_so == [roots]
    import_can_finish.set()
    wait_for_quiet(window)
    for button in (roots.add_button, roots.scan_button, roots.scan_all_button, importing.import_button):
        assert button.isEnabled()


def test_scan_all_is_about_the_catalog_in_which_it_was_chosen(window, tmp_path, monkeypatch):
    other = tmp_path / "other.db"
    open_catalog(other).close()
    look, may_answer = roots_page.roots_to_scan_again, threading.Event()
    monkeypatch.setattr(roots_page, "roots_to_scan_again", lambda db: (look(db), may_answer.wait(10))[0])
    window.roots_page.scan_all_roots()
    window.session.open_other_catalog(other)  # while a network share still hasn't answered
    may_answer.set()
    wait_for_quiet(window)
    with window.session.catalog() as db:
        assert list_roots(db) == []


def test_scanning_again_does_not_bring_back_a_removed_root(window):
    with window.session.catalog() as db:  # on the command line; the window doesn't know it yet
        forget_root(db, require_root(db, "data"))
    scan_again(window)
    with window.session.catalog() as db:
        assert list_roots(db) == []
    assert "There is no root named 'data'" in window.roots_page.scans.card.text()


def test_scan_all_skips_what_is_not_connected(window, tmp_path):
    write_files(tmp_path, {"disks/usb/u.txt": "usb", "old-copy/o.txt": "old"})
    page = window.roots_page
    page.scans.run([ScanRequest(str(tmp_path / "disks/usb")), ScanRequest(str(tmp_path / "old-copy"))])
    wait_for_quiet(window)
    unplug(tmp_path / "disks/usb")
    shutil.rmtree(tmp_path / "old-copy")
    page.scan_all_roots()
    wait_for_quiet(window)
    assert "3 unchanged files" in page.scans.card.text()
    assert "usb: skipped, because its disk is not connected." in page.scans.card.text()
    assert "old-copy: skipped, because its folder doesn't exist anymore." in page.scans.card.text()
    assert column_titled(page.table, "State") == ["", "folder is gone", "not connected"]


def test_failed_scan_is_explained_without_command_line_options(window, tmp_path):
    page = window.roots_page
    write_files(tmp_path / "other", {"x.txt": "x"})
    page.scans.run([ScanRequest(str(tmp_path / "other"), root_name="data")])
    wait_for_quiet(window)
    text = page.scans.card.text()
    assert "There already is a root named 'data'" in text and "--" not in text


def test_many_missing_files_are_only_removed_after_asking(window, tmp_path, monkeypatch):
    names = {f"photos/{number}.jpg": f"photo {number}" for number in range(200)}
    write_files(tmp_path / "data", names)
    scan_again(window)
    shutil.rmtree(tmp_path / "data/photos")

    answers = [False, True]
    monkeypatch.setattr(scan_runner, "confirm_mass_removal", lambda *arguments: answers.pop(0))
    scan_again(window)
    assert column_texts(window.roots_page.table, 2) == ["203"]  # not confirmed: nothing was removed
    scan_again(window)
    assert column_texts(window.roots_page.table, 2) == ["3"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")
def test_unreadable_files_are_shown(window, tmp_path, monkeypatch):
    (tmp_path / "data/d.txt").chmod(0)
    set_mtime(tmp_path / "data/d.txt", 1_600_000_000)
    scan_again(window)
    page = window.roots_page
    assert column_titled(page.table, "State") == ["1 unreadable"]

    shown = []
    monkeypatch.setattr(roots_page, "show_unreadable_files", lambda parent, problems: shown.extend(problems))
    assert "Files that could not be read…" in menu_texts(page.table.row_menu(0))
    page.show_unreadable_files()
    assert [(problem.path, problem.reason) for problem in shown] == [("data:d.txt", "Permission denied")]
    (tmp_path / "data/d.txt").chmod(0o644)


@pytest.mark.skipif(not hasattr(os, "chflags"), reason="only on a Mac")
def test_files_that_are_only_in_the_cloud_are_shown_in_the_overview_and_the_history(window, tmp_path, monkeypatch):
    simulate_cloud(monkeypatch)
    write_files(tmp_path / "data", {"1.jpg": "1", "2.jpg": "2"})
    move_to_cloud(tmp_path / "data/1.jpg", tmp_path / "data/2.jpg")
    scan_again(window)
    page, history = window.roots_page, window.history_page
    assert "3 unchanged files\n2 files are only in the cloud, so they were not read." in page.scans.card.text()
    assert column_titled(page.table, "Only in cloud") == ["2"]
    assert column_titled(page.table, "State") == [""]  # nothing is wrong with them
    assert column_titled(history.table, "Only in cloud") == ["2", "0"]
    assert column_titled(history.table, "Unreadable") == ["0", "0"]

    assert "Files that could not be read…" in menu_texts(page.table.row_menu(0))
    page.show_unreadable_files()
    [dialog] = [widget for widget in QApplication.topLevelWidgets() if "could not be read" in widget.windowTitle()]
    assert column_texts(dialog.table) == ["data:1.jpg", "data:2.jpg"]
    dialog.close()


def test_verify_reports_damaged_files_with_their_copies(window, tmp_path, monkeypatch):
    file = tmp_path / "data/a.txt"
    stat = file.stat()
    file.write_text("sbme")  # same size and time as before, but another content
    os.utime(file, ns=(stat.st_mtime_ns, stat.st_mtime_ns))
    monkeypatch.setattr(roots_page, "confirm", lambda *arguments: True)
    window.roots_page.table.select_key("data")
    window.roots_page.verify_selected_root()
    wait_for_quiet(window)

    assert column_titled(window.history_page.table, "Kind") == ["verify", "scan"]
    [dialog] = [widget for widget in QApplication.topLevelWidgets() if "changed without" in widget.windowTitle()]
    assert column_texts(dialog.table, 0) == ["a.txt"] and column_texts(dialog.table, 1) == ["data:b/c.txt"]
    dialog.close()


def test_folder_on_another_machine_can_be_added(window, tmp_path, monkeypatch):
    if shutil.which("python3") is None:
        pytest.skip("needs python3 on the PATH")
    # Run the "remote" helper on this computer instead of over ssh (see test_remote.py).
    monkeypatch.setattr(connection, "ssh_command", lambda address, command, options: ["sh", "-c", command])
    write_files(tmp_path / "nas", {"x.txt": "on the nas"})
    folder = (tmp_path / "nas").resolve()

    def type_address(dialog):
        dialog.address_field.setText(f"testhost{folder}")
        dialog.go_ahead_button.click()
        return dialog.result()

    monkeypatch.setattr(NewRootDialog, "exec", type_address)
    page = window.roots_page
    page.add_remote_folder()
    wait_for_quiet(window)
    assert dict(zip(column_texts(page.table, 0), column_texts(page.table, 1)))["nas"] == f"ssh://testhost{folder}"
    page.add_remote_folder()  # again: it is known now, so it isn't added twice
    wait_for_quiet(window)
    assert "nas is scanned\n1 unchanged file" in page.scans.card.text() and page.table.rowCount() == 2


def test_file_on_another_machine_is_not_mistaken_for_one_with_the_same_path_here(window, tmp_path, monkeypatch):
    """On two Macs of the same person, the same paths exist. Who deletes the file that is shown must not delete the wrong one."""
    shown, told = [], []
    monkeypatch.setattr(dialogs, "show_in_file_manager", lambda path: shown.append(path) or True)
    monkeypatch.setattr(QMessageBox, "information", lambda parent, title, text: told.append(text))
    with window.session.catalog() as db:
        root = require_root(db, "data")
        roots.relocate_root(db, root, root.path, "ssh://other-mac")
    window.session.catalog_changed.emit()
    duplicates, search_tab, places_tab = window.duplicates_page, window.find_file_page.search_tab, window.find_file_page.places_tab
    without_backup = window.backup_check_page.without_backup_tab
    duplicates.find()
    search_tab.words.setText("a.txt")
    search_tab.find()
    without_backup.check()
    places_tab.look_up("data:a.txt")
    wait_for_quiet(window)
    duplicates.tree.itemDoubleClicked.emit(duplicates.tree.topLevelItem(0).child(0), 0)
    for table in (window.roots_page.table, search_tab.table, without_backup.table, places_tab.places):
        table.selectRow(0)
        table.doubleClicked.emit(table.model().index(0, 0))
        actions = {action.text(): action for action in table.row_menu(0).actions()}
        actions[f"Show in {dialogs.file_manager_name()}"].trigger()
    assert not shown and len(told) == 8  # in the menu of the root, this entry is switched off
    assert all("ssh://other-mac" in text for text in told) and str(root.path / "a.txt") in told[0]


# --- roots: adding and managing them -------------------------------------------------------


def test_dropped_folders_are_scanned_and_dropped_files_looked_up(window, tmp_path, monkeypatch):
    write_files(tmp_path / "x", {"1.txt": "one"})
    write_files(tmp_path / "y", {"2.txt": "two"})
    window.show_page(window.history_page)
    window.receive([tmp_path / "x", tmp_path / "y"])  # several: named after their folders, without asking
    wait_for_quiet(window)
    assert window.page_stack.currentWidget() is window.roots_page
    assert column_texts(window.roots_page.table) == ["data", "x", "y"]

    asked = []
    monkeypatch.setattr(NewRootDialog, "exec", lambda dialog: asked.append(dialog.root_name()) or True)
    write_files(tmp_path / "z", {"3.txt": "three", "3.tmp": "tmp"})
    window.receive([tmp_path / "z"])
    wait_for_quiet(window)
    assert asked == ["z"] and "z" in column_texts(window.roots_page.table)

    window.receive([tmp_path / "data/a.txt"])
    wait_for_quiet(window)
    assert window.page_stack.currentWidget() is window.find_file_page
    assert window.find_file_page.places_tab.places.rowCount() == 2


def drop(widget, *paths):
    """Drag files over a widget and drop them there. If it can't use them, they go to what it lies in."""
    data = QMimeData()
    data.setUrls([QUrl.fromLocalFile(str(path)) for path in paths])
    how = (Qt.DropAction.CopyAction, data, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(widget, QDragEnterEvent(QPointF(5, 5).toPoint(), *how))
    QApplication.sendEvent(widget, QDropEvent(QPointF(5, 5), *how))


def test_pages_pass_on_what_they_cannot_use(window, tmp_path):
    write_files(tmp_path, {"old.sha256": "", "x/1.txt": "one", "y/2.txt": "two"})
    drop(window.import_page, tmp_path / "old.sha256")
    assert window.import_page.file_list.count() == 1
    drop(window.import_page, tmp_path / "x", tmp_path / "y")
    wait_for_quiet(window)
    assert column_texts(window.roots_page.table) == ["data", "x", "y"]

    drop(window.backup_check_page.folder_tab, tmp_path / "data/b")
    wait_for_quiet(window)
    assert "Everything in data:b" in window.backup_check_page.folder_tab.verdict.text()
    drop(window.backup_check_page.folder_tab, tmp_path / "data/a.txt")
    wait_for_quiet(window)
    assert window.find_file_page.places_tab.places.rowCount() == 2


def test_folders_with_the_same_name_can_be_told_apart(window, tmp_path, monkeypatch):
    for place in ("usb1", "usb2", "usb3"):
        write_files(tmp_path / place / "Bilder", {f"{place}.jpg": place})
    window.receive([tmp_path / "usb1/Bilder", tmp_path / "usb2/Bilder"])
    wait_for_quiet(window)
    assert column_texts(window.roots_page.table) == ["Bilder", "data", "usb2-Bilder"]

    # The disk "usb1" gets another name. The dialog asks whether this is the folder "Bilder" that is known already.
    (tmp_path / "usb1").rename(tmp_path / "usb1 (old)")
    dialogs = []
    monkeypatch.setattr(NewRootDialog, "exec", lambda dialog: dialogs.append(dialog) or dialog.is_moved.toggle() or True)
    window.receive([tmp_path / "usb1 (old)/Bilder"])
    wait_for_quiet(window)
    assert dialogs[0].root_name() == "usb1 (old)-Bilder" and not dialogs[0].name_field.isEnabled()
    folders = dict(zip(column_texts(window.roots_page.table, 0), column_texts(window.roots_page.table, 1)))
    assert folders["Bilder"] == str((tmp_path / "usb1 (old)/Bilder").resolve()) and len(folders) == 3


def test_second_folder_on_the_same_device_gets_a_name_of_its_own(window, tmp_path, monkeypatch):
    """Both are on the NAS "qnap", but a name stands for one folder, not for the device."""
    write_files(tmp_path, {"Photos/a.jpg": "picture", "Docs/b.txt": "text"})

    def call_it_qnap(dialog):
        dialog.name_field.setText("qnap")
        dialog.go_ahead_button.click()
        if not dialog.result():  # the name is taken
            dialog.free_name_button.click()
            dialog.go_ahead_button.click()
        return dialog.result()

    monkeypatch.setattr(NewRootDialog, "exec", call_it_qnap)
    window.receive([tmp_path / "Photos"])
    window.receive([tmp_path / "Docs"])  # the first one is only in line yet, but its name is taken already
    wait_for_quiet(window)
    assert column_texts(window.roots_page.table) == ["data", "qnap", "qnap-Docs"]
    assert "2 roots are scanned" in window.roots_page.scans.card.text()


def test_bigger_folder_takes_over_the_root_inside_of_it(window, tmp_path, monkeypatch):
    write_files(tmp_path, {"share/photos/a.jpg": "a", "share/docs/b.txt": "b", "x/c.txt": "c"})
    monkeypatch.setattr(NewRootDialog, "exec", lambda dialog: True)
    window.receive([tmp_path / "share/photos"])
    wait_for_quiet(window)
    monkeypatch.setattr(NewRootDialog, "exec", lambda dialog: dialog.is_moved.click() or dialog.accept() or dialog.result())
    window.receive([tmp_path / "share", tmp_path / "x"])  # several folders, but it has to ask about the first one
    wait_for_quiet(window)
    table = window.roots_page.table
    folders = dict(zip(column_texts(table, 0), column_texts(table, 1)))
    assert folders.keys() == {"data", "photos", "x"} and folders["photos"] == str((tmp_path / "share").resolve())
    assert "photos: 1 new, 1 unchanged files" in window.roots_page.scans.card.text()


def test_different_folder_is_not_taken_for_a_root_in_a_new_place(window, tmp_path, monkeypatch):
    write_files(tmp_path / "other", {"x.txt": "x", "y.txt": "y"})

    def say_it_is_data(dialog):
        dialog.name_field.setText("data")
        dialog.go_ahead_button.click()
        dialog.is_moved.click()
        dialog.go_ahead_button.click()
        return dialog.result()

    questions = []
    monkeypatch.setattr(NewRootDialog, "exec", say_it_is_data)
    monkeypatch.setattr(dialogs, "confirm", lambda parent, title, text, button: questions.append(text))
    window.receive([tmp_path / "other"])
    wait_for_quiet(window)
    assert "3 of the 3 files of data are not in this folder" in questions[0]
    assert "data: this looks like a different folder, so nothing was changed" in window.roots_page.scans.card.text()
    table = window.roots_page.table
    assert column_texts(table, 1) == [str((tmp_path / "data").resolve())] and column_texts(table, 2) == ["3"]


def test_scan_of_a_missing_folder_says_what_to_do(window, tmp_path):
    write_files(tmp_path / "disks/usb", {"u.txt": "usb"})
    page = window.roots_page
    page.scans.run([ScanRequest(str(tmp_path / "disks/usb"))])
    wait_for_quiet(window)
    unplug(tmp_path / "disks/usb")
    page.table.select_key("usb")
    page.scan_selected_root()
    wait_for_quiet(window)
    assert "Is the disk or share connected?" in page.scans.card.text()
    assert "“Folder is somewhere else now…”" in page.scans.card.text()


def test_deleting_the_folder_of_a_root_is_recorded_after_asking(window, tmp_path, monkeypatch):
    (tmp_path / "data").rename(tmp_path / "elsewhere")
    questions, answers = [], [False, True]
    monkeypatch.setattr(dialogs, "confirm", lambda parent, title, text, button: questions.append(text) or answers.pop(0))
    scan_again(window)
    assert "data doesn't exist anymore, but the catalog still has its 3 files" in questions[0]
    assert "its folder doesn't exist anymore, so nothing was changed" in window.roots_page.scans.card.text()
    assert column_texts(window.roots_page.table, 2) == ["3"]
    scan_again(window)
    assert column_texts(window.roots_page.table, 2) == ["0"]


def test_managing_a_root(window, tmp_path, monkeypatch):
    page = window.roots_page
    page.table.select_key("data")

    monkeypatch.setattr(SkippedNamesDialog, "exec", lambda dialog: True)
    monkeypatch.setattr("hashtrail.gui.root_dialogs.SkippedNamesForm.rules", lambda form: ExcludeRules(["d.*"]))
    page.edit_skipped_names()
    scan_again(window)
    assert column_texts(page.table, 2) == ["2"]  # d.txt is skipped now

    monkeypatch.setattr(QInputDialog, "getText", lambda *arguments, **options: ("laptop", True))
    page.rename_selected_root()
    wait_for_quiet(window)
    assert column_texts(page.table) == ["laptop"]
    assert window.duplicates_page.root_choice.findText("laptop") > 0  # the other pages know, too

    (tmp_path / "data").rename(tmp_path / "moved")
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *arguments: str(tmp_path / "moved"))
    page.table.select_key("laptop")
    page.relocate_selected_root()
    wait_for_quiet(window)
    assert column_texts(page.table, 1) == [str((tmp_path / "moved").resolve())]

    monkeypatch.setattr(roots_page, "confirm", lambda *arguments: False)
    page.table.select_key("laptop")
    page.remove_selected_root()
    assert page.table.rowCount() == 1  # not confirmed
    monkeypatch.setattr(roots_page, "confirm", lambda *arguments: True)
    page.remove_selected_root()
    wait_for_quiet(window)
    assert page.content.currentWidget() is page.welcome
    assert (tmp_path / "moved/a.txt").exists()


def test_history_of_a_removed_root_can_still_be_looked_at(window, tmp_path, monkeypatch):
    write_files(tmp_path / "data", {"new.txt": "new"})
    scan_again(window)
    questions = []
    monkeypatch.setattr(roots_page, "confirm", lambda parent, title, text, button: questions.append(text) or True)
    window.roots_page.remove_selected_root()
    wait_for_quiet(window)
    assert "Its history is kept" in questions[0]
    [copy] = tmp_path.glob("catalog-*.db")
    assert f"data was removed\nIts files were not touched. Its history is in {copy.name}" in window.roots_page.scans.card.text()
    assert window.history_page.table.rowCount() == 0

    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *arguments, **options: (str(copy), ""))
    window.choose_catalog()
    wait_for_quiet(window)
    assert column_titled(window.history_page.table, "Root") == ["data", "data"]
    window.history_page.table.selectRow(0)
    wait_for_quiet(window)
    assert column_texts(window.history_page.changes_table, 1) == ["new.txt"]
    window.logs_page.look_up("event=root.removed")  # the copy is next to the catalog, so they share the log
    wait_for_quiet(window)
    assert column_titled(window.logs_page.table, "Root") == ["data"]


def test_root_is_not_removed_if_its_history_cannot_be_kept(window, monkeypatch):
    def full_disk(db, occasion):
        raise HashtrailError("A copy of the catalog could not be saved: database or disk is full.")

    monkeypatch.setattr(roots, "save_copy", full_disk)
    monkeypatch.setattr(roots_page, "confirm", lambda *arguments: True)
    window.roots_page.table.select_key("data")
    window.roots_page.remove_selected_root()
    wait_for_quiet(window)
    assert "data was not removed\nA copy of the catalog could not be saved" in window.roots_page.scans.card.text()
    assert column_texts(window.roots_page.table) == ["data"] and window.history_page.table.rowCount() == 1


@pytest.mark.parametrize("action", ["Rename…", "Skipped names…", "Files that could not be read…"])
def test_root_that_was_removed_on_the_command_line_is_explained(window, monkeypatch, action):
    page = window.roots_page
    messages = []
    monkeypatch.setattr(QMessageBox, "warning", lambda parent, title, text: messages.append(text))
    monkeypatch.setattr(QInputDialog, "getText", lambda *arguments, **options: ("laptop", True))
    page._summaries["data"]["unreadable"] = 1  # so that all three can be chosen
    page.table.select_key("data")
    menu = page.table.row_menu(0)
    with window.session.catalog() as db:
        forget_root(db, require_root(db, "data"))
    next(entry for entry in menu.actions() if entry.text() == action).trigger()
    assert messages == ["There is no root named 'data'. The catalog is still empty: scan a folder first."]
    wait_for_quiet(window)
    assert page.content.currentWidget() is page.welcome  # the list is up to date again
    page._carry_out(page.rename_selected_root)  # nothing is selected anymore, so nothing happens


def test_error_that_explains_itself_is_no_unexpected_error(qt_app, monkeypatch):
    shown = []
    monkeypatch.setattr(QMessageBox, "warning", lambda parent, title, text: shown.append((title, text)))
    monkeypatch.setattr(QMessageBox, "critical", lambda parent, title, text: shown.append((title, text)))
    for error in (HashtrailError("There is no root named 'x'.", "Hint for the command line"), KeyError("x")):
        app._show_unexpected_error(type(error), error, None)
    assert shown == [("hashtrail", "There is no root named 'x'."), ("hashtrail: unexpected error", "KeyError: 'x'")]


def test_imported_roots_cannot_be_scanned(window, tmp_path):
    (tmp_path / "old.sha256").write_text(f"{sha256('same').hex()}  a.txt\n")
    with window.session.catalog() as db:
        import_manifests(db, "old", [tmp_path / "old.sha256"], ".")
    window.session.catalog_changed.emit()
    wait_for_quiet(window)
    page = window.roots_page
    page.table.select_key("old")
    assert not page.scan_button.isEnabled()
    assert "Scan again" not in menu_texts(page.table.row_menu(page.table.currentRow()))


# --- duplicates and similar folders --------------------------------------------------------


def test_duplicates_page_shows_groups_with_their_files(window):
    page = window.duplicates_page
    page.find()
    wait_for_quiet(window)
    group = page.tree.topLevelItem(0)
    assert page.tree.topLevelItemCount() == 1 and page.groups_card.value() == "1"
    assert group.text(0) == "a.txt  (also named c.txt)"
    assert [group.child(index).text(0) for index in range(group.childCount())] == ["data:a.txt", "data:b/c.txt"]

    window.duplicates_page.details_wanted.emit("data:a.txt")  # from the menu of a file
    wait_for_quiet(window)
    assert window.page_stack.currentWidget() is window.find_file_page
    assert window.find_file_page.places_tab.places.rowCount() == 2


def test_duplicates_page_says_how_many_empty_files_are_not_counted(window, tmp_path):
    page = window.duplicates_page

    def note() -> str:
        page.find()
        wait_for_quiet(window)
        return "" if page.empty_files_label.isHidden() else page.empty_files_label.text()

    assert note() == ""
    write_files(tmp_path / "data", {"empty": "", "b/empty": ""})
    with window.session.catalog() as db:
        scan_tree(db, tmp_path / "data", "data")
    for view in ("folders", "files"):
        page.view.choose(view)
        assert note() == "2 empty files aren't counted: they all have the same content, and waste no space."
        assert page.groups_card.value() == "1"
    page.min_size.choose(1_000_000)
    assert note() == ""


def test_doubts_about_the_results_are_shown(window, tmp_path):
    copy_folder(tmp_path / "data", tmp_path / "copy")
    with window.session.catalog() as db:
        scan_tree(db, tmp_path / "copy", "copy")
    shutil.rmtree(tmp_path / "copy")
    for page in (window.duplicates_page, window.similar_folders_page):
        page.find()
        wait_for_quiet(window)
        assert "The folder of copy can't be found anymore" in page.doubts_label.text()
        assert not page.doubts_label.isHidden()
        page.root_choice.set_items([("data", "data")])
        page.find()  # only in this root: there, nothing is in doubt
        wait_for_quiet(window)
        assert page.doubts_label.isHidden()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_answers_about_whole_folders_mention_what_could_not_be_read(window, tmp_path):
    """ "All of A is also in B" was said without a word about the file in A that nobody could read."""
    write_files(tmp_path / "data", {"secret": "only here"})
    (tmp_path / "data/secret").chmod(0)
    scan_again(window)
    duplicates, similar = window.duplicates_page, window.similar_folders_page
    similar.within_roots.setChecked(True)
    for page in (duplicates, similar):
        page.find()
        wait_for_quiet(window)
    assert duplicates.doubts_label.isHidden()  # this list is only about the files in it
    duplicates.view.choose("folders")
    duplicates.find()
    wait_for_quiet(window)
    for page in (duplicates, similar):
        assert "1 file or folder of data could not be read" in page.doubts_label.text() and not page.doubts_label.isHidden()


def test_same_folder_under_two_names_is_mentioned(window, tmp_path):
    with window.session.catalog() as db:
        db.execute("UPDATE root SET path = '/Volumes/data'")
        db.commit()
        scan_tree(db, tmp_path / "data", "data 1")
    window.session.catalog_changed.emit()
    similar, places = window.similar_folders_page, window.find_file_page.places_tab
    places.look_up("data:a.txt")
    for page in (window.duplicates_page, similar):
        page.find()
        wait_for_quiet(window)
    for page in (window.duplicates_page, similar, places):
        assert "data and data 1 look like the same folder, reached in two ways." in page.doubts_label.text()
        assert not page.doubts_label.isHidden()
    similar.within_roots.setChecked(True)  # these are pairs in the same root
    wait_until(lambda: not similar._filter_timer.isActive())
    wait_for_quiet(window)
    assert "look like" not in similar.doubts_label.text()


def test_changing_a_filter_searches_again(window):
    page = window.duplicates_page
    page.find()
    wait_for_quiet(window)
    page.min_size.choose(1_000_000)
    wait_until(lambda: page.tree.topLevelItemCount() == 0 and page.tree.empty_text() == "No duplicates found.")
    assert page.groups_card.value() == "0"


def test_results_always_belong_to_the_current_catalog(window, tmp_path):
    """The catalog changes while a search is running: the old result must not stay on the screen."""
    window.show()
    window.show_page(window.duplicates_page)
    wait_for_quiet(window)
    page = window.duplicates_page
    page.find()  # its result is on the way ...
    write_files(tmp_path / "data", {"e.txt": "other"})
    with window.session.catalog() as db:
        scan_tree(db, tmp_path / "data", "data")
    window.session.catalog_changed.emit()  # ... when this happens
    wait_for_quiet(window)
    assert page.groups_card.value() == "2" and page.tree.topLevelItemCount() == 2


def test_only_the_latest_search_counts(window):
    page = window.duplicates_page
    results = []
    let_first_one_finish = threading.Event()
    page._search.start(lambda *arguments: let_first_one_finish.wait(5) and "first", results.append, results.append)
    page._search.start(lambda *arguments: "second", results.append, results.append)
    wait_until(lambda: results)
    let_first_one_finish.set()
    wait_for_quiet(window)
    assert results == ["second"]


def test_search_is_dropped_as_soon_as_a_filter_changes(window, monkeypatch):
    """Its results would look as if they belonged to what is chosen now. Files were even taken for folders, which failed."""
    search_tab = window.find_file_page.search_tab
    search_tab.words.setText("txt")
    for page, change_filter in (
        (window.duplicates_page, lambda: window.duplicates_page.view.choose("folders")),
        (search_tab, lambda: search_tab.words.setText("a.txt")),
    ):
        shown = []
        monkeypatch.setattr(page, "show_results", shown.append)
        page.find()
        change_filter()  # the search is still running, and it ends before the next one begins
        wait_for_quiet(window)
        assert not shown and page._filter_timer.isActive()
        wait_until(lambda: shown)  # only those of the new one
    assert shown[0].count == 1


def test_similar_folders_page_finds_the_copied_folder(window, tmp_path):
    write_files(tmp_path / "data", {"x/1.txt": "one", "x/2.txt": "two", "y/1.txt": "one", "y/2.txt": "two"})
    scan_again(window)
    page = window.similar_folders_page
    page.find()
    wait_for_quiet(window)
    assert column_texts(page.table, 0)[0] == "same contents"
    assert (column_texts(page.table, 1)[0], column_texts(page.table, 2)[0]) == ("data:x", "data:y")

    assert not page.check_a_button.isEnabled()
    page.table.selectRow(0)
    assert "100% of A, and 100% of B" in page.pair_label.text()
    page.check_a_button.click()  # "Can A be deleted?" is answered on another page
    wait_for_quiet(window)
    assert window.page_stack.currentWidget() is window.backup_check_page
    assert "Everything in data:x" in window.backup_check_page.folder_tab.verdict.text()


def test_window_says_what_was_skipped(window, tmp_path, monkeypatch):
    write_files(tmp_path / "data", {"b/@eaDir/1": "one", "b/@eaDir/2/3": "three", "@eaDir/4": "four", ".DS_Store": "x"})
    page, dialog = window.roots_page, window.roots_page.skipped_dialog
    page.scans.run([ScanRequest(str(tmp_path / "data"))])
    wait_for_quiet(window)
    assert "Skipped on purpose: 2 folders and 1 file (@eaDir, .DS_Store). More: right-click the root" in page.scans.card.text()
    page.table.selectRow(0)
    menu = page.table.row_menu(0) if page.table._add_menu_actions else page.more_button.menu()
    next(action for action in menu.actions() if action.text() == "What was skipped…").trigger()
    wait_for_quiet(window)
    assert dialog.isVisible() and dialog.verdict.text() == "The last scan of data has skipped 2 folders and 1 file on purpose."
    assert column_titled(dialog.names, "Skipped") == ["@eaDir", ".DS_Store"] and column_titled(dialog.names, "Files in these folders") == ["", ""]
    assert dialog.places.rowCount() == 0 and "Look at the disk" in dialog.title.text()
    waiting = Waiting(monkeypatch, skipped_dialog, "look_at_skipped")
    begin_and_wait(dialog.busy_line, waiting, dialog.look_button.click)
    dialog.busy_line.button.click()
    assert dialog.verdict.text() == "Stopped, so there is no answer." and dialog.names.rowCount() == 0
    waiting.may_go_on.set()
    wait_for_quiet(window)
    dialog.look_button.click()
    wait_for_quiet(window)
    assert dialog.verdict.text() == "In data, 4 files (13 B) are skipped on purpose." and "that makes 7:" in dialog.remarks.text()
    assert column_titled(dialog.names, "Files in these folders") == ["3", "0"]
    assert sorted(column_texts(dialog.places)) == ["data:@eaDir/", "data:b/@eaDir/"]
    dialog.names.selectRow(1)
    assert column_texts(dialog.places) == ["data:.DS_Store"] and dialog.title.text() == "Where: .DS_Store"
    shown = []
    monkeypatch.setattr(dialogs, "show_on_disk", lambda parent, path: shown.append(path))
    dialog.places.row_menu(0).actions()[0].trigger()
    assert shown == [(tmp_path / "data/.DS_Store").resolve()]
    monkeypatch.setattr(skipped_dialog, "MAX_ROWS", 1)
    dialog.names.selectRow(0)
    assert dialog.places.rowCount() == 1 and dialog.title.text() == "Where: @eaDir (the first 1 of 2)"
    dialog.ask("data", can_look=False)  # on another machine
    assert dialog.look_button.isHidden()
    dialog.close()


class Waiting:
    """Lets an analysis wait, like one on a slow disk."""

    def __init__(self, monkeypatch, module, name: str):
        self.is_waiting, self.may_go_on = threading.Event(), threading.Event()
        original = getattr(module, name)

        def wait_first(*arguments, **options):
            tell("Looking for copies", 1200, 5000)
            self.is_waiting.set()
            assert self.may_go_on.wait(20)
            return original(*arguments, **options)

        monkeypatch.setattr(module, name, wait_first)


def begin_and_wait(line, waiting: Waiting, begin) -> None:
    begin()
    assert line.isHidden()  # most answers are there at once
    wait_until(lambda: not line.isHidden() and "5,000" in line.text())
    assert waiting.is_waiting.is_set()


def test_slow_check_shows_that_it_is_running_and_can_be_stopped(window, monkeypatch):
    waiting, tab = Waiting(monkeypatch, backup_check_page, "check_coverage"), window.backup_check_page.folder_tab
    window.show_page(window.backup_check_page)
    begin_and_wait(tab.busy_line, waiting, lambda: window.backup_check_page.check_folder("data:"))
    assert re.fullmatch(r"\d+ seconds?  ·  Looking for copies: 1,200 of 5,000 files", tab.busy_line.text()) and tab.verdict.text() == "Checking…"
    tab.busy_line.button.click()
    assert tab.busy_line.isHidden() and tab.verdict.text() == "Stopped, so there is no answer."
    waiting.may_go_on.set()
    wait_for_quiet(window)
    assert tab.verdict.text() == "Stopped, so there is no answer." and window.session.could_go == []  # what comes now, nobody has asked for
    tab.check()
    wait_for_quiet(window)
    assert "can't be found anywhere else" in tab.verdict.text() and tab.busy_line.isHidden()


def test_slow_search_can_be_stopped_and_begun_again(window, monkeypatch):
    waiting, page = Waiting(monkeypatch, similar_folders_page, "find_similar_folders"), window.similar_folders_page
    begin_and_wait(page.busy_line, waiting, page.find)
    page.busy_line.button.click()
    assert not page.busy_line.isHidden() and (page.busy_line.text(), page.busy_line.button.text()) == ("The search was stopped.", "Search again")
    assert "because the search was stopped" in page.table.empty_text() and not page.is_searching()
    waiting.may_go_on.set()
    wait_for_quiet(window)
    assert "because the search was stopped" in page.table.empty_text()
    page.busy_line.button.click()
    assert page.is_searching() and page.busy_line.isHidden() and page.busy_line.button.text() == "Stop"
    wait_for_quiet(window)
    assert page.table.empty_text() == "No similar folders found." and page.busy_line.isHidden()


def test_every_page_and_dialog_that_waits_can_be_stopped(window, monkeypatch, tmp_path):
    """Compare, clean up, where else, and the dialogs."""
    find, compare, clean_up = window.find_file_page.places_tab, window.compare_page, window.cleanup_page
    window.copy_dialog._target = str(tmp_path / "copies")
    window.rebuild_dialog._target = str(tmp_path / "copies")
    for module, name, page, thing, begin in (
        (compare_page, "compare_folders", compare, compare, lambda: compare.look_up("data:", "data:b")),
        (cleanup_page, "plan_cleanup", clean_up, clean_up, lambda: clean_up.look_up("data:")),
        (find_file_page, "sightings_of_content", window.find_file_page, find, lambda: window.find_file_page.look_up("data:a.txt")),
        (copy_dialog, "plan_copying", None, window.copy_dialog, lambda: window.copy_dialog.ask("data:", target=str(tmp_path / "copies"))),
        (rebuild_dialog, "plan_rebuilding", None, window.rebuild_dialog, lambda: window.rebuild_dialog.ask("data:")),
        (retire_dialog, "plan_retiring", None, window.retire_dialog, lambda: window.retire_dialog.ask("disk")),
    ):
        waiting = Waiting(monkeypatch, module, name)
        if page is not None:
            window.show_page(page)
        begin_and_wait(thing.busy_line, waiting, begin)
        thing.busy_line.button.click()
        assert thing.verdict.text() == "Stopped, so there is no answer." and thing.busy_line.isHidden(), name
        waiting.may_go_on.set()
        wait_for_quiet(window)
        assert thing.verdict.text() == "Stopped, so there is no answer.", name
        if page is None:
            thing.close()


def test_nothing_that_takes_long_runs_in_the_thread_of_the_window(window, tmp_path, monkeypatch):
    """With a million files, already counting them takes a moment, and in that time the window wouldn't react."""
    write_files(tmp_path / "data", {**{f"x/{number}": f"x{number}" for number in range(30)}, "gone": "gone"})
    scan_again(window)
    (tmp_path / "data/gone").unlink()
    scan_again(window)
    monkeypatch.setattr(compare_page, "MAX_ROWS", 5)
    monkeypatch.setattr(backup_check_page, "MAX_ROWS", 5)
    in_window: list[str] = []

    def watch(owner, name: str) -> None:
        original = getattr(owner, name)

        def watched(*arguments, **options):
            if threading.current_thread() is threading.main_thread():
                in_window.append(name)
            return original(*arguments, **options)

        monkeypatch.setattr(owner, name, watched)

    for owner, name in (
        (compare_page, "some_of_each_kind"), (Comparison, "describe"), (Difference, "belongs_to"), (backup_check_page, "describe_losses"),
        (backup_check_page, "find_lost_contents"), (backup_check_page, "files_without_copy_in_other_roots"),
        (compare_page, "structure_of"), (compare_page, "prepare"), (Structure, "picture"),
    ):  # fmt: skip
        watch(owner, name)
    made: list[int] = []
    original = DataTable.set_rows
    monkeypatch.setattr(DataTable, "set_rows", lambda table, rows, *arguments, **options: made.append(len(rows)) or original(table, rows, *arguments, **options))
    show = backup_check_page._CheckTab._show
    monkeypatch.setattr(
        backup_check_page._CheckTab,
        "_show",
        lambda tab, verdict, tone, remarks=(), rows=(), *others: made.append(len(rows)) or show(tab, verdict, tone, remarks, rows, *others),
    )
    page = window.backup_check_page
    window.show_page(window.compare_page)
    window.compare_page.look_up("data:x", "data:b")
    wait_for_quiet(window)
    window.compare_page.kind.choose("structure")
    window.compare_page.structure.open_row(window.compare_page.structure.canvas.picture.rows[0][0])
    wait_for_quiet(window)
    for kind in ("only in A", "only in B", ""):
        window.compare_page.kind.choose(kind)
    assert "5 of 31 differences are listed" in window.compare_page.remarks.text() and window.compare_page.kind.tabText(2) == "Only in A (30)"
    window.show_page(page)
    page.check_folder("data:")
    wait_for_quiet(window)
    assert "The first 5 of 33 files are listed." in page.folder_tab.remarks.text()
    for tab, verdict in ((page.without_backup_tab, "33 files of data"), (page.lost_tab, "1 content exists nowhere anymore")):
        page.tabs.setCurrentWidget(tab)
        tab.check()
        wait_for_quiet(window)
        assert verdict in tab.verdict.text()
    assert in_window == [] and max(made) == 5


def test_two_folders_are_compared(window, tmp_path, monkeypatch):
    write_files(tmp_path / "data", {"x/1": "one", "x/2": "two", "x/3": "three", "y/1": "one", "y/2": "other", "y/4": "three", "y/5": "five"})
    scan_again(window)
    similar, page = window.similar_folders_page, window.compare_page
    similar.min_overlap.choose(0.3)
    similar.find()
    wait_for_quiet(window)
    row = next(row for row in range(similar.table.rowCount()) if column_texts(similar.table, 1)[row] == "data:x")
    assert not similar.compare_button.isEnabled()
    similar.table.selectRow(row)
    similar.compare_button.click()
    wait_for_quiet(window)
    assert window.page_stack.currentWidget() is page and (page.folder_a.text(), page.folder_b.text()) == ("data:x", "data:y")
    assert column_texts(page.table) == ["only in B", "different", "in another place"]
    assert "A 1 content, B 2 contents" in page.verdict.text() and "Files: 1 the same" in page.remarks.text()
    # All kinds can be seen at once, also those without a file. y/2 is another file than x/2, so both are also only in one folder.
    tabs = ["Structure", "All differences (3)", "Only in A (1)", "Only in B (2)", "Different (1)", "In another place (1)"]
    assert [page.kind.tabText(index) for index in range(page.kind.count())] == tabs
    page.kind.choose("only in A")
    assert column_texts(page.table) == ["different"] and column_texts(page.table, 1) == ["2"]
    page.kind.choose("only in B")
    assert column_texts(page.table, 2) == ["5", "2"]
    page.kind.choose("")
    monkeypatch.setattr(compare_page, "MAX_ROWS", 2)  # the lists are prepared together with the answer
    page.compare()
    wait_for_quiet(window)
    assert column_texts(page.table) == ["only in B", "different"] and "2 of 3 differences are listed" in page.remarks.text()
    monkeypatch.setattr(compare_page, "MAX_ROWS", 5000)
    page.kind.choose("different")
    assert column_texts(page.table, 1) == ["2"]
    assert len([action for action in page.table.row_menu(0).actions() if action.text() == "Copy path"]) == 2
    page.check_b_button.click()
    wait_for_quiet(window)
    assert "Don't delete data:y" in window.backup_check_page.folder_tab.verdict.text()

    scan_again(window)
    assert "Please compare again" in page.verdict.text() and page.table.rowCount() == 0 and not page.check_a_button.isEnabled()
    assert page.kind.tabText(2) == "Only in A"  # no old numbers
    page.look_up("data:x", "data:missing")
    wait_for_quiet(window)
    assert "no files in data:missing" in page.verdict.text() and page.verdict.property("tone") == "bad"

    drop(page, tmp_path / "data/x", tmp_path / "data/y")  # both at once
    wait_for_quiet(window)
    assert page.table.rowCount() == 3
    drop(page, tmp_path / "data/y")  # or one after the other
    assert page.folder_b.text() == "" and page.table.rowCount() == 0
    drop(page, tmp_path / "data/x")
    wait_for_quiet(window)
    assert column_texts(page.table)[0] == "only in A" and page.table.rowCount() == 3


def test_similar_folders_in_different_roots_or_in_the_same_one(window, tmp_path):
    write_files(tmp_path / "data", {"x/1.txt": "one", "x/2.txt": "two", "y/1.txt": "one", "y/2.txt": "two"})
    scan_again(window)
    write_files(tmp_path / "usb", {"z/1.txt": "one", "z/2.txt": "two", "other.txt": "?"})
    with window.session.catalog() as db:
        scan_tree(db, tmp_path / "usb", "usb")
    window.session.catalog_changed.emit()
    page = window.similar_folders_page

    def pairs_after(action) -> set[tuple[str, str]]:
        action()
        wait_until(lambda: not page._filter_timer.isActive())  # it waits for more clicks before it searches
        wait_for_quiet(window)
        return set(zip(column_texts(page.table, 1), column_texts(page.table, 2)))

    in_same_root = {("data:x", "data:y")}
    in_different_roots = {("data:x", "usb:z"), ("data:y", "usb:z")}
    assert pairs_after(page.find) == in_same_root | in_different_roots
    assert pairs_after(page.within_roots.click) == in_same_root
    assert pairs_after(page.across_roots.click) == in_different_roots
    assert not page.within_roots.isChecked()  # only one of the two can be on ...
    assert pairs_after(page.across_roots.click) == in_same_root | in_different_roots  # ... but both can be off

    page.across_roots.click()
    assert pairs_after(lambda: page.root_choice.choose("data")) == set()  # in one root, nothing is in different ones
    assert page.table.empty_text() == "You are only looking at data. To find pairs in different roots, choose “All roots”."
    assert pairs_after(page.within_roots.click) == in_same_root


def test_name_of_the_root_stands_out_in_every_list_of_places(window, tmp_path):
    """And nowhere else: what is in front of a colon can also be a part of a file's name."""
    write_files(tmp_path / "data", {"x/1": "one", "x/2": "two", "x/a:b": "same", "y/1": "one", "y/2": "two", "y/a:b": "same", "only": "only here"})
    scan_again(window)
    (tmp_path / "data/only").unlink()
    write_files(tmp_path / "data", {"new": "only here, too"})
    scan_again(window)
    window.check_folder("data:x")
    window.compare_folders("data:x", "data:y")
    window.clean_up_folder("data:x", "")
    window.look_up_file("data:x/1")
    window.duplicates_page.view.choose("folders")
    window.find_file_page.search_tab.words.setText("a:b")
    for page in (window.similar_folders_page, window.duplicates_page, window.find_file_page.search_tab):
        page.find()
    for index in range(window.page_stack.count()):
        window.show_page(window.page_stack.widget(index))
        wait_for_quiet(window)
    seen = set()
    for table in window.findChildren(DataTable):
        for column in range(table.columnCount()):
            is_place = column in table.place_columns
            assert isinstance(table.itemDelegateForColumn(column), PlacePainter) == is_place
            texts = [table.item(row, column).text() for row in range(table.rowCount())]
            if is_place and texts:
                assert all(text == "data" or text.startswith("data:") for text in texts), texts
                seen.add(table.horizontalHeaderItem(column).text())
            else:
                assert not any(text.startswith("data:") for text in texts), texts
    assert {"Folder A", "Folder B", "Could go", "The copy that stays", "Where", "Folder", "Root"} <= seen
    assert window.find_file_page.search_tab.table.rowCount() == 2 and window.duplicates_page.folders.rowCount() > 0
    assert isinstance(window.duplicates_page.tree.itemDelegateForColumn(0), PlacePainter)
    dialog = show_unreadable_files(window, [UnreadablePath("data:x/1", "Permission denied")])
    assert dialog.table.place_columns == [0]
    dialog.close()


def skip_without_bold_letters(font: QFont) -> None:
    """A computer without a screen, e.g. at GitHub, may have no fonts at all."""
    bold = QFont(font)
    bold.setWeight(QFont.Weight.DemiBold)
    if not 0 < QFontMetrics(font).horizontalAdvance("nas-photos") < QFontMetrics(bold).horizontalAdvance("nas-photos"):
        pytest.skip("needs a font with bold letters")


def test_place_that_is_too_long_keeps_the_name_of_its_root(window):
    font, text = window.font(), "nas-photos:Photos/2024/A long name of a folder/IMG_0001.jpg"
    skip_without_bold_letters(font)
    assert PlacePainter.shown_parts(text, 2000, font) == ("nas-photos", ":Photos/2024/A long name of a folder/IMG_0001.jpg")
    name, rest = PlacePainter.shown_parts(text, 250, font)
    assert name == "nas-photos" and "…" in rest and rest.startswith(":Ph") and rest.endswith("1.jpg")
    name, rest = PlacePainter.shown_parts(text, 40, font)  # nearly no room at all
    assert "…" in name and rest in ("", "…")
    assert PlacePainter.shown_parts("nas-photos", 2000, font) == ("nas-photos", "")  # all of a root, on the page "History"


def test_places_are_drawn_with_a_bold_name(window, tmp_path):
    skip_without_bold_letters(window.font())
    write_files(tmp_path / "data", {"x/1": "one", "x/2": "two", "y/1": "one", "y/2": "two"})
    scan_again(window)
    page = window.similar_folders_page
    window.show_page(page)
    page.find()
    wait_for_quiet(window)
    column, cell = 1, page.table.item(0, 1)

    def picture() -> tuple[int, int]:
        """How much ink is in the cell, and the last line with some: "data:x" stands on that."""
        window.repaint()
        image = page.table.viewport().grab(page.table.visualItemRect(cell)).toImage()
        ink = [sum(image.pixelColor(x, y).lightness() < 150 for x in range(image.width())) for y in range(image.height())]
        return sum(ink), max(y for y, dots in enumerate(ink) if dots)

    painter = page.table.itemDelegateForColumn(column)
    font = page.table.font()
    for size, height in product((12, 13, 14, 15), (29, 30)):  # the window uses 13
        font.setPixelSize(size)
        page.table.setFont(font)
        page.table.setRowHeight(0, height)
        page.table.setItemDelegateForColumn(column, painter)
        with_name, base_line = picture()
        page.table.setItemDelegateForColumn(column, None)  # as Qt draws it
        plain, plain_base_line = picture()
        assert with_name > plain  # bold letters have more ink
        assert base_line == plain_base_line, (size, height)  # at the same height as the text in the other columns


def test_memory_card_is_checked_without_adding_it(window, tmp_path, monkeypatch):
    write_files(tmp_path / "data", {"P/1": "one", "P/2": "two"})
    scan_again(window)
    write_files(tmp_path / "CARD", {"DCIM/1.JPG": "one", "DCIM/3.JPG": "new"})
    card = str((tmp_path / "CARD").resolve())
    tab, dialog = window.backup_check_page.folder_tab, window.copy_dialog
    window.check_folder(card)
    wait_for_quiet(window)
    assert f"Don't delete {card}: 1 of its 2 files" in tab.verdict.text() and column_texts(tab.table) == [f"{card}/DCIM/3.JPG"]
    assert tab.cleanup_button.isHidden() and not tab.copy_button.isHidden()
    (tmp_path / "new").mkdir()
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *arguments: str(tmp_path / "new"))
    tab.copy_button.click()
    dialog.target_button.click()
    wait_for_quiet(window)
    assert column_texts(dialog.table) == [f"{card}/DCIM/3.JPG"] and dialog.save_button.isEnabled()
    dialog.close()
    (tmp_path / "CARD/DCIM/3.JPG").unlink()
    tab.check()
    wait_for_quiet(window)
    assert f"Everything in {card}" in tab.verdict.text() and tab.verdict.property("tone") == "good"
    with window.session.catalog() as db:
        assert [root.name for root in list_roots(db)] == ["data"]


def cut_off_texts(dialog: QDialog) -> list[str]:
    """Texts in drop-down lists, boxes to tick and buttons for which there isn't enough room."""
    dialog.show()
    QApplication.processEvents()
    widgets = [widget for kind in (QComboBox, QAbstractButton) for widget in dialog.findChildren(kind) if widget.isVisible()]
    texts = [widget.currentText() if isinstance(widget, QComboBox) else widget.text() for widget in widgets]

    def needs(widget: QWidget, text: str) -> int:
        """A list says that it is big enough although it isn't, so its text is measured. 30 points are for the arrow and the edges."""
        return QFontMetrics(widget.font()).horizontalAdvance(text) + 30 if isinstance(widget, QComboBox) else widget.sizeHint().width()

    cut_off = [text for widget, text in zip(widgets, texts) if text and widget.width() < needs(widget, text)]
    dialog.close()
    return cut_off


def test_nothing_is_cut_off_in_the_new_dialogs(window, tmp_path):
    app.follow_system_style(QApplication.instance())  # as in the real window
    try:
        assert cut_off_texts(ScanOptionsDialog(window, "nas-photos", has_files_in_cloud=True)) == []
        dialog = window.rebuild_dialog
        dialog.ask("data:")
        wait_for_quiet(window)
        QApplication.processEvents()
        assert "3 files" in dialog.state.currentText() and cut_off_texts(dialog) == []
        window.retire_dialog.ask("this computer")
        wait_for_quiet(window)
        assert cut_off_texts(window.retire_dialog) == []
    finally:
        QApplication.instance().setStyleSheet("")


def test_folder_to_scan_can_be_pasted_in_any_way():
    """Before, only a path inside of the root was understood. For a pasted path, the answer was that this folder doesn't exist."""
    here = {"name": "nas", "path": "/Volumes/nas", "address": "/Volumes/nas"}
    there = {"name": "server", "path": "/srv/data", "address": "ssh://me@server/srv/data"}
    whole_disk = {"name": "disk", "path": "/", "address": "/"}
    for text in ("Photos/2024", " Photos/2024/ ", "nas:Photos/2024", "/Volumes/nas/Photos/2024", "/Photos/2024"):
        assert _part_meant(text, here) == "Photos/2024"
    for text in ("x", "server:x", "/srv/data/x", "ssh://me@server/srv/data/x/"):
        assert _part_meant(text, there) == "x"
    assert {_part_meant(text, here) for text in ("", " ", "/", "nas:", "/Volumes/nas", "/Volumes/nas/")} == {""}
    assert _part_meant("/Volumes/nas too/x", here) == "Volumes/nas too/x" and _part_meant("/x/y", whole_disk) == "x/y"


def test_scan_with_options(window, tmp_path, monkeypatch):
    page = window.roots_page
    write_files(tmp_path / "data", {"x/new": "new", "y/new": "not in this part"})
    asked = []
    monkeypatch.setattr(scan_runner, "scan_address", lambda db, address, **options: asked.append((address, options)) or scan_address(db, address, **options))

    def answer(dialog) -> int:
        dialog.part.setText("x/")
        dialog.jobs.choose(1)
        dialog.stop_after.choose(3600.0)
        dialog.verify.setChecked(True)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(ScanOptionsDialog, "exec", answer)
    page.table.selectRow(0)
    page.scan_with_options()
    wait_for_quiet(window)
    [(address, options)] = asked
    assert address.endswith("/data/x") and (options["jobs"], options["verify"], options["download"]) == (1, True, False)
    with window.session.catalog() as db:
        assert "x/new" in catalog_state(db, "data") and "y/new" not in catalog_state(db, "data")
    monkeypatch.setattr(ScanOptionsDialog, "exec", lambda dialog: dialog.stop_after.addItem("now", 0.0) or dialog.stop_after.choose(0.0) or QDialog.DialogCode.Accepted)
    page.scan_with_options()
    wait_for_quiet(window)
    assert "The time is up" in page.scans.card._title.text() and "as you wanted" in page.scans.card._details.text()


def test_scan_of_a_folder_does_not_claim_that_all_of_the_root_was_scanned(window, tmp_path):
    page = window.roots_page
    page.scans.run([ScanRequest(str(tmp_path / "data/b"), "data")])
    wait_for_quiet(window)
    assert "data:b is scanned\n1 unchanged file" in page.scans.card.text()


def test_duplicates_are_shown_before_the_scan_ends(window, tmp_path, monkeypatch):
    seen = []
    window.session.catalog_changed.connect(lambda: seen.append(window.scans.is_running() if hasattr(window, "scans") else window.roots_page.scans.is_running()))
    write_files(tmp_path / "data", {"1": "same size", "2": "same size", "3": "of another size"})
    scan_again(window)
    assert seen[0] is True and seen[-1] is False  # once while it is running, and at its end


def test_disk_is_retired(window, tmp_path, monkeypatch):
    monkeypatch.setattr(disk_risks, "_disk_behind_root", lambda root: DiskBehind(root.name[:3], f"disk {root.name[:3]}"))
    for name, files in {"usb 1": {"1": "aaa"}, "usb 2": {"1": "aaa"}}.items():
        write_files(tmp_path / name, files)
        with window.session.catalog() as db:
            scan_tree(db, tmp_path / name, name)
    window.session.catalog_changed.emit()
    tab, dialog, copying = window.backup_check_page.disks_tab, window.retire_dialog, window.copy_dialog
    tab.check()
    wait_for_quiet(window)
    tab.disks.selectRow(column_texts(tab.disks).index("disk usb"))
    tab.retire_button.click()
    wait_for_quiet(window)
    assert "disk usb can't go yet: 2 files" in dialog.verdict.text() and not dialog.remove_button.isEnabled() and dialog.copy_button.isEnabled()
    (tmp_path / "data/copies").mkdir()
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *arguments: str(tmp_path / "data/copies"))
    dialog.copy_button.click()
    copying.target_button.click()
    wait_for_quiet(window)
    assert copying.table.rowCount() == 1  # although the other root on this disk has a copy
    copying.close()
    write_files(tmp_path / "data", {"copies/1": "aaa"})
    scan_again(window)
    wait_for_quiet(window)
    assert "disk usb can go" in dialog.verdict.text() and dialog.remove_button.isEnabled()
    monkeypatch.setattr(retire_dialog, "confirm", lambda *arguments: True)
    dialog.remove_button.click()
    wait_for_quiet(window)
    with window.session.catalog() as db:
        assert [root.name for root in list_roots(db)] == ["data"]
    assert not dialog.isVisible() and (tmp_path / "usb 1/1").exists()


@pytest.mark.parametrize("why", ["time is up", "cancelled", "failed"])
def test_verify_that_is_stopped_shows_the_damage_that_it_has_found(window, tmp_path, monkeypatch, notified, why):
    """The next one wouldn't report that again: the damaged content is in the catalog then."""
    page = window.roots_page
    details = (tmp_path / "data/a.txt").stat()
    (tmp_path / "data/a.txt").write_text("BAD!")
    os.utime(tmp_path / "data/a.txt", ns=(details.st_atime_ns, details.st_mtime_ns))
    read = hashing.read_and_hash

    def read_and_stop(path, *arguments):
        outcome = read(path, *arguments)
        if path.name == "a.txt" and why == "time is up":
            monkeypatch.setattr(results, "time", SimpleNamespace(monotonic=lambda: float("inf")))
        elif path.name == "a.txt" and why == "cancelled":
            page.scans._job.request_stop()
        elif path.name != "a.txt" and why == "failed" and (tmp_path / "data").exists():
            (tmp_path / "data").rename(tmp_path / "unplugged")
        return outcome

    monkeypatch.setattr(hashing, "read_and_hash", read_and_stop)
    monkeypatch.setattr(scan_runner, "is_somebody_looking", lambda: False)
    page.scans.run([ScanRequest(str(tmp_path / "data"), "data", verify=True, jobs=1, stop_after=3600.0 if why == "time is up" else None)])
    wait_for_quiet(window)
    [dialog] = [widget for widget in QApplication.topLevelWidgets() if isinstance(widget, dialogs.ListDialog) and widget.isVisible()]
    assert column_texts(dialog.table) == ["a.txt"] and ("Damaged files in data?", "1 file has changed without being saved, e.g. a.txt") in notified
    assert why == "failed" or "The next verify begins from the start." in page.scans.card._details.text()
    dialog.close()


def test_hint_about_stopping_a_verify(window):
    dialog = ScanOptionsDialog(window, "nas", has_files_in_cloud=False)
    assert dialog.stop_hint.text() == "What was read until then is kept. The next scan goes on from there."
    dialog.verify.setChecked(True)
    assert dialog.stop_hint.text().startswith("The next verify begins from the start.")


def test_no_remark_about_a_disk_is_left_out(window, tmp_path, monkeypatch):
    """The dialog showed the first eight, and didn't say that there were more. One of the others could be the one that matters."""
    monkeypatch.setattr(disk_risks, "_disk_behind_root", lambda root: DiskBehind(root.name[:3], f"disk {root.name[:3]}"))
    for number in range(12):
        write_files(tmp_path / f"usb {number}", {"1": "same"})
        with window.session.catalog() as db:
            scan_tree(db, tmp_path / f"usb {number}", f"usb {number}")
    dialog = window.retire_dialog
    dialog.ask("disk usb")
    wait_for_quiet(window)
    assert "disk usb can go" in dialog.verdict.text() and dialog.remarks.text().count("•") == 1 + 12
    assert all(f"usb {number}: 1 file with a copy in data" in dialog.remarks.text() for number in range(12))
    dialog.close()


def test_copies_in_a_backup_are_wanted(window, tmp_path):
    write_files(tmp_path / "data", {"x/1": "one", "x/2": "two"})
    scan_again(window)
    write_files(tmp_path / "usb", {"x/1": "one", "x/2": "two"})
    with window.session.catalog() as db:
        scan_tree(db, tmp_path / "usb", "usb")
    window.session.catalog_changed.emit()
    duplicates, similar = window.duplicates_page, window.similar_folders_page
    duplicates.find()  # the window of the tests isn't on the screen, so it doesn't do that by itself
    wait_for_quiet(window)
    assert duplicates.tree.topLevelItemCount() == 3 and duplicates.also_backups.isHidden()  # one of them is only in data
    window.show_page(window.roots_page)
    wait_for_quiet(window)
    row = column_texts(window.roots_page.table).index("usb")
    next(action for action in window.roots_page.table.row_menu(row).actions() if action.text().startswith("Backup")).trigger()
    wait_for_quiet(window)
    assert "backup" in column_titled(window.roots_page.table, "State")[row]
    for page in (duplicates, similar):
        page.find()
        wait_for_quiet(window)
        assert not page.also_backups.isHidden() and page.also_backups.text() == "also usb"
    assert duplicates.tree.topLevelItemCount() == 1 and similar.table.rowCount() == 0
    duplicates.also_backups.click()
    duplicates.find()
    wait_for_quiet(window)
    assert duplicates.tree.topLevelItemCount() == 3
    assert window.find_file_page.search_tab.also_backups.isHidden()


def test_note_about_a_root(window, tmp_path, monkeypatch):
    page = window.roots_page
    column = roots_page.NOTE_COLUMN
    assert page.table.isColumnHidden(column) and page.table.horizontalHeaderItem(column).text() == "Note"
    page.table.selectRow(0)
    monkeypatch.setattr(QInputDialog, "getText", lambda *arguments, **options: ("the blue one", True))
    page.edit_note()
    wait_for_quiet(window)
    assert not page.table.isColumnHidden(column) and column_texts(page.table, column) == ["the blue one"]
    monkeypatch.setattr(QInputDialog, "getText", lambda *arguments, **options: ("", True))
    page.edit_note()
    wait_for_quiet(window)
    assert page.table.isColumnHidden(column)


def test_backup_on_the_same_disk_or_not_seen_for_a_long_time_is_no_good_news(window, tmp_path, monkeypatch):
    disks = {}
    monkeypatch.setattr(disk_risks, "_disk_behind_root", lambda root: DiskBehind(disks.get(root.name, root.name), "x"))
    shutil.copytree(tmp_path / "data", tmp_path / "copy")
    with window.session.catalog() as db:
        scan_tree(db, tmp_path / "copy", "copy")
    window.session.catalog_changed.emit()
    page = window.backup_check_page
    window.show_page(page)

    def ask(tab) -> tuple[str, str]:
        page.tabs.setCurrentWidget(tab)
        tab.check()
        wait_for_quiet(window)
        return tab.verdict.property("tone"), tab.remarks.text()

    page.without_backup_tab.root_choice.choose("data")
    assert ask(page.without_backup_tab) == ask(page.disks_tab) == ("good", "")
    assert column_titled(page.disks_tab.disks, "Last scan") == [format_day(datetime.now(timezone.utc).isoformat())] * 2
    disks.update(data="one disk", copy="one disk")
    tone, remarks = ask(page.without_backup_tab)
    assert tone == "neutral" and "only have copies on the same disk, in copy" in remarks
    disks.clear()
    with window.session.catalog() as db:
        let_days_pass(db, 100)
    for tab in (page.without_backup_tab, page.disks_tab, page.lost_tab):
        tone, remarks = ask(tab)
        assert tone == ("good" if tab is page.lost_tab else "neutral") and ("a long time" in remarks) == (tab is not page.lost_tab)


@pytest.fixture
def clock(monkeypatch) -> SimpleNamespace:
    """Says what time it is for answers that get old. `clock.minutes` is how much later it is."""
    later = SimpleNamespace(minutes=0)
    monkeypatch.setattr(widgets, "time", SimpleNamespace(time=lambda: time.time() + 60 * later.minutes))
    return later


def test_window_remembers_which_folders_could_go(window, tmp_path, monkeypatch):
    """Whoever checks two folders that are copies of each other hears twice that all is well, and could delete both."""
    monkeypatch.setattr(disk_risks, "_disk_behind_root", lambda root: DiskBehind(root.name, f"disk {root.name}"))
    write_files(tmp_path / "data", {"first/1": "1", "first/2": "2", "second/1": "1", "second/2": "2"})
    scan_again(window)
    page, dialog = window.backup_check_page, window.retire_dialog

    def ask(folder: str) -> tuple[str, str]:
        page.check_folder(folder)
        wait_for_quiet(window)
        return page.folder_tab.verdict.property("tone"), page.folder_tab.verdict.text()

    assert ask("data:first") == ask("data:first") and ask("data:first")[0] == "good" and "delete only one folder" in page.folder_tab.remarks.text()
    assert ask("data:second") == ("neutral", "Either data:second can go or data:first, but not both: 2 files would be gone!")
    assert ask("data:first") == ("neutral", "Either data:first can go or data:second, but not both: 2 files would be gone!")
    # A whole disk counts, too.
    write_files(tmp_path / "usb", {"1": "1", "2": "2"})
    with window.session.catalog() as db:
        scan_tree(db, tmp_path / "usb", "usb")
    scan_again(window)
    assert ask("data:first")[0] == ask("data:second")[0] == "good"  # there is a third copy now
    dialog.ask("disk usb")
    wait_for_quiet(window)
    answer = "Delete only one of these: disk usb, data:first, data:second. Otherwise, 2 files can be gone!"
    assert (dialog.verdict.property("tone"), dialog.verdict.text()) == ("neutral", answer)
    dialog.close()
    assert ask("data:first") == ("neutral", "Delete only one of these: data:first, data:second, usb:/. Otherwise, 2 files can be gone!")
    window.session.open_other_catalog(tmp_path / "other.db", may_be_new=True)
    assert window.session.could_go == []


def test_lost_files_are_discarded_on_purpose(window, tmp_path, monkeypatch):
    write_files(tmp_path / "data", {"old/x/1": "one", "old/2": "two", "old/copy": "other"})
    scan_again(window)
    shutil.rmtree(tmp_path / "data/old")
    scan_again(window)
    tab, dialog, marks = window.backup_check_page.lost_tab, window.discard_dialog, window.discards_dialog
    window.show_page(window.backup_check_page)
    window.backup_check_page.tabs.setCurrentWidget(tab)
    tab.check()
    wait_for_quiet(window)
    assert sorted(column_texts(tab.table)) == ["data:old/2", "data:old/x/1"] and tab.verdict.property("tone") == "bad"
    tab.table.selectRow(column_texts(tab.table).index("data:old/x/1"))
    tab.discard_button.click()
    wait_for_quiet(window)
    assert dialog.what.text() == "data:old/x" and column_texts(dialog.table) == ["data:old/x/1"]
    dialog.above_button.click()
    wait_for_quiet(window)
    assert dialog.what.text() == "data:old" and "2 contents (6 B) of data:old will count as discarded on purpose." in dialog.verdict.text()
    dialog.what.setText("data:ol")  # what is shown isn't about that
    assert not dialog.mark_button.isEnabled() and dialog.table.rowCount() == 0
    dialog.what.setText("data:old")
    dialog.look()
    wait_for_quiet(window)
    dialog.note.setText("blurred")
    dialog.mark_button.click()
    wait_for_quiet(window)
    assert not dialog.isVisible() and "Please check again" in tab.verdict.text()
    tab.check()
    wait_for_quiet(window)
    assert tab.table.rowCount() == 0 and tab.verdict.text() == "Nothing is lost, apart from what you have discarded on purpose."
    assert "Not listed: 2 contents that you have discarded on purpose." in tab.remarks.text()
    window.find_file_page.look_up(sha256("one").hex())
    wait_for_quiet(window)
    assert "data:old, “blurred”" in window.find_file_page.places_tab.doubts_label.text()
    # All marks, and taking one back.
    marks.ask()
    wait_for_quiet(window)
    assert column_titled(marks.marks, "What") == ["data:old"] and column_titled(marks.marks, "Note") == ["blurred"]
    assert column_texts(marks.table) == ["data:old/2", "data:old/x/1"]
    monkeypatch.setattr(discard_dialogs, "confirm", lambda *arguments: True)
    marks.take_back_button.click()
    wait_for_quiet(window)
    assert marks.marks.rowCount() == 0 == marks.table.rowCount() and not marks.take_back_button.isEnabled()
    marks.marking_wanted.emit("")
    assert dialog.isVisible() and not marks.isVisible() and dialog.verdict.text() == "What was discarded on purpose?"
    dialog.list_wanted.emit()
    assert marks.isVisible() and not dialog.isVisible()
    marks.close()


def test_every_file_can_be_marked_as_discarded(window):
    dialog = window.discard_dialog
    window.find_file_page.look_up("data:d.txt")
    wait_for_quiet(window)
    menu = window.find_file_page.places_tab.places.row_menu(0)
    next(action for action in menu.actions() if action.text() == "Discarded on purpose…").trigger()
    wait_for_quiet(window)
    assert dialog.what.text() == "data:d.txt" and dialog.mark_button.isEnabled() and "1 of them is still there" in dialog.remarks.text()
    dialog.ask("data:a.txt")  # it has a copy
    wait_for_quiet(window)
    assert not dialog.mark_button.isEnabled() and "There is nothing to mark" in dialog.verdict.text()
    dialog.also_copies.click()
    wait_for_quiet(window)
    assert dialog.mark_button.isEnabled() and "You won't hear of it" in dialog.remarks.text()
    dialog.ask("data:nothing")
    wait_for_quiet(window)
    assert "doesn't know data:nothing" in dialog.verdict.text() and not dialog.mark_button.isEnabled() and not dialog.also_copies.isChecked()
    dialog.close()


def test_files_are_found_by_hash(window):
    page, whole = window.find_file_page, sha256("same").hex()
    page.search_tab.words.setText(whole[:8])
    page.search_tab.find()
    wait_for_quiet(window)
    assert sorted(column_texts(page.search_tab.table)) == ["a.txt", "c.txt"]
    menu = page.search_tab.table.row_menu(0)
    next(action for action in menu.actions() if action.text() == "Copy its hash (SHA-256)").trigger()
    assert QApplication.clipboard().text() == whole
    page.look_up(whole[:8])
    wait_for_quiet(window)
    assert page.places_tab.verdict.text() == "This content is in 2 places now."


def test_file_that_is_nowhere_else(window, tmp_path):
    """The only place is the file itself. That was good news before: "there"."""
    places = window.find_file_page.places_tab
    for name, tone, count in (("d.txt", "neutral", "only 1 place"), ("a.txt", "good", "2 places")):
        places.look_up(f"data:{name}")
        wait_for_quiet(window)
        assert (places.verdict.property("tone"), places.verdict.text()) == (tone, f"This content is in {count} now.")
    (tmp_path / "data/b/c.txt").unlink()
    places.look_up("data:a.txt")
    wait_for_quiet(window)
    assert places.verdict.property("tone") == "neutral" and "only 1 place now" in places.verdict.text()
    (tmp_path / "data/a.txt").unlink()
    places.look_up("data:a.txt")
    wait_for_quiet(window)
    assert places.verdict.property("tone") == "bad" and "exists nowhere anymore" in places.verdict.text()


def test_good_answers_get_old(window, tmp_path, clock, monkeypatch):
    """Else, somebody comes back after a day, sees that all is well, and deletes the folder, although its copies are gone since."""
    monkeypatch.setattr(disk_risks, "_disk_behind_root", lambda root: DiskBehind(root.name, f"disk {root.name}"))
    write_files(tmp_path / "usb", {"a.txt": "same"})
    write_files(tmp_path / "data", {"first/1": "1", "second/1": "1"})
    with window.session.catalog() as db:
        scan_tree(db, tmp_path / "usb", "usb")
    scan_again(window)
    tab, places, dialog = window.backup_check_page.folder_tab, window.find_file_page.places_tab, window.retire_dialog
    window.backup_check_page.check_folder("data:first")
    window.find_file_page.look_up("data:a.txt")
    dialog.ask("disk usb")
    wait_for_quiet(window)
    answers = [tab, places, dialog]
    assert [it.verdict.property("tone") for it in answers] == ["good"] * 3 and all(it.best_before.isActive() for it in answers)
    clock.minutes = 9
    for it in answers:
        it.best_before.look_at_the_clock()
    assert [it.verdict.property("tone") for it in answers] == ["good"] * 3
    clock.minutes = 11
    for it in answers:
        it.best_before.look_at_the_clock()
        assert it.verdict.property("tone") == "neutral" and it.verdict.text().startswith("That was true at ") and not it.best_before.isActive()
    dialog.close()
    # A bad one stays: it does no harm, and the list of files is still needed.
    window.backup_check_page.check_folder("data:")
    wait_for_quiet(window)
    assert tab.verdict.property("tone") == "bad" and not tab.best_before.isActive()


def test_what_would_be_gone_with_a_disk(window, tmp_path, monkeypatch):
    monkeypatch.setattr(disk_risks, "_disk_behind_root", lambda root: DiskBehind(root.name, f"disk {root.name}"))
    write_files(tmp_path / "usb", {"1": "aaa", "2": "only here"})
    with window.session.catalog() as db:
        scan_tree(db, tmp_path / "usb", "usb")
    window.session.catalog_changed.emit()
    tab = window.backup_check_page.disks_tab
    window.show_page(window.backup_check_page)
    window.backup_check_page.tabs.setCurrentWidget(tab)
    tab.check()
    wait_for_quiet(window)
    assert set(column_texts(tab.disks)) == {"disk data", "disk usb"} and "2 disks hold something" in tab.verdict.text()
    row = column_texts(tab.disks).index("disk usb")
    tab.disks.selectRow(row)
    wait_for_quiet(window)
    assert set(column_texts(tab.table)) <= {"usb:1", "usb:2"} and "usb:2" in column_texts(tab.table)
    window.session.catalog_changed.emit()
    assert tab.disks.rowCount() == 0 and "Please check again" in tab.verdict.text()


def test_folder_is_rebuilt_as_it_was(window, tmp_path, monkeypatch):
    write_files(tmp_path / "data", {"P/a": "one", "P/b": "two", "copy": "one"})
    scan_again(window)
    for name in "ab":
        (tmp_path / "data/P" / name).unlink()
    scan_again(window)
    tab, dialog = window.backup_check_page.lost_tab, window.rebuild_dialog
    window.show_page(window.backup_check_page)
    tab.check()
    wait_for_quiet(window)
    assert column_texts(tab.table) == ["data:P/b"]
    tab.table.selectRow(0)
    tab.rebuild_button.click()
    wait_for_quiet(window)
    assert dialog.isVisible() and dialog.folder.text() == "data:P" and "Choose a folder" in dialog.verdict.text()
    assert dialog.state.count() == 1 and "2 files" in dialog.state.currentText() and not dialog.save_button.isEnabled()
    (tmp_path / "new").mkdir()
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *arguments: str(tmp_path / "new"))
    dialog.target_button.click()
    wait_for_quiet(window)
    assert "1 of the 2 files of data:P" in dialog.verdict.text()
    assert column_texts(dialog.table) == ["b", "a"] and column_texts(dialog.table, 2) == ["", "data:copy"]
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *arguments: (str(tmp_path / "rebuild.sh"), ""))
    monkeypatch.setattr(dialogs, "confirm", lambda *arguments: False)
    dialog.save_button.click()
    wait_for_quiet(window)
    assert (tmp_path / "rebuild.sh").read_text().startswith("#!/bin/sh\n# hashtrail rebuild script\n")
    dialog.close()
    history = window.history_page
    key = next(key for key in history._scans if key[1] == 2)  # by hand: the scan before the files were deleted
    menu = QMenu()
    history._add_scan_actions(menu, key)
    next(action for action in menu.actions() if action.text().startswith("Rebuild a folder")).trigger()
    wait_for_quiet(window)
    assert dialog.isVisible() and dialog.folder.text() == "data:/" and "All 6 files" in dialog.verdict.text() or "of the 6 files" in dialog.verdict.text()
    dialog.close()


def test_damaged_files_are_listed_with_a_script_that_replaces_them(window, tmp_path, monkeypatch):
    write_files(tmp_path / "data", {"a": "good", "copy": "good"})
    scan_again(window)
    tab = window.backup_check_page.damaged_tab
    window.show_page(window.backup_check_page)
    tab.check()
    wait_for_quiet(window)
    assert tab.verdict.text() == "No damaged files are known, because nobody has looked yet." and tab.repair_button.isHidden()
    assert tab.verdict.property("tone") == "neutral"
    details = (tmp_path / "data/a").stat()
    (tmp_path / "data/a").write_text("bad!")
    os.utime(tmp_path / "data/a", ns=(details.st_atime_ns, details.st_mtime_ns))
    with window.session.catalog() as db:
        scan_tree(db, tmp_path / "data", "data", verify=True)
    window.session.catalog_changed.emit()
    assert "Please check again" in tab.verdict.text()
    tab.check()
    wait_for_quiet(window)
    assert column_texts(tab.table) == ["data:a"] and column_texts(tab.table, 3) == ["data:copy"] and not tab.repair_button.isHidden()
    script = tmp_path / "repair.sh"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *arguments: (str(script), ""))
    said = []
    monkeypatch.setattr(dialogs, "confirm", lambda parent, title, text, button: said.append(text) and False)
    tab.repair_button.click()
    wait_for_quiet(window)
    assert script.read_text().startswith("#!/bin/sh\n# hashtrail repair script\n") and "1 file will be replaced by an intact copy" in said[0]


def test_similar_folders_say_which_one_to_clean_up(window, tmp_path):
    trips = {f"Photos/trip {number % 4}/{number}": f"photo {number}" for number in range(20)}
    heap = {f"Downloads/{number}": f"photo {number}" for number in range(20)} | {"Downloads/setup": "setup"}
    write_files(tmp_path / "data", trips | heap | {"x/1": "one", "x/2": "two", "y/1": "one", "y/2": "two"})
    scan_again(window)
    window.show_page(window.similar_folders_page)
    page = window.similar_folders_page
    page.find()
    wait_for_quiet(window)
    assert column_texts(page.table, 1) == ["data:Photos", "data:x"]
    assert page.advice_label.isHidden() and page.clean_up_button.isHidden()  # no pair is selected
    page.table.selectRow(0)
    assert page.advice_label.text().startswith("B is probably the one to clean up: A sorts these files into 4 folders")
    assert not page.advice_label.isHidden() and page.clean_up_button.text() == "Clean up B…"
    page.table.selectRow(1)  # two copies with the same folders
    assert page.advice_label.isHidden() and page.clean_up_button.isHidden()
    page.table.selectRow(0)
    page.clean_up_button.click()
    wait_for_quiet(window)
    cleanup = window.cleanup_page
    assert window.page_stack.currentWidget() is cleanup
    assert (cleanup.folder.text(), cleanup.keep.text()) == ("data:Downloads", "data:Photos")
    assert cleanup.table.rowCount() == 20 and all(text.startswith("data:Photos/trip") for text in column_texts(cleanup.table, 2))


def test_catalog_that_is_a_link_is_opened_where_it_really_is(window, tmp_path):
    """Its log and its backups are there, too."""
    (tmp_path / "link.db").symlink_to(tmp_path / "other/real.db")
    assert window.open_catalog(tmp_path / "link.db", may_be_new=True)
    wait_for_quiet(window)
    assert window.session.catalog_path == (tmp_path / "other/real.db").resolve() and window.session.shows_other_catalog()


def test_errors_of_the_system_are_told_in_words(window, tmp_path, monkeypatch):
    """Not as "[Errno 2] No such file or directory: ...". On the command line, it is the same."""
    told = []
    monkeypatch.setattr(QMessageBox, "warning", lambda parent, title, text: told.append(text))
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *arguments: (str(tmp_path / "missing/list.sha256"), ""))
    dialogs.export_with_dialog(window, window.session, "data")
    wait_for_quiet(window)
    assert told == [f"{tmp_path / 'missing/list.sha256'}: No such file or directory."]
    assert dialogs.error_text(OSError(28, "No space left on device")) == "No space left on device."
    assert dialogs.error_text(OSError("something else")) == "something else"


def test_failed_search_is_shown_on_the_page(window, monkeypatch):
    def fail(*arguments, **options):
        raise ValueError("something unexpected")

    monkeypatch.setattr(similar_folders_page, "find_similar_folders", fail)
    window.similar_folders_page.find()
    wait_for_quiet(window)
    assert window.similar_folders_page.table.empty_text() == "something unexpected"


# --- the other pages -----------------------------------------------------------------------


def test_history_page_shows_what_the_selected_scan_changed(window, tmp_path):
    (tmp_path / "data/d.txt").rename(tmp_path / "data/renamed.txt")
    scan_again(window)
    history = window.history_page
    assert column_texts(history.table, 0) == ["2", "1"]  # the newest first
    history.table.selectRow(1)
    wait_for_quiet(window)
    assert column_texts(history.changes_table) == ["added"] * 3
    history.table.selectRow(0)
    wait_for_quiet(window)
    assert history.changes_title.text() == "Changes since scan 1: 1 moved"
    assert history.changes_table.item(0, 2).text() == "d.txt"


def test_history_page_says_which_part_was_scanned_and_if_it_was_stopped(window, tmp_path, monkeypatch):
    window.roots_page.scans.run([ScanRequest(str(tmp_path / "data/b"))])
    wait_for_quiet(window)
    with window.session.catalog() as db, pytest.raises(ScanCancelled):
        scan_tree(db, tmp_path / "data", "data", should_stop=lambda: True)
    window.session.catalog_changed.emit()
    wait_for_quiet(window)
    table = window.history_page.table
    assert column_titled(table, "Root") == ["data", "data:b", "data"]
    assert column_titled(table, "Kind") == ["scan, stopped", "scan", "scan"]


def test_find_file_page_lists_places_and_versions(window, tmp_path):
    page = window.find_file_page.places_tab
    page.look_up("data:a.txt")
    wait_for_quiet(window)
    assert page.places.rowCount() == 2  # a.txt and b/c.txt have the same content
    page.places.selectRow(0)
    wait_for_quiet(window)
    assert page.versions.rowCount() == 1

    page.look_up("data:missing.txt")
    wait_for_quiet(window)
    assert "doesn't know a file" in page.verdict.text() and page.places.rowCount() == 0


@pytest.mark.skipif(not hasattr(os, "chflags"), reason="only on a Mac")
def test_files_in_the_cloud_are_downloaded_after_a_question(window, tmp_path, monkeypatch):
    page, answers, asked = window.roots_page, [False, True], []
    monkeypatch.setattr(roots_page, "confirm", lambda parent, title, text, button: asked.append(text) or answers.pop(0))

    def download_action():
        return next(action for action in page.table.row_menu(0).actions() if action.text().startswith("Download from the cloud"))

    assert not download_action().isEnabled()  # there is nothing to download
    simulate_cloud(monkeypatch)
    write_files(tmp_path / "data", {"film.mp4": "film"})
    move_to_cloud(tmp_path / "data/film.mp4")
    scan_again(window)
    assert column_titled(page.table, "Only in cloud") == ["1"]
    download_action().trigger()
    assert "1 file of data is only in the cloud" in asked[0] and not page.scans.is_running()
    download_action().trigger()
    wait_for_quiet(window)
    assert column_titled(page.table, "Only in cloud") == ["0"] and column_titled(page.table, "Files") == ["4"]
    assert "downloaded to be read" in page.scans.card.text()


@pytest.mark.skipif(not hasattr(os, "chflags"), reason="only on a Mac")
@pytest.mark.parametrize("how", ["as usual", "with a tick", "in a new place", "wrong folder"])
def test_files_in_the_cloud_are_only_downloaded_for_a_new_folder_if_the_box_is_ticked(window, tmp_path, monkeypatch, how):
    simulate_cloud(monkeypatch)
    files_read, really_read = [], hashing.read_and_hash
    monkeypatch.setattr(hashing, "read_and_hash", lambda path, on_chunk: files_read.append(path.name) or really_read(path, on_chunk))
    if how == "in a new place":
        (tmp_path / "data").rename(tmp_path / "Drive")
    write_files(tmp_path / "Drive", {"film.mp4": "film"})
    move_to_cloud(tmp_path / "Drive/film.mp4")

    def answer(dialog):
        if how != "as usual":
            dialog.from_cloud.click()
        if how in ("in a new place", "wrong folder"):
            dialog.name_field.setText("data")
            dialog.go_ahead_button.click()  # this name is taken, so it asks
            dialog.is_moved.click()
        dialog.go_ahead_button.click()
        return dialog.result()

    monkeypatch.setattr(NewRootDialog, "exec", answer)
    monkeypatch.setattr(dialogs, "confirm", lambda *arguments: False)  # no, that is not the folder "data"
    window.receive([tmp_path / "Drive"])
    wait_for_quiet(window)
    page = window.roots_page
    in_cloud, report = dict(zip(column_texts(page.table), column_titled(page.table, "Only in cloud"))), page.scans.card.text()
    if how == "as usual":
        assert files_read == [] and in_cloud == {"data": "0", "Drive": "1"}
    elif how == "wrong folder":  # that is noticed before anything is downloaded
        assert files_read == [] and in_cloud == {"data": "0"} and "looks like a different folder" in report
    else:
        assert files_read == ["film.mp4"] and "1 file (4 B) was only in the cloud, and was downloaded to be read" in report
        assert in_cloud == ({"data": "0"} if how == "in a new place" else {"data": "0", "Drive": "0"})


def test_duplicates_page_shows_folders_with_the_most_waste(window, tmp_path):
    db = open_catalog(tmp_path / "catalog.db")
    write_files(tmp_path / "usb", {"old/a.txt": "same", "old/x.txt": "x" * 90, "new/x.txt": "x" * 90, "new/y.txt": "y" * 90})
    scan_tree(db, tmp_path / "usb", "usb")
    db.close()
    page = window.duplicates_page
    window.show()
    window.show_page(page)
    page.view.choose("folders")
    page.find()
    wait_for_quiet(window)
    assert page.lists.currentWidget() is page.folders
    assert column_texts(page.folders) == ["usb:old", "usb:new", "data:/"] and page.folders_hint.isVisible()
    assert page.wasted_card.value() == "98 B"
    row = column_texts(page.folders).index("usb:old")
    assert [page.folders.item(row, column).text() for column in range(1, 4)] == ["94 B", "100%", "2"]
    actions = {action.text(): action for action in page.folders.row_menu(row).actions()}
    actions["Clean it up…"].trigger()
    assert window.page_stack.currentWidget() is window.cleanup_page and window.cleanup_page.folder.text() == "usb:old"
    actions["Can it be deleted?"].trigger()
    wait_for_quiet(window)
    assert "Everything in usb:old" in window.backup_check_page.folder_tab.verdict.text()
    window.show_page(page)
    page.view.choose("files")
    page.find()
    wait_for_quiet(window)
    assert page.lists.currentWidget() is page.tree and page.tree.topLevelItemCount() == 2 and not page.folders_hint.isVisible()


def test_files_are_found_by_name_size_and_date(window, tmp_path):
    page = window.find_file_page
    tab = page.search_tab
    window.show()
    window.show_page(page)
    assert "Type a part of the name" in tab.table.empty_text() and not tab.is_searching()  # not everything at once
    tab.words.setText("B TXT")
    wait_until(lambda: tab.table.rowCount() == 1)  # without pressing Enter
    assert column_texts(tab.table) == ["c.txt"] and column_texts(tab.table, 1) == ["data:b"]
    tab.words.setText("nothing like that")
    wait_until(lambda: tab.table.empty_text() == "No file in the catalog matches.")
    tab.words.setText("a.txt")
    tab.changed.choose("between")
    assert tab.first_day.isVisible()
    tab.first_day.setDate(tab.first_day.date().addYears(-30))
    tab.last_day.setDate(tab.last_day.date().addYears(-31))  # the wrong way round
    tab.find()
    wait_for_quiet(window)
    assert tab.table.rowCount() == 0
    tab.changed.choose(None)
    tab.find()
    wait_for_quiet(window)
    assert column_texts(tab.table) == ["a.txt"] and tab.count_label.text().startswith("1 file (")

    actions = {action.text(): action for action in tab.table.row_menu(0).actions()}
    actions["Every place and version of this file"].trigger()
    wait_for_quiet(window)
    assert page.tabs.currentWidget() is page.places_tab and page.places_tab.places.rowCount() == 2

    page.tabs.setCurrentWidget(tab)
    (tmp_path / "data/a.txt").unlink()
    scan_again(window)
    window.show_page(page)
    wait_for_quiet(window)
    assert tab.table.rowCount() == 0  # it searches again by itself
    tab.also_gone.setChecked(True)
    wait_until(lambda: tab.table.rowCount() == 1)
    assert tab.table.item(0, 4).text().startswith("gone since ")


def test_backup_check_page_answers_all_three_questions(window, tmp_path):
    page = window.backup_check_page
    page.check_folder("data:b")
    wait_for_quiet(window)
    assert "also exists somewhere else" in page.folder_tab.verdict.text()
    page.check_folder(tmp_path / "data")  # a normal path works, too
    wait_for_quiet(window)
    assert "Don't delete data:/" in page.folder_tab.verdict.text()
    assert page.folder_tab.table.rowCount() == 3

    page.without_backup_tab.check()
    wait_for_quiet(window)
    assert page.without_backup_tab.table.rowCount() == 3  # there is no other root

    (tmp_path / "data/d.txt").unlink()  # its content exists nowhere else
    scan_again(window)
    page.lost_tab.check()
    wait_for_quiet(window)
    assert column_texts(page.lost_tab.table) == ["data:d.txt"]


@pytest.mark.parametrize("name", ["Old ", " Old", "Old\n", "Icon\r"])
def test_answers_are_about_exactly_the_folder_or_file_that_was_asked_about(window, tmp_path, name):
    # "Old" has a copy, "Old " (with a space at the end) hasn't. Mixing them up would be a fatal answer.
    write_files(tmp_path / "pool", {f"{name}/a.txt": "precious", f"{name.strip()}/a.txt": "a", "copy/a.txt": "a"})
    db = open_catalog(tmp_path / "catalog.db")
    scan_tree(db, tmp_path / "pool", "pool")
    db.close()
    page = window.backup_check_page
    for folder in (str(tmp_path / "pool" / name), f"pool:{name}"):
        window.check_folder(folder)
        wait_for_quiet(window)
        assert "Don't delete" in page.folder_tab.verdict.text()
        assert column_texts(page.folder_tab.table) == [f"pool:{name}/a.txt"]
    window.look_up_file(f"pool:{name}/a.txt")
    wait_for_quiet(window)
    assert column_texts(window.find_file_page.places_tab.places) == [f"pool:{name}/a.txt"]


def test_answer_from_the_last_scan_is_not_shown_as_certain(window, tmp_path):
    copy_folder(tmp_path / "data", tmp_path / "disks/usb")
    db = open_catalog(tmp_path / "catalog.db")
    scan_tree(db, tmp_path / "disks/usb", "usb")
    db.close()
    tab = window.backup_check_page.folder_tab
    window.check_folder("data:")
    wait_for_quiet(window)
    assert tab.verdict.property("tone") == "good"
    unplug(tmp_path / "disks/usb")
    window.check_folder("data:")
    wait_for_quiet(window)
    assert tab.verdict.property("tone") == "neutral" and "can't be looked at right now" in tab.remarks.text()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_files_without_backup_mentions_what_could_not_be_read(window, tmp_path):
    copy_folder(tmp_path / "data", tmp_path / "backup")
    write_files(tmp_path / "data", {"secret.txt": "secret"})
    (tmp_path / "data/secret.txt").chmod(0)
    db = open_catalog(tmp_path / "catalog.db")
    scan_tree(db, tmp_path / "data", "data")
    scan_tree(db, tmp_path / "backup", "backup")
    db.close()
    window.session.catalog_changed.emit()
    tab = window.backup_check_page.without_backup_tab
    tab.root_choice.choose("data")
    tab.check()
    wait_for_quiet(window)
    assert "Every file of data also exists" in tab.verdict.text() and tab.verdict.property("tone") == "neutral"
    assert "whether they have a backup is unknown, e.g. secret.txt" in tab.remarks.text()


def test_choosing_a_root_with_the_same_files_is_not_green(window, tmp_path):
    """A disk that was scanned once more after it got another name. The list "with copies in …" looks like a harmless filter."""
    with window.session.catalog() as db:
        db.execute("UPDATE root SET path = '/Volumes/data', name = 'old name'")
        db.commit()
        scan_tree(db, tmp_path / "data", "data")
    window.session.catalog_changed.emit()
    page = window.backup_check_page
    page.folder_tab.copies_in.choose("old name")
    window.check_folder("data:")
    page.without_backup_tab.root_choice.choose("data")
    page.without_backup_tab.backups_in.choose("old name")
    page.without_backup_tab.check()
    wait_for_quiet(window)
    for tab in (page.folder_tab, page.without_backup_tab):
        assert tab.verdict.property("tone") == "neutral", tab.verdict.text()
    assert "probably no real copies" in page.folder_tab.verdict.text() and "both are gone" in page.folder_tab.remarks.text()
    assert "Then they have no backup!" in page.without_backup_tab.remarks.text()


def test_answers_disappear_when_the_catalog_changes(window, tmp_path):
    """Nobody should delete a folder because of an answer from before the latest scan."""
    check, finding = window.backup_check_page.folder_tab, window.find_file_page.places_tab
    window.check_folder("data:b")
    window.look_up_file("data:a.txt")
    wait_for_quiet(window)
    assert "also exists somewhere else" in check.verdict.text() and finding.places.rowCount() == 2

    (tmp_path / "data/a.txt").unlink()  # the only copy of what is in "b"
    scan_again(window)
    assert "Please check again" in check.verdict.text()
    assert "Press “Find”" in finding.verdict.text() and finding.places.rowCount() == 0
    check.check()
    wait_for_quiet(window)
    assert "Don't delete data:b" in check.verdict.text()


def test_import_page_says_what_is_missing_and_imports(window, tmp_path):
    page = window.import_page
    assert not page.import_button.isEnabled() and page.problem_label.text() == "Add at least one list."
    (tmp_path / "old.sha256").write_text(f"{sha256('x').hex()}  /share/x.txt\n")
    page.add_files([str(tmp_path / "old.sha256")])
    page.root_choice.setCurrentText("nas")
    assert "nas is a new root" in page.problem_label.text()
    page.prefix.setText("/share")
    page.import_button.click()
    wait_for_quiet(window)
    assert "1 list imported into nas\nold.sha256: 1 new file" in page.progress.text()
    assert column_texts(window.roots_page.table) == ["data", "nas"]


# --- tables --------------------------------------------------------------------------------


def test_tables_sort_by_value_not_by_text(window, tmp_path):
    write_files(tmp_path / "data", {"big.txt": "x" * 10_000, "small.txt": "y" * 9})
    page = window.backup_check_page.without_backup_tab
    scan_again(window)
    page.check()
    wait_for_quiet(window)
    given_order = column_texts(page.table)
    assert given_order[0] == "data:big.txt"  # not sorted until the user clicks on a heading
    page.table.sortByColumn(1, Qt.SortOrder.AscendingOrder)
    assert column_texts(page.table, 1) == ["4 B", "4 B", "5 B", "9 B", "10.0 KB"]
    page.table.selectRow(4)
    assert page.table.selected_key().path == "big.txt"  # keys move together with their rows


def test_only_the_sorted_column_has_room_for_an_arrow(qt_app):
    """In all others, that room would be missing for long paths."""
    table = DataTable([Column("name", "Name"), Column("count", "Files", str, align_right=True)], stretch=["name"])
    table.set_rows([{"name": "a", "count": 1}])
    width_without_arrow = table.columnWidth(1)
    table.sortByColumn(1, Qt.SortOrder.DescendingOrder)
    width_with_arrow = table.horizontalHeader().sectionSizeHint(1)
    assert width_without_arrow < width_with_arrow == table.columnWidth(1)
    table.set_rows([{"name": "b", "count": 2}])
    assert table.columnWidth(1) == width_with_arrow


def test_refilled_tables_tell_about_the_selection_once(qt_app):
    """While old and new rows were mixed, asking for the selected one failed."""
    table = DataTable([Column("name", "Name")], stretch=["name"])
    table.set_rows([{"name": name} for name in "abcde"], keys="abcde")
    table.sortByColumn(0, Qt.SortOrder.DescendingOrder)
    table.select_key("a")
    selected = []
    table.itemSelectionChanged.connect(lambda: selected.append(table.selected_key()))
    table.set_rows([{"name": name} for name in "ade"], keys="ade")
    table.set_rows([{"name": name} for name in "de"], keys="de")
    assert selected == ["a", None]


# --- the window ----------------------------------------------------------------------------


def test_catalog_that_was_moved_away_is_not_replaced_by_an_empty_one(window, tmp_path):
    # The window looks into the catalog every few seconds. An empty one would look as if everything was lost.
    (tmp_path / "catalog.db").rename(tmp_path / "elsewhere.db")
    window.roots_page.automatic_scans.look()
    window.roots_page.automatic_scans_bar.refresh()
    wait_for_quiet(window)
    assert not (tmp_path / "catalog.db").exists()
    with pytest.raises(HashtrailError, match="There is no catalog at"), window.session.catalog():
        pass
    assert column_texts(window.roots_page.table) == ["data"]
    (tmp_path / "elsewhere.db").rename(tmp_path / "catalog.db")
    scan_again(window)
    assert "3 unchanged files" in window.roots_page.scans.card.text()


def test_opening_a_file_that_is_no_catalog_changes_nothing(window, tmp_path, monkeypatch):
    (tmp_path / "letter.db").write_text("Dear Sir or Madam, " * 100)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *arguments, **options: (str(tmp_path / "letter.db"), ""))
    errors = []
    monkeypatch.setattr(main_window, "show_error", lambda parent, error: errors.append(str(error)))
    window.choose_catalog()
    wait_for_quiet(window)
    assert "is not a hashtrail catalog" in errors[0]
    assert window.session.catalog_path == tmp_path / "catalog.db"
    assert column_texts(window.roots_page.table) == ["data"]


def test_closing_only_asks_while_a_scan_is_running(window, monkeypatch):
    questions = []
    monkeypatch.setattr(main_window, "confirm", lambda *arguments: questions.append(arguments) and False)
    window.show()
    let_it_finish = threading.Event()
    window.session.run_in_background(lambda *arguments: let_it_finish.wait(5), print, print, collects=True)
    assert not window.close() and len(questions) == 1  # "No": the window stays open
    let_it_finish.set()
    wait_for_quiet(window)

    window.duplicates_page.find()  # only a search: nothing is lost by closing
    assert window.close() and len(questions) == 1


def test_closing_stops_reading_a_big_file(window, monkeypatch):
    def read_until_stopped(db, what, should_stop):
        while not should_stop():
            time.sleep(0.005)
        raise ScanCancelled("Reading the file was cancelled.")

    monkeypatch.setattr(find_file_page, "resolve_content_hash", read_until_stopped)
    window.look_up_file("film.mp4")
    assert window.close()


def test_ctrl_c_in_the_terminal_closes_the_window(qt_app, tmp_path, monkeypatch):
    monkeypatch.setattr(app, "QSettings", lambda *names: QSettings(str(tmp_path / "s.ini"), QSettings.Format.IniFormat))
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)  # both are changed by the program,
    handler_before = signal.getsignal(signal.SIGINT)  # and put back after the test
    emergency_exit = QTimer()
    emergency_exit.timeout.connect(lambda: qt_app.exit(99))
    ctrl_c = threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGINT))

    def begin() -> None:  # as soon as the window is ready: on a busy computer, that alone can take many seconds
        ctrl_c.start()
        emergency_exit.start(30_000)

    QTimer.singleShot(0, begin)
    try:
        assert app.main(tmp_path / "catalog.db") == 0
    finally:
        emergency_exit.stop()
        ctrl_c.cancel()  # else, it could come during the next test, and all tests would crash
        if ctrl_c.is_alive():
            ctrl_c.join()
        signal.signal(signal.SIGINT, handler_before)
        qt_app.setStyleSheet("")


def test_closing_while_a_search_is_running_drops_its_result(window, capfd):
    """PyQt would crash if the result reached the deleted window."""
    other_window = MainWindow(window.session.catalog_path)  # its first queries are running now
    other_window.close()
    assert not other_window.session.is_busy()
    del other_window
    gc.collect()
    QApplication.processEvents()
    assert "QObject" not in capfd.readouterr().err  # Qt has nothing to complain about


def test_window_can_be_closed_even_if_a_disk_hangs(window, monkeypatch):
    disk_answers, ended = threading.Event(), []
    monkeypatch.setattr(session, "SECONDS_TO_STOP", 0.1)
    monkeypatch.setattr(main_window, "os", SimpleNamespace(_exit=ended.append))
    monkeypatch.setattr(main_window, "confirm", lambda *arguments: True)
    window.session.run_in_background(
        lambda db, report_progress, should_stop: disk_answers.wait(10), lambda result: None, lambda error: None, collects=True
    )
    window.close()
    assert ended == [1]  # the program ends, although a thread is still waiting
    disk_answers.set()


def test_disk_that_has_not_answered_is_looked_for_again(window, monkeypatch):
    # It may only have been asleep.
    page, answers = window.roots_page, ["disk doesn't answer", ""]
    monkeypatch.setattr(roots_page, "describe_state", lambda summary: answers.pop(0))
    page._look_again_timer.setInterval(10)
    page.refresh()
    wait_until(lambda: not answers)
    wait_for_quiet(window)
    assert column_titled(page.table, "State") == [""] and not page._look_again_timer.isActive()


def test_window_remembers_its_size(window, tmp_path):
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    first = MainWindow(window.session.catalog_path, settings)
    first.resize(790, 640)  # must fit on the invisible test screen
    first.activity_action.trigger()
    first.close()
    second = MainWindow(window.session.catalog_path, settings)
    assert second.size() == first.size() and second.height() == 640
    assert second.activity_action.isChecked() and not second.activity_panel.isHidden()
    second.close()


def test_thousands_of_events_reach_the_activity_log_in_a_few_steps(window):
    """One by one, they stopped the window for seconds, e.g. when 30,000 files were only in the cloud."""
    activity, steps = window.activity_log, []
    wait_for_quiet(window)
    activity.textChanged.connect(lambda: steps.append(1))
    log = structlog.get_logger("test")
    thread = threading.Thread(target=lambda: [log.info("path.unreadable", path=str(number)) for number in range(5000)])
    thread.start()
    thread.join()  # the window can't react yet
    wait_until(lambda: "path=4999" in activity.toPlainText())
    assert len(steps) <= 3
    assert activity.blockCount() == log_view.MAX_LINES and "path=1\n" not in activity.toPlainText()  # only the newest
    log.info("from the window itself")
    assert "from the window itself" in activity.toPlainText()


def test_shortcuts_lead_to_the_pages(window):
    [view_menu] = [action.menu() for action in window.menuBar().actions() if action.text() == "View"]
    [duplicates] = [action for action in view_menu.actions() if action.text() == "Duplicates"]
    assert duplicates.shortcut().toString() == "Ctrl+2"
    last_page = next(action for menu in window.menuBar().actions() for action in menu.menu().actions() if action.text() == "Import")
    assert last_page.shortcut().toString() == "Ctrl+0"  # it is the tenth
    duplicates.trigger()
    assert window.page_stack.currentWidget() is window.duplicates_page
    wait_for_quiet(window)


def test_menu_tells_which_version_this_is(window, monkeypatch):
    shown = []
    monkeypatch.setattr(QMessageBox, "about", lambda parent, title, text: shown.append(text))
    [view_menu] = [action.menu() for action in window.menuBar().actions() if action.text() == "View"]
    [about] = [action for action in view_menu.actions() if action.text() == "About hashtrail"]
    about.trigger()
    assert f"hashtrail {__version__}<" in shown[0] and "Claude Code" in shown[0]
