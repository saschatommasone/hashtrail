"""Tests of what the window does with the backups of the catalog and the log. (The backups are tested in test_backups.py.)

Run without a screen (Qt's "offscreen" platform). Skipped if PyQt6 is not installed.
"""

import os
import time
from contextlib import closing
from datetime import date

import pytest

pytest.importorskip("PyQt6.QtWidgets", reason="the GUI extra (PyQt6) is not installed")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication, QFileDialog, QMessageBox  # noqa: E402  (needs the platform set first)

from hashtrail import backups  # noqa: E402
from hashtrail.backups import back_up, choose_folder, list_backups, read_status  # noqa: E402
from hashtrail.catalog.database import open_catalog  # noqa: E402
from hashtrail.catalog.roots import list_roots  # noqa: E402
from hashtrail.gui import app, automatic_backups, backups_dialog, main_window  # noqa: E402
from hashtrail.gui.main_window import MainWindow  # noqa: E402
from hashtrail.gui.requests import WHERE, Request  # noqa: E402
from hashtrail.gui.scan_runner import ScanRequest  # noqa: E402
from hashtrail.timestamps import format_day  # noqa: E402

from helpers import scan_tree, write_files  # noqa: E402


@pytest.fixture(autouse=True)
def errors(monkeypatch) -> list[str]:
    """What the window complains about. Nothing may wait for a click."""
    shown = []
    monkeypatch.setattr(backups_dialog, "show_error", lambda parent, error: shown.append(error.message))
    monkeypatch.setattr(QMessageBox, "exec", lambda box: shown.append(box.text()))
    return shown


@pytest.fixture
def window(qt_app, tmp_path, monkeypatch):
    """The window, with a root that was scanned. It looks for a backup right after a scan, but not when it is opened."""
    monkeypatch.setattr(automatic_backups, "LOOK_AFTER_MS", 0)
    monkeypatch.setattr(automatic_backups, "FIRST_LOOK_AFTER_MS", 3_600_000)
    write_files(tmp_path / "data", {"a.txt": "a"})
    db = open_catalog(tmp_path / "catalog.db")
    scan_tree(db, tmp_path / "data", "data")
    db.close()
    window = MainWindow(tmp_path / "catalog.db")
    wait_for_quiet(window)
    yield window
    window.session.stop_all_jobs()
    window.close()


def wait_until(condition, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        QApplication.processEvents()
        time.sleep(0.002)


def wait_for_quiet(window):
    wait_until(lambda: not window.session.is_busy())


def folders_in(place) -> list[str]:
    return [backup.folder.name for backup in list_backups(place / "hashtrail.backups", "catalog.db")]


def shown_in(dialog) -> list[str]:
    return [dialog.table.item(row, 2).text() for row in range(dialog.table.rowCount())]


def open_dialog(window):
    window.backups_link.click()
    wait_for_quiet(window)
    return window.backups_dialog


def test_backup_is_made_after_a_scan(window, tmp_path):
    assert window.backups_link.text() == "No backup yet"
    window.roots_page.scans.run([ScanRequest(str(tmp_path / "data"))])
    wait_until(lambda: folders_in(tmp_path))
    wait_for_quiet(window)
    assert window.backups_link.text() == f"Last backup: {date.today()}" and window.backups_link.property("tone") == "neutral"
    window.roots_page.scans.run([ScanRequest(str(tmp_path / "data"))])
    wait_for_quiet(window)
    window.automatic_backups.look()
    wait_for_quiet(window)
    assert len(folders_in(tmp_path)) == 1  # one a day is enough


def test_backup_is_made_after_the_window_was_opened(window, tmp_path, monkeypatch):
    # Yesterday, it was closed right after the scan.
    monkeypatch.setattr(automatic_backups, "FIRST_LOOK_AFTER_MS", 0)
    second = MainWindow(tmp_path / "catalog.db")
    wait_until(lambda: folders_in(tmp_path))
    second.close()
    assert not second.automatic_backups._soon.isActive() and not second.automatic_backups._regularly.isActive()


def test_running_scan_comes_first(window, tmp_path):
    may_end = []
    window.session.run_in_background(
        lambda db, report_progress, should_stop: [time.sleep(0.01) for _ in range(1000) if not may_end and not should_stop()],
        on_success=lambda result: None, on_failure=lambda error: None, collects=True,
    )  # fmt: skip
    window.automatic_backups.look()
    assert not window.automatic_backups._is_looking
    may_end.append(True)
    wait_until(lambda: folders_in(tmp_path))  # and as soon as it is over, it looks again


def test_dialog_lists_the_backups_and_makes_one(window, tmp_path, errors):
    dialog = open_dialog(window)
    assert shown_in(dialog) == [] and dialog.table.empty_text() == "There is no backup yet."
    dialog.now_button.click()
    assert not dialog.now_button.isEnabled()  # until it is done
    wait_for_quiet(window)
    dialog.now_button.click()
    wait_for_quiet(window)
    assert len(shown_in(dialog)) == 2 and shown_in(dialog) == folders_in(tmp_path)
    assert "There are 2 backups" in dialog.summary.text() and "on the same disk" in dialog.summary.text()
    assert dialog.folder_label.text() == str(tmp_path / "hashtrail.backups") and dialog.problem.isHidden()
    assert window.backups_link.text() == f"Last backup: {date.today()}" and errors == []


def test_backup_whose_disk_is_gone(window, tmp_path, monkeypatch, errors):
    """The list was made before. Opening the backup must not make an empty catalog in its place: that would look like an empty backup."""
    monkeypatch.setattr(main_window, "show_error", lambda parent, error: errors.append(error.message))
    (tmp_path / "usb").mkdir()
    with window.session.catalog() as db:
        backup = choose_folder(db, tmp_path / "usb")
    dialog = open_dialog(window)
    (tmp_path / "usb").rename(tmp_path / "unplugged")
    dialog._open(backup)
    assert len(errors) == 1 and "isn't there anymore. Is its disk connected?" in errors[0]
    assert not (tmp_path / "usb").exists() and not window.session.shows_other_catalog()
    (tmp_path / "unplugged").rename(tmp_path / "usb")
    dialog._open(backup)
    assert len(errors) == 1 and window.session.catalog_path == backup.catalog


def test_own_catalog_that_is_gone_is_not_made_again(window, tmp_path, monkeypatch, errors):
    """Neither if somebody comes back to it from a backup, e.g. through the menu of the Finder."""
    monkeypatch.setattr(main_window, "show_error", lambda parent, error: errors.append(error.message))
    with window.session.catalog() as db:
        window.open_catalog(back_up(db).catalog)
    for file in tmp_path.glob("catalog.db*"):
        file.rename(tmp_path / f"moved {file.name}")
    window.carry_out(Request(WHERE, (str(tmp_path / "data/a.txt"),)))
    assert len(errors) == 1 and not (tmp_path / "catalog.db").exists()


def test_new_catalog_can_still_be_chosen(window, tmp_path, monkeypatch, errors):
    monkeypatch.setattr(main_window.QFileDialog, "getSaveFileName", lambda *arguments, **options: (str(tmp_path / "new/other.db"), ""))
    window.choose_catalog()
    assert (tmp_path / "new/other.db").exists() and window.session.shows_other_catalog() and errors == []


def test_going_back_to_a_backup(window, tmp_path, monkeypatch, errors):
    questions, told, answers = [], [], [False, True]
    monkeypatch.setattr(backups_dialog, "confirm", lambda parent, title, text, button: questions.append(text) or answers.pop(0))
    monkeypatch.setattr(QMessageBox, "information", lambda parent, title, text: told.append(text))
    dialog = open_dialog(window)
    assert not dialog.restore_button.isEnabled()
    dialog.now_button.click()
    wait_for_quiet(window)
    write_files(tmp_path / "data", {"new.txt": "new"})
    db = open_catalog(tmp_path / "catalog.db")
    scan_tree(db, tmp_path / "data", "data")
    db.close()
    window.session.catalog_changed.emit()
    wait_for_quiet(window)

    dialog.table.selectRow(0)
    dialog.restore_button.click()
    assert "Your files are not touched" in questions[0] and window.roots_page.table.item(0, 2).text() == "2"  # not yet
    dialog.restore_button.click()
    assert not dialog.restore_button.isEnabled() and window.session.is_collecting()  # so that no scan begins now
    wait_for_quiet(window)
    assert window.roots_page.table.item(0, 2).text() == "1" and "is saved as" in told[0] and errors == []
    assert len(shown_in(dialog)) == 2  # the state before is the newest one

    window.session.run_in_background(lambda *arguments: time.sleep(0.05), lambda result: None, lambda error: None, collects=True)
    dialog.table.selectRow(0)
    dialog.restore_button.click()
    assert len(questions) == 2 and "Please wait" in told[1]
    wait_for_quiet(window)


@pytest.mark.parametrize("problem", ["damaged", "gone", "empty", "new"])
@pytest.mark.parametrize("answer", ["Go back to it", "Quit", "Begin a new catalog"])
def test_window_offers_a_backup_if_the_catalog_is_damaged_or_gone(window, tmp_path, monkeypatch, errors, problem, answer):
    if problem == "damaged" and answer == "Begin a new catalog":
        return  # it isn't offered: the damaged one is still there
    db = open_catalog(tmp_path / "catalog.db")
    back_up(db)
    db.close()
    window.close()
    for file in tmp_path.glob("catalog.db-*"):
        file.unlink()
    (tmp_path / "catalog.db").write_bytes(b"x" * 10_000)
    if problem == "gone":
        (tmp_path / "catalog.db").unlink()
    elif problem != "damaged":  # e.g. after the disk was full
        (tmp_path / "catalog.db").write_bytes(b"")
    if problem == "new":  # another program has opened the empty file, so there is a catalog without any scan in it now
        open_catalog(tmp_path / "catalog.db").close()

    def click(box):
        [button] = [button for button in box.buttons() if button.text() == answer]
        monkeypatch.setattr(QMessageBox, "clickedButton", lambda self: button)

    monkeypatch.setattr(QMessageBox, "exec", click)
    monkeypatch.setattr(QMessageBox, "information", lambda parent, title, text: errors.append(text))
    can_open = app._prepare_catalog(tmp_path / "catalog.db")
    assert can_open == (answer != "Quit")
    if can_open:
        db = open_catalog(tmp_path / "catalog.db")
        assert len(list_roots(db)) == (1 if answer == "Go back to it" else 0)
        db.close()
    else:
        assert (tmp_path / "catalog.db").exists() == (problem != "gone")
    assert len(errors) == (problem == "damaged" and answer == "Go back to it")


def test_backups_of_a_former_catalog_are_shown(window, tmp_path, errors):
    """The catalog was lost, and a new one was begun by mistake. The way back must be in the list."""
    former = tmp_path / "former"
    former.mkdir()
    with closing(open_catalog(former / "catalog.db")) as db:
        write_files(tmp_path / "photos", {"a": "a"})
        scan_tree(db, tmp_path / "photos", "photos")
        old = back_up(db)
    old.folder.parent.rename(tmp_path / "hashtrail.backups")
    with closing(open_catalog(tmp_path / "catalog.db")) as db:
        new = back_up(db)
    assert new.folder.parent.name == "hashtrail.backups-2"
    dialog = open_dialog(window)
    names = shown_in(dialog)
    assert sorted(names) == sorted([new.folder.name, f"hashtrail.backups/{old.folder.name}"])
    assert "There are 2 backups" in dialog.summary.text() and errors == []


def test_folder_can_only_be_shown_when_it_is_known(window, monkeypatch, errors):
    def fail(db):
        raise PermissionError(13, "Permission denied")

    with monkeypatch.context() as broken:
        broken.setattr(backups_dialog, "look_at_backups", fail)
        dialog = open_dialog(window)
        assert "Permission denied" in dialog.summary.text() and not dialog.show_button.isEnabled()
    dialog.refresh()
    wait_for_quiet(window)
    assert "There is none yet." in dialog.summary.text() and dialog.show_button.isEnabled() and errors == []


def test_another_folder_can_be_chosen(window, tmp_path, monkeypatch, errors):
    (tmp_path / "usb").mkdir()
    dialog = open_dialog(window)
    answers = ["", str(tmp_path / "data"), str(tmp_path / "usb")]
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *arguments: answers.pop(0))
    dialog.folder_button.click()  # cancelled
    dialog.folder_button.click()
    wait_for_quiet(window)
    assert "hashtrail never writes to folders that it scans" in errors[0]
    assert dialog.folder_label.text() == str(tmp_path / "hashtrail.backups") and dialog.folder_button.isEnabled()
    dialog.folder_button.click()
    wait_for_quiet(window)
    assert len(errors) == 1 and len(shown_in(dialog)) == 1
    assert dialog.folder_label.text() == str((tmp_path / "usb/hashtrail.backups").resolve())


def test_problem_is_shown_until_it_is_solved(window, tmp_path, monkeypatch):
    (tmp_path / "usb").mkdir()
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *arguments: str(tmp_path / "usb"))
    dialog = open_dialog(window)
    dialog.folder_button.click()
    wait_for_quiet(window)
    (tmp_path / "usb").rename(tmp_path / "somewhere else")
    long_ago = "2026-01-31T10:00:00+00:00"
    backups._change_status(tmp_path / "catalog.db", made_at=long_ago, content="something else")
    window.automatic_backups.look()
    wait_for_quiet(window)
    assert window.backups_link.text() == f"Last backup: {format_day(long_ago)}" and window.backups_link.property("tone") == "bad"
    assert "Is its disk connected?" in dialog.problem.text() and not dialog.problem.isHidden()
    (tmp_path / "somewhere else").rename(tmp_path / "usb")
    window.automatic_backups.look()  # an hour later
    wait_for_quiet(window)
    assert window.backups_link.property("tone") == "neutral" and dialog.problem.isHidden() and len(shown_in(dialog)) == 2


def test_automatic_backups_can_be_switched_off(window, tmp_path):
    dialog = open_dialog(window)
    assert dialog.is_on.isChecked()
    dialog.is_on.click()
    wait_for_quiet(window)
    assert window.backups_link.text() == "Backups are off" and not read_status(tmp_path / "catalog.db").is_on
    window.roots_page.scans.run([ScanRequest(str(tmp_path / "data"))])
    wait_for_quiet(window)
    window.automatic_backups.look()
    wait_for_quiet(window)
    assert folders_in(tmp_path) == []
    dialog.is_on.click()  # what was missed is made up for right away
    wait_for_quiet(window)
    assert len(folders_in(tmp_path)) == 1 and dialog.is_on.isChecked()


def test_backup_can_be_looked_at(window, tmp_path):
    with window.session.catalog() as db:
        backup = back_up(db)
    write_files(tmp_path / "data", {"b.txt": "b"})
    window.roots_page.scans.run([ScanRequest(str(tmp_path / "data"))])
    wait_for_quiet(window)
    dialog = open_dialog(window)
    [entry] = [action for action in dialog.table.row_menu(0).actions() if action.text() == "Open it to look at it"]
    entry.trigger()
    wait_for_quiet(window)
    assert window.session.catalog_path == backup.catalog and dialog.isHidden()
    assert window.roots_page.table.item(0, 2).text() == "1"  # as many files as it had then
    # Its file has the same name as the catalog itself, so the window says where it is.
    assert window._catalog_label.text() == f"Other catalog\n{backup.folder.name}/catalog.db"
    assert window.backups_link.isHidden() and not window.backups_action.isEnabled()
    window.automatic_backups.look()  # no backups of backups
    wait_for_quiet(window)
    assert not (backup.folder / "hashtrail.backups").exists()

    window.open_catalog(tmp_path / "catalog.db")
    wait_for_quiet(window)
    assert window._catalog_label.text() == "Catalog\ncatalog.db"
    assert not window.backups_link.isHidden() and window.backups_action.isEnabled()
