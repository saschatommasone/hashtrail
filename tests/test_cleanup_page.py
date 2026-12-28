"""Tests of the page "Clean up", and of the ways that lead to it. (What could go is tested in test_cleanup.py.)

Run without a screen (Qt's "offscreen" platform). Skipped if PyQt6 is not installed.
"""

import os
import shlex
import sys
import time

import pytest

pytest.importorskip("PyQt6.QtWidgets", reason="the GUI extra (PyQt6) is not installed")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QMimeData, QPointF, Qt, QUrl  # noqa: E402  (needs the platform set first)
from PyQt6.QtGui import QDragEnterEvent, QDropEvent  # noqa: E402
from PyQt6.QtWidgets import QApplication, QFileDialog, QMessageBox  # noqa: E402

from hashtrail.catalog.database import open_catalog  # noqa: E402
from hashtrail.gui import dialogs  # noqa: E402
from hashtrail.gui.main_window import MainWindow  # noqa: E402
from hashtrail.gui.pages import cleanup_page  # noqa: E402

from helpers import scan_tree, write_files  # noqa: E402

FILES = {
    "usb": {"old/a.jpg": "a", "old/b.jpg": "b", "old/sub/c.jpg": "c" * 2000, "old/sub/d.jpg": "d", "old/only here.jpg": "x", "a.jpg": "a"},
    "nas": {"Photos/a.jpg": "a", "Photos/b.jpg": "b", "Photos/c.jpg": "c" * 2000, "Photos/d.jpg": "d"},
}


@pytest.fixture(autouse=True)
def messages(monkeypatch) -> list[str]:
    """What the page tells. Nothing may wait for a click."""
    shown = []
    monkeypatch.setattr(dialogs, "confirm", lambda parent, title, text, button: shown.append(text))
    monkeypatch.setattr(dialogs, "show_error", lambda parent, error: shown.append(error.message))
    monkeypatch.setattr(QMessageBox, "exec", lambda box: shown.append(box.text()))
    return shown


@pytest.fixture
def window(qt_app, tmp_path):
    db = open_catalog(tmp_path / "catalog.db")
    for name, files in FILES.items():
        write_files(tmp_path / name, files)
        scan_tree(db, tmp_path / name, name)
    db.close()
    window = MainWindow(tmp_path / "catalog.db")
    wait_for_quiet(window)
    yield window
    window.session.stop_all_jobs()
    window.close()


def wait_for_quiet(window, timeout=10.0):
    deadline = time.monotonic() + timeout
    while window.session.is_busy():
        assert time.monotonic() < deadline, "timed out"
        QApplication.processEvents()
        time.sleep(0.002)


def look_up(window, folder: str, keep: str = ""):
    window.clean_up_folder(folder, keep)
    wait_for_quiet(window)
    return window.cleanup_page


def rows(page) -> dict[str, str]:
    """{what could go: the copy that stays}, as they are listed."""
    return {page.table.item(row, 0).text(): page.table.item(row, 2).text() for row in range(page.table.rowCount())}


def choose(menu, text: str) -> None:
    [entry] = [action for action in menu.actions() if action.text() == text]
    entry.trigger()


def save_as(page, window, monkeypatch, file) -> None:
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *arguments: (str(file) if file else "", ""))
    page.save_button.click()
    wait_for_quiet(window)


def test_files_that_could_go_are_listed(window, tmp_path):
    page = look_up(window, "usb:old")
    assert window.page_stack.currentWidget() is page and window.navigation.currentItem().text() == "Clean up"
    assert rows(page) == {
        "usb:old/a.jpg": "usb:a.jpg",
        "usb:old/b.jpg": "nas:Photos/b.jpg",
        "usb:old/sub/c.jpg": "nas:Photos/c.jpg",
        "usb:old/sub/d.jpg": "nas:Photos/d.jpg",
    }
    assert "4 of the 5 files in usb:old could go" in page.verdict.text() and page.verdict.property("tone") == "good"
    assert "1 file has no copy where one is needed" in page.remarks.text()

    page.min_size.choose(100_000)
    page.look_button.click()
    wait_for_quiet(window)
    assert rows(page) == {} and page.verdict.text() == "There is nothing to clean up in usb:old." and not page.save_button.isEnabled()
    page.min_size.choose(1)
    page = look_up(window, str(tmp_path / "nas"), "usb:old/sub")
    assert rows(page) == {"nas:Photos/c.jpg": "usb:old/sub/c.jpg", "nas:Photos/d.jpg": "usb:old/sub/d.jpg"}


def test_copies_in_the_same_folder(window):
    page = look_up(window, "usb:")
    assert "usb:old/a.jpg" in rows(page)  # because of the one on the NAS
    page = look_up(window, "usb:", "usb:old/sub")
    assert rows(page) == {}
    page.also_inside.click()
    page.look_button.click()
    wait_for_quiet(window)
    assert rows(page) == {"usb:old/a.jpg": "usb:a.jpg"}


def test_script_is_saved_and_explained(window, tmp_path, monkeypatch, messages):
    page = look_up(window, "usb:old", "nas:")
    save_as(page, window, monkeypatch, None)  # cancelled
    assert messages == []
    save_as(page, window, monkeypatch, tmp_path / "clean up.command")
    script = (tmp_path / "clean up.command").read_text()
    assert script.count("\nremove '") == 4 and "4 files (2.0 KB)" in script
    assert "4 files (2.0 KB) could go with it" in messages[0] and "Look through clean up.command" in messages[0]
    assert "Scan usb again" in messages[0]
    assert ("Double-click it" if sys.platform == "darwin" else "Run it in a terminal") in messages[0]
    assert (tmp_path / "usb/old/a.jpg").exists()  # nothing has happened yet

    write_files(tmp_path, {"letter.txt": "Dear all"})
    save_as(page, window, monkeypatch, tmp_path / "letter.txt")
    assert "isn't such a script of hashtrail, so it isn't replaced" in messages[1] and (tmp_path / "letter.txt").read_text() == "Dear all"
    save_as(page, window, monkeypatch, tmp_path / "it's.sh")  # a Mac would open this one in an editor
    command = "sh " + shlex.quote(str(tmp_path / "it's.sh"))
    assert f"Run it in a terminal: {command}" in messages[2]


def test_single_files_can_be_kept(window, tmp_path, monkeypatch):
    page = look_up(window, "usb:old")
    menu = page.table.row_menu(0)
    assert not any(action.text().startswith("Show") and not action.isEnabled() for action in menu.actions())
    choose(menu, "Keep this file")
    assert "usb:old/a.jpg" not in rows(page) and "3 of the 5 files" in page.verdict.text()
    assert "usb:old/a.jpg: you want to keep it" in page.remarks.text()
    page.table.sortByColumn(0, Qt.SortOrder.DescendingOrder)
    choose(page.table.row_menu(0), "Keep all 2 files in usb:old/sub")
    assert rows(page).keys() == {"usb:old/b.jpg"}
    save_as(page, window, monkeypatch, tmp_path / "cleanup.sh")
    assert (tmp_path / "cleanup.sh").read_text().count("\nremove '") == 1
    choose(page.table.row_menu(0), "Keep this file")
    assert rows(page) == {} and not page.save_button.isEnabled()


def test_list_can_be_shorter_than_the_script(window, tmp_path, monkeypatch):
    monkeypatch.setattr(cleanup_page, "MAX_ROWS", 2)
    page = look_up(window, "usb:old")
    assert len(rows(page)) == 2 and "The first 2 files are listed. The script has all of them." in page.remarks.text()
    save_as(page, window, monkeypatch, tmp_path / "cleanup.sh")
    assert (tmp_path / "cleanup.sh").read_text().count("\nremove '") == 4


def test_what_is_wrong_is_explained(window, tmp_path):
    for folder, keep, reason in (
        ("usb:typo", "", "The catalog has no files in usb:typo"),
        ("typo:x", "", "There is no root named 'typo'"),
        ("usb:old", "usb:old", "can't be cleaned up and stay as it is at the same time"),
        (str(tmp_path), "", "is not in any scanned folder"),
    ):
        page = look_up(window, folder, keep)
        assert reason in page.verdict.text() and page.verdict.property("tone") == "bad" and not page.save_button.isEnabled()


def test_old_list_disappears_when_the_catalog_changes(window, tmp_path):
    page = look_up(window, "usb:old")
    with window.session.catalog() as db:
        scan_tree(db, tmp_path / "nas", "nas")
    window.session.catalog_changed.emit()
    assert rows(page) == {} and "Please look again" in page.verdict.text() and not page.save_button.isEnabled()
    page.look()
    wait_for_quiet(window)
    assert len(rows(page)) == 4


def test_menu_that_is_still_open_when_the_list_disappears(window):
    """An automatic scan can end while somebody looks at the menu."""
    page = look_up(window, "usb:old")
    actions = {action.text(): action for action in page.table.row_menu(0).actions()}
    window.session.catalog_changed.emit()
    with pytest.MonkeyPatch.context() as patch:
        errors = []
        patch.setattr(sys, "excepthook", lambda *error: errors.append(error))
        actions["Keep this file"].trigger()
        assert not errors
    assert rows(page) == {} and "Please look again" in page.verdict.text()


def test_folder_can_be_dropped_or_chosen(window, tmp_path, monkeypatch):
    page = window.cleanup_page
    data = QMimeData()
    data.setUrls([QUrl.fromLocalFile(str(tmp_path / "usb/old/sub"))])
    how = (Qt.DropAction.CopyAction, data, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(page, QDragEnterEvent(QPointF(5, 5).toPoint(), *how))
    QApplication.sendEvent(page, QDropEvent(QPointF(5, 5), *how))
    wait_for_quiet(window)
    assert rows(page).keys() == {"usb:old/sub/c.jpg", "usb:old/sub/d.jpg"}
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *arguments: str(tmp_path / "nas/Photos"))
    page._choose_folder(page.keep)
    wait_for_quiet(window)
    assert page.keep.text() == str(tmp_path / "nas/Photos") and len(rows(page)) == 2


# --- the ways that lead there --------------------------------------------------------------


def test_duplicates_lead_to_their_folder(window):
    window.duplicates_page.find()
    wait_for_quiet(window)
    tree = window.duplicates_page.tree
    files = [group.child(index) for group in map(tree.topLevelItem, range(tree.topLevelItemCount())) for index in range(group.childCount())]
    [file] = [item for item in files if item.text(0) == "usb:old/sub/c.jpg"]
    choose(window.duplicates_page.menu_of(file), "Clean up its folder…")
    wait_for_quiet(window)
    assert window.cleanup_page.folder.text() == "usb:old/sub" and len(rows(window.cleanup_page)) == 2


def test_similar_folders_lead_to_what_they_have_in_common(window):
    page = window.similar_folders_page
    page.min_overlap.choose(0.5)
    page.find()
    wait_for_quiet(window)
    assert (page.table.item(0, 1).text(), page.table.item(0, 2).text()) == ("nas:/", "usb:/")
    choose(page.table.row_menu(0), "Clean up B: only what is also in A…")
    wait_for_quiet(window)
    assert (window.cleanup_page.folder.text(), window.cleanup_page.keep.text()) == ("usb:/", "nas:/")
    assert len(rows(window.cleanup_page)) == 5


def test_folder_that_has_to_stay_can_be_cleaned_up_nevertheless(window):
    tab = window.backup_check_page.folder_tab
    assert tab.cleanup_button.isHidden()
    window.check_folder("usb:old")
    wait_for_quiet(window)
    assert "Don't delete usb:old: 1 of its 5 files can't be found anywhere else." in tab.verdict.text()
    assert not tab.cleanup_button.isHidden()
    tab.cleanup_button.click()
    wait_for_quiet(window)
    assert window.page_stack.currentWidget() is window.cleanup_page and len(rows(window.cleanup_page)) == 4

    tab.copies_in.choose("nas")
    window.check_folder("usb:old")
    wait_for_quiet(window)
    tab.cleanup_button.click()
    wait_for_quiet(window)
    assert window.cleanup_page.keep.text() == "nas:/" and rows(window.cleanup_page)["usb:old/a.jpg"] == "nas:Photos/a.jpg"

    window.check_folder("usb:old")
    tab.copies_in.choose("")  # while it is still checking: the answer is about the choice before
    wait_for_quiet(window)
    tab.cleanup_button.click()
    wait_for_quiet(window)
    assert window.cleanup_page.keep.text() == "nas:/"

    for folder in ("nas:Photos", "usb:typo"):  # everything could go, so the whole folder can; or there is an error
        tab.copies_in.choose("")
        window.check_folder(folder)
        wait_for_quiet(window)
        assert tab.cleanup_button.isHidden()
