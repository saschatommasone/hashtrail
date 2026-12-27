"""Tests of the page "Logs": searching while typing, and following a log that grows.

Run without a screen (Qt's "offscreen" platform). Skipped if PyQt6 is not installed. The search itself is tested
in test_logs.py.
"""

import json
import os
import time

import pytest

pytest.importorskip("PyQt6.QtWidgets", reason="the GUI extra (PyQt6) is not installed")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import Qt  # noqa: E402  (needs the platform set first)
from PyQt6.QtTest import QTest  # noqa: E402
from PyQt6.QtWidgets import QApplication, QFileDialog, QMessageBox  # noqa: E402

from hashtrail.catalog.database import open_catalog  # noqa: E402
from hashtrail.gui.main_window import MainWindow  # noqa: E402
from hashtrail.gui.pages import logs_page  # noqa: E402
from hashtrail.gui.pages.logs_page import LogsPage  # noqa: E402
from hashtrail.gui.scan_runner import ScanRequest  # noqa: E402
from hashtrail.gui.session import Session  # noqa: E402

from helpers import scan_tree, write_files  # noqa: E402


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def log_file(tmp_path):
    return tmp_path / "hashtrail.log.jsonl"


@pytest.fixture
def page(qt_app, tmp_path, monkeypatch):
    """The page alone, for the log next to a new catalog. It reacts without the usual pauses."""
    monkeypatch.setattr(logs_page, "TYPING_PAUSE_MS", 0)
    monkeypatch.setattr(logs_page, "LOOK_AGAIN_EVERY_MS", 5)
    db = open_catalog(tmp_path / "catalog.db")
    write_files(tmp_path / "nas", {"a.txt": "a"})
    scan_tree(db, tmp_path / "nas", "nas")  # so there is a root to choose
    db.close()
    page = LogsPage(Session(tmp_path / "catalog.db"))
    page.resize(900, 700)
    yield page
    page.close()
    page.session.stop_all_jobs()


def write_log(log_file, *entries: dict) -> None:
    with open(log_file, "a", encoding="utf-8") as file:
        for entry in entries:
            file.write(json.dumps({"level": "info", "timestamp": "2026-12-26T14:13:53Z", **entry}) + "\n")


def wait_until(condition, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        QApplication.processEvents()
        time.sleep(0.002)


def shown(page) -> list[str]:
    """The names of the events in the list."""
    return [page.table.item(row, 1).text() for row in range(page.table.rowCount())]


def wait_for(page, *events: str) -> None:
    wait_until(lambda: shown(page) == list(events))


def let_time_pass(seconds=0.1):
    QTest.qWait(int(seconds * 1000))


def test_list_follows_what_is_typed(page, log_file):
    write_log(log_file, {"event": "scan.started"}, {"event": "path.unreadable", "path": "Bilder/1.jpg"}, {"event": "scan.finished"})
    page.show()
    wait_for(page, "scan.finished", "path.unreadable", "scan.started")
    assert page.count_label.text() == "3 entries" and page.file_label.text() == str(log_file)

    QTest.keyClicks(page.search_field, "scan")
    wait_for(page, "scan.finished", "scan.started")
    QTest.keyClicks(page.search_field, " started")
    wait_for(page, "scan.started")
    assert page.count_label.text() == "1 entry"
    QTest.keyClicks(page.search_field, "x")
    wait_for(page)
    assert page.table.empty_text() == "Nothing in the log matches your search."
    page.search_field.clear()
    wait_until(lambda: len(shown(page)) == 3)


def test_lists_next_to_the_search_field_narrow_it_down(page, log_file):
    write_log(
        log_file,
        {"event": "path.unreadable", "root": "nas", "reason": "Permission denied"},
        {"event": "path.unreadable", "root": "nas", "reason": "only in the cloud, not on this Mac"},
        {"event": "scan.aborted", "root": "usb"},
    )
    page.show()
    wait_until(lambda: len(shown(page)) == 3)
    page.kind_choice.choose("Problems")
    wait_for(page, "scan.aborted", "path.unreadable")
    page.root_choice.choose("nas")
    wait_for(page, "path.unreadable")
    page.look_up("event=scan")  # e.g. for a scan of the history: what was chosen before doesn't matter
    wait_for(page, "scan.aborted")


def test_whole_entry_is_shown_and_leads_to_similar_ones(page, log_file):
    write_log(log_file, {"event": "scan.finished", "scan_id": 7, "errors": 0}, {"event": "scan.finished", "scan_id": 71}, {"event": "root.created"})
    page.show()
    wait_until(lambda: len(shown(page)) == 3)
    assert page.entry_title.text() == logs_page.NO_ENTRY_SELECTED
    page.table.selectRow(2)
    assert page.entry_title.text().startswith("scan.finished, 2026-12-26")
    assert "errors     0" in page.entry_text.toPlainText()  # the list leaves it out

    menu = {action.text(): action for action in page.table.row_menu(2).actions()}
    menu["Copy as JSON"].trigger()
    assert json.loads(QApplication.clipboard().text())["scan_id"] == 7
    menu["Only show “scan.finished”"].trigger()
    wait_for(page, "scan.finished", "scan.finished")
    menu["Only show scan 7"].trigger()
    wait_for(page, "scan.finished")
    assert page.search_field.text() == "event=scan.finished scan_id=7"
    assert page.table.item(0, 3).text() == "7" and "errors     0" in page.entry_text.toPlainText()  # still selected
    assert "Only show scan" not in " ".join(action.text() for action in _menu_of_event(page, "root.created"))


def test_end_of_a_scan_leads_to_the_files_that_it_could_not_read(page, log_file, monkeypatch):
    # Before, there were only the 2,000 newest entries of the scan: all of them files that are only in the cloud.
    monkeypatch.setattr(logs_page, "MAX_ENTRIES_SHOWN", 5)
    in_cloud = {"event": "path.unreadable", "scan_id": 7, "reason": "only in the cloud, not on this Mac"}
    write_log(
        log_file,
        {"event": "path.unreadable", "scan_id": 7, "path": "1.txt", "reason": "Permission denied"},
        {"event": "path.unreadable", "scan_id": 7, "path": "2.txt", "reason": "Input/output error"},
        *[in_cloud] * 9,
        {"event": "scan.finished", "scan_id": 7, "unreadable": 2, "only_in_cloud": 9},
        {"event": "scan.finished", "scan_id": 8, "unreadable": 0, "only_in_cloud": 0},
    )
    page.show()
    wait_until(lambda: len(shown(page)) == 5)
    assert not any("could not be read" in action.text() for action in page.table.row_menu(0).actions())
    menu = {action.text(): action for action in page.table.row_menu(1).actions()}
    menu["Show what could not be read (2)"].trigger()
    wait_for(page, "path.unreadable", "path.unreadable")
    assert "2.txt" in page.table.item(0, 4).text() and "1.txt" in page.table.item(1, 4).text()


def _menu_of_event(page, event):
    page.look_up(event)
    wait_for(page, event)
    return page.table.row_menu(0).actions()


def test_new_entries_appear_by_themselves(page, log_file):
    page.show()
    wait_until(lambda: page.count_label.text() == "0 entries")  # there is no log yet
    assert page.table.empty_text() == "The log is empty."
    write_log(log_file, {"event": "first", "text": "to be copied"})
    wait_for(page, "first")
    page.table.selectRow(0)
    page.entry_text.selectAll()
    write_log(log_file, {"event": "second"})
    wait_for(page, "second", "first")
    assert page.entry_title.text().startswith("first")  # what the user looks at stays, also what is marked in it
    assert "to be copied" in page.entry_text.textCursor().selectedText()

    log_file.unlink()  # allowed at any time
    write_log(log_file, {"event": "new file"})
    wait_for(page, "new file")
    page.hide()
    write_log(log_file, {"event": "unseen"})
    let_time_pass()
    assert shown(page) == ["new file"]  # it only looks while somebody can see it
    page.show()
    wait_for(page, "unseen", "new file")


def test_new_entries_dont_push_older_ones_away_while_they_are_read(page, log_file):
    write_log(log_file, *({"event": f"event {number}"} for number in range(100)))
    page.show()
    wait_until(lambda: len(shown(page)) == 100)
    page.table.scrollToBottom()
    write_log(log_file, {"event": "new"})
    let_time_pass()
    assert len(shown(page)) == 100
    page.table.scrollToTop()
    wait_until(lambda: len(shown(page)) == 101)


def test_only_the_newest_entries_are_shown_if_there_are_many(page, log_file, monkeypatch):
    monkeypatch.setattr(logs_page, "MAX_ENTRIES_SHOWN", 5)
    write_log(log_file, *({"event": f"event-{number}"} for number in range(9)))
    page.show()
    wait_for(page, "event-8", "event-7", "event-6", "event-5", "event-4")
    assert page.count_label.text() == "The newest 5 entries. Search to see older ones."
    page.look_up("event-1")
    wait_for(page, "event-1")


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_log_that_cannot_be_read_is_explained_once(page, log_file, monkeypatch):
    write_log(log_file, {"event": "secret"})
    log_file.chmod(0)
    searches = []
    search_log = logs_page.search_log
    monkeypatch.setattr(logs_page, "search_log", lambda *arguments: searches.append(1) or search_log(*arguments))
    page.show()
    wait_until(lambda: page.table.empty_text() == "The log file can't be read: Permission denied.")
    let_time_pass()
    assert len(searches) == 1  # not again and again
    log_file.chmod(0o600)
    page.search_field.setText("secret")
    wait_for(page, "secret")


def test_log_file_is_shown_in_the_finder(page, log_file, monkeypatch):
    shown_files, messages = [], []
    monkeypatch.setattr(logs_page, "show_in_file_manager", lambda path: path.exists() and not shown_files.append(path))
    monkeypatch.setattr(QMessageBox, "information", lambda parent, title, text: messages.append(text))
    page.show_log_file()
    assert "There is no log file yet" in messages[0] and str(log_file) in messages[0]
    write_log(log_file, {"event": "first"})
    page.show_log_file()
    assert shown_files == [log_file] and len(messages) == 1


# --- together with the other pages ---------------------------------------------------------


@pytest.fixture
def window(qt_app, tmp_path):
    db = open_catalog(tmp_path / "catalog.db")
    db.close()
    window = MainWindow(tmp_path / "catalog.db")
    yield window
    window.session.stop_all_jobs()
    window.close()


def wait_for_quiet(window):
    wait_until(lambda: not window.session.is_busy())


def test_history_leads_to_the_log_of_a_scan(window, tmp_path):
    write_files(tmp_path / "data", {"a.txt": "a"})
    for _ in range(2):
        window.roots_page.scans.run([ScanRequest(str(tmp_path / "data"))])
        wait_for_quiet(window)
    window.logs_page.kind_choice.choose("Problems")
    [entry] = [action for action in window.history_page.table.row_menu(0).actions() if "in the log" in action.text()]
    entry.trigger()
    wait_for_quiet(window)
    page = window.logs_page
    assert window.page_stack.currentWidget() is page and window.navigation.currentItem().text() == "Logs"
    assert shown(page) == ["scan.finished", "scan.started"]
    assert {page.table.item(row, 3).text() for row in range(2)} == {"2"}


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_history_leads_to_the_files_that_a_scan_could_not_read(window, tmp_path):
    write_files(tmp_path / "data", {"a.txt": "a", "b.txt": "b", "c.txt": "c"})
    window.roots_page.scans.run([ScanRequest(str(tmp_path / "data"))])
    wait_for_quiet(window)
    (tmp_path / "data/d.txt").write_text("d")
    (tmp_path / "data/d.txt").chmod(0)
    window.roots_page.scans.run([ScanRequest(str(tmp_path / "data"))])
    wait_for_quiet(window)

    def menu_of(row):
        return {action.text(): action for action in window.history_page.table.row_menu(row).actions()}

    assert not any("could not be read" in text for text in menu_of(1))  # the first scan could read everything
    menu_of(0)["Show what could not be read (1)"].trigger()
    wait_for_quiet(window)
    page = window.logs_page
    assert window.page_stack.currentWidget() is page and shown(page) == ["path.unreadable"]
    assert "path=d.txt reason=Permission denied" in page.table.item(0, 4).text()


def test_scan_that_could_not_even_start_is_in_the_log(window, tmp_path):
    window.roots_page.scans.run([ScanRequest(str(tmp_path / "missing"), "usb")])
    wait_for_quiet(window)
    window.logs_page.kind_choice.choose("Problems")
    window.logs_page.find()
    wait_for_quiet(window)
    assert shown(window.logs_page) == ["scan.failed"]
    assert window.logs_page.table.item(0, 2).text() == "usb"
    assert "missing" in window.logs_page.table.item(0, 4).text()


def test_import_that_failed_is_in_the_log(window, tmp_path):
    (tmp_path / "old.sha256").write_text("no hashes in here\n")
    page = window.import_page
    page.add_files([str(tmp_path / "old.sha256")])
    page.root_choice.setCurrentText("nas")
    page.prefix.setText("/share")
    page.start_import()
    wait_for_quiet(window)
    window.logs_page.look_up("event=import")
    wait_for_quiet(window)
    assert shown(window.logs_page) == ["import.failed"]


def test_every_catalog_has_its_own_log(window, tmp_path, monkeypatch):
    write_log(tmp_path / "hashtrail.log.jsonl", {"event": "here"})
    window.show()
    window.show_page(window.logs_page)
    wait_until(lambda: "here" in shown(window.logs_page))
    (tmp_path / "other").mkdir()
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *arguments, **options: (str(tmp_path / "other/new.db"), ""))
    window.choose_catalog()
    wait_until(lambda: window.logs_page.file_label.text() == str(tmp_path / "other/hashtrail.log.jsonl"))
    wait_until(lambda: "here" not in shown(window.logs_page))


def test_search_field_can_be_reached_with_the_keyboard(window):
    window.show()
    window.activateWindow()
    assert QTest.qWaitForWindowActive(window)
    window.show_page(window.logs_page)
    window.navigation.setFocus()
    QTest.keyClick(window.navigation, Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)  # Command-F on a Mac
    assert window.logs_page.search_field.hasFocus()
    wait_for_quiet(window)
