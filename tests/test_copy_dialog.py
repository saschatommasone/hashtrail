"""Tests of the dialog about what has to be copied before a folder can go. (What the script does is tested in test_copying.py.)"""

import os
import subprocess
import time
from pathlib import Path

import pytest

pytest.importorskip("PyQt6.QtWidgets", reason="the GUI extra (PyQt6) is not installed")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication, QFileDialog, QMessageBox  # noqa: E402

from hashtrail.catalog.database import open_catalog  # noqa: E402
from hashtrail.gui import dialogs  # noqa: E402
from hashtrail.gui.main_window import MainWindow  # noqa: E402

from helpers import scan_tree, write_files  # noqa: E402

FILES = {
    "usb": {**{f"old/{number}.jpg": f"photo {number}" for number in range(9)}, "old/only.txt": "only here", "else": "x"},
    "nas": {**{f"Photos/{number}.jpg": f"photo {number}" for number in range(9)}, "something": "y"},
}


@pytest.fixture(autouse=True)
def messages(monkeypatch) -> list[str]:
    """What the window tells. Nothing may wait for a click."""
    shown = []
    monkeypatch.setattr(dialogs, "confirm", lambda parent, title, text, button: shown.append(text))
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
    window.show()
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


def rows(dialog) -> dict[str, str]:
    table = dialog.table
    return {table.item(row, 0).text(): table.item(row, 2).text() for row in range(table.rowCount())}


def test_from_the_backup_check_to_a_folder_that_can_go(window, tmp_path, monkeypatch, messages):
    tab, dialog = window.backup_check_page.folder_tab, window.copy_dialog
    window.check_folder("nas:Photos")
    wait_for_quiet(window)
    assert not tab.copy_button.isVisible()  # it can go already
    window.check_folder("usb:old")
    wait_for_quiet(window)
    assert "Don't delete usb:old" in tab.verdict.text() and tab.copy_button.isVisible()
    tab.copy_button.click()
    assert dialog.isVisible() and "Where shall the copies go?" in dialog.verdict.text() and not dialog.save_button.isEnabled()

    answers = ["", str(tmp_path / "usb/old"), str(tmp_path / "nas")]
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *arguments: answers.pop(0))
    dialog.target_button.click()  # cancelled
    dialog.target_button.click()
    wait_for_quiet(window)
    assert "is in usb:old itself" in dialog.verdict.text() and dialog.verdict.property("tone") == "bad"
    dialog.target_button.click()
    wait_for_quiet(window)
    place = str((tmp_path / "nas/only.txt").resolve())
    assert rows(dialog) == {"usb:old/only.txt": place} and "1 file (9 B) of usb:old has to be copied" in dialog.verdict.text()

    script = tmp_path / "copy.sh"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *arguments: (str(script), ""))
    dialog.save_button.click()
    wait_for_quiet(window)
    assert "Now scan nas" in messages[0] and "Look through copy.sh" in messages[0] and not Path(place).exists()
    subprocess.run(["/bin/sh", str(script)], input=b"y\n", check=True, capture_output=True)

    db = open_catalog(tmp_path / "catalog.db")
    scan_tree(db, tmp_path / "nas", "nas")
    db.close()
    window.session.catalog_changed.emit()
    wait_for_quiet(window)
    assert "Nothing has to be copied" in dialog.verdict.text() and rows(dialog) == {} and not dialog.save_button.isEnabled()
    assert dialog.verdict.property("tone") == "good"
    write_files(tmp_path / "usb/old", {"new.txt": "just saved"})
    dialog._look()
    wait_for_quiet(window)
    assert "Don't delete usb:old yet" in dialog.verdict.text() and dialog.verdict.property("tone") == "bad"
    (tmp_path / "usb/old/new.txt").unlink()
    dialog.close()
    window.check_folder("usb:old")
    wait_for_quiet(window)
    # It can go now, too. But most of its copies are in the folder that was checked first, and that could go as well.
    assert tab.verdict.text().startswith("Either usb:old can go or nas:Photos, but not both") and not tab.copy_button.isVisible()


def test_only_copies_in_one_root_count(window, tmp_path):
    tab = window.backup_check_page.folder_tab
    tab.copies_in.choose("usb")  # all copies are in nas
    window.check_folder("usb:old")
    wait_for_quiet(window)
    tab.copy_button.click()
    window.copy_dialog._target = str(tmp_path / "nas")
    window.copy_dialog._look()
    wait_for_quiet(window)
    assert len(rows(window.copy_dialog)) == 10
    window.copy_dialog.close()


def test_folder_on_another_machine_is_not_taken_for_one_here(window, tmp_path):
    """The other folder of a pair can be on a NAS that is scanned over SSH. A folder here can have the same path."""
    db = open_catalog(tmp_path / "catalog.db")
    db.execute("UPDATE root SET host = 'ssh://nas' WHERE name = 'nas'")
    db.commit()
    db.close()
    page = window.similar_folders_page
    window.show_page(page)
    wait_for_quiet(window)
    actions = {action.text(): action for action in page.table.row_menu(0).actions()}
    actions["Copy to A what is only in B…"].trigger()
    wait_for_quiet(window)
    dialog = window.copy_dialog
    assert "is on another machine" in dialog.verdict.text() and rows(dialog) == {} and not dialog.save_button.isEnabled()
    dialog.close()


def test_from_a_pair_of_similar_folders(window, tmp_path):
    page = window.similar_folders_page
    window.show_page(page)
    wait_for_quiet(window)
    actions = {action.text(): action for action in page.table.row_menu(0).actions()}
    actions["Copy to A what is only in B…"].trigger()  # B is the bigger one
    wait_for_quiet(window)
    assert rows(window.copy_dialog) == {"usb:old/only.txt": str((tmp_path / "nas/Photos/only.txt").resolve())}
    window.copy_dialog.close()
