"""Tests of the entries in the menu of the Finder, and of the way from there to an open window.

`services` in conftest.py stands in for the real folder of the Finder's actions.
"""

import os
import plistlib
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hashtrail import finder_actions
from hashtrail.cli import app
from hashtrail.errors import HashtrailError
from hashtrail.finder_actions import ACTIONS, are_on, switch_off, switch_on, update_if_needed

from helpers import scan_tree, write_files

pytest.importorskip("PyQt6.QtWidgets", reason="the GUI extra (PyQt6) is not installed")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QSettings  # noqa: E402
from PyQt6.QtWidgets import QApplication, QDialog, QMessageBox  # noqa: E402

from hashtrail.catalog.database import open_catalog  # noqa: E402
from hashtrail.gui import app as gui_app  # noqa: E402
from hashtrail.gui import main_window, requests  # noqa: E402
from hashtrail.gui.main_window import MainWindow  # noqa: E402
from hashtrail.gui.requests import ADD, CHECK, COMPARE, OPEN, WHERE, RequestInbox, hand_over, make_request  # noqa: E402


def information(action) -> dict:
    return plistlib.loads((action.folder / "Contents/Info.plist").read_bytes())


def command_of(action) -> str:
    workflow = plistlib.loads((action.folder / "Contents/Resources/document.wflow").read_bytes())
    return workflow["actions"][0]["action"]["ActionParameters"]["COMMAND_STRING"]


# --- the entries -----------------------------------------------------------------------------


def test_switching_them_on_and_off(services, tmp_path):
    assert not are_on()
    switch_on(tmp_path / "catalog.db")
    assert are_on() and sorted(folder.name for folder in services.iterdir()) == sorted(f"{action.title}.workflow" for action in ACTIONS)
    kinds = {action.request: information(action)["NSServices"][0]["NSSendFileTypes"] for action in ACTIONS}
    assert kinds["where"] == ["public.data"] and kinds["add"] == kinds["check"] == kinds["compare"] == ["public.folder", "public.volume"]
    assert [information(action)["NSServices"][0]["NSMenuItem"]["default"] for action in ACTIONS] == [action.title for action in ACTIONS]
    switch_off()
    assert not are_on() and list(services.iterdir()) == []


def test_actions_of_others_are_never_touched(services, tmp_path):
    other = services / f"{ACTIONS[0].title}.workflow"
    write_files(other, {"Contents/Info.plist": plistlib.dumps({"CFBundleIdentifier": "com.example.mine"})})
    write_files(services, {"My own.workflow/Contents/Info.plist": "damaged"})
    with pytest.raises(HashtrailError, match="which isn't from hashtrail"):
        switch_on(tmp_path / "catalog.db")
    switch_off()
    assert sorted(folder.name for folder in services.iterdir()) == sorted([other.name, "My own.workflow"])


def test_command_gets_any_name_as_it_is(services, tmp_path, monkeypatch):
    """The command is run here as macOS does it, but with a stand-in for hashtrail."""
    program = tmp_path / "it's a program"
    program.write_text(f'#!/bin/sh\nfor each in "$@"; do printf "%s\\n" "$each"; done > "{tmp_path}/arguments"\n')
    program.chmod(0o755)
    monkeypatch.setattr(finder_actions, "command_for_window", lambda: [str(program)])
    switch_on(tmp_path / "my $catalog.db")
    names = ["/a b/it's $(touch pwned).jpg", "/`x`; rm", "/ü"]
    for action in ACTIONS:
        subprocess.run(["/bin/sh", "-c", command_of(action), "sh", *names], check=True, cwd=tmp_path)
        deadline = time.monotonic() + 5
        while not (tmp_path / "arguments").exists() or (tmp_path / "arguments").read_text().count("\n") < 8:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert (tmp_path / "arguments").read_text().splitlines() == ["--catalog", f"{tmp_path}/my $catalog.db", "gui", "--do", action.request, *names]
        (tmp_path / "arguments").unlink()
    assert not (tmp_path / "pwned").exists()


def test_app_is_opened_by_macos(services, tmp_path, monkeypatch):
    program = tmp_path.resolve() / "Applications/hashtrail.app/Contents/MacOS/hashtrail"
    write_files(program.parent, {"hashtrail": ""})
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(program))
    switch_on(tmp_path / "catalog.db")
    assert command_of(ACTIONS[0]).startswith(f"/usr/bin/open -n -a {program.parents[2]} --args --catalog ")

    moved = tmp_path.resolve() / "Other place/hashtrail.app/Contents/MacOS/hashtrail"
    write_files(moved.parent, {"hashtrail": ""})
    monkeypatch.setattr(sys, "executable", str(moved))
    before = {action.title: command_of(action) for action in ACTIONS}
    update_if_needed()
    assert all("Other place" in command_of(action) and command_of(action) != before[action.title] for action in ACTIONS)
    assert information(ACTIONS[0])["HashtrailCatalog"] == str(tmp_path / "catalog.db")  # still the same
    changed_at = (ACTIONS[0].folder / "Contents/Info.plist").stat().st_mtime_ns
    update_if_needed()
    assert (ACTIONS[0].folder / "Contents/Info.plist").stat().st_mtime_ns == changed_at  # nothing to do

    monkeypatch.setattr(finder_actions, "is_in_temporary_place", lambda: True)
    with pytest.raises(HashtrailError, match="Please move hashtrail"):
        switch_on(tmp_path / "catalog.db")


@pytest.mark.skipif(sys.platform != "darwin", reason="only a Mac has plutil")
def test_files_are_correct_for_macos(services, tmp_path):
    switch_on(tmp_path / "catalog.db")
    files = [str(file) for file in services.rglob("*") if file.is_file()]
    assert len(files) == 2 * len(ACTIONS)
    assert subprocess.run(["plutil", "-lint", *files], capture_output=True, check=False).returncode == 0


def test_command(tmp_path, services):
    def run(*arguments):
        result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), *arguments])
        assert result.exit_code == 0, result.output
        return result.stdout

    write_files(tmp_path / "data", {"a": "a"})
    run("scan", str(tmp_path / "data"))
    assert "has no entries" in run("finder") and not services.exists()
    assert "“Where else is this file?”" in run("finder", "on") and are_on()
    assert "has no entries" in run("finder", "off")
    with pytest.raises(HashtrailError, match="Say which file"):
        CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), "gui", "--do", "where"], catch_exceptions=False)


# --- the way to an open window ---------------------------------------------------------------


@pytest.fixture
def window(qt_app, tmp_path, monkeypatch):
    monkeypatch.setattr(requests, "LOOK_EVERY_MS", 5)
    db = open_catalog(tmp_path / "catalog.db")
    for name, files in {"one": {"x/a": "a", "x/b": "b"}, "two": {"a": "a"}}.items():
        write_files(tmp_path / name, files)
        scan_tree(db, tmp_path / name, name)
    db.close()
    window = MainWindow(tmp_path / "catalog.db")
    wait_until(lambda: not window.session.is_busy())
    yield window
    window.session.stop_all_jobs()
    window.close()


def wait_until(condition, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        QApplication.processEvents()
        time.sleep(0.002)


def ask(window, action: str, *paths: Path) -> bool:
    """As another program does it, while the window goes on."""
    answers = []
    request = make_request(action, [str(path) for path in paths])
    asking = threading.Thread(target=lambda: answers.append(hand_over(window.first_catalog, request)), daemon=True)
    asking.start()
    wait_until(lambda: answers and not window.session.is_busy())
    return answers[0]


def test_every_request_is_done_by_the_open_window(window, tmp_path, monkeypatch):
    assert ask(window, WHERE, tmp_path / "two/a")
    assert window.isVisible() and window.find_file_page.places_tab.places.rowCount() == 2
    assert ask(window, CHECK, tmp_path / "one/x")
    assert "Don't delete one:x" in window.backup_check_page.folder_tab.verdict.text()
    assert ask(window, COMPARE, tmp_path / "one/x", tmp_path / "two")
    assert "All of B is also in A" in window.compare_page.verdict.text()
    assert ask(window, COMPARE, tmp_path / "one/x")
    assert "Which folder should it be compared with?" in window.compare_page.verdict.text() and window.compare_page.folder_b.text() == ""
    assert window.page_stack.currentWidget() is window.compare_page
    monkeypatch.setattr(QDialog, "exec", lambda dialog: True)  # the question about the name
    write_files(tmp_path / "three", {"c": "c"})
    assert ask(window, ADD, tmp_path / "three")
    wait_until(lambda: window.roots_page.table.rowCount() == 3)
    assert ask(window, OPEN, tmp_path / "one/x/b")  # as if it was dropped
    assert window.find_file_page.places_tab.places.rowCount() == 1
    assert not (tmp_path / "catalog.db.request.json").exists()


def test_other_catalog_is_not_asked(window, tmp_path):
    window.open_catalog(tmp_path / "other.db", may_be_new=True)
    wait_until(lambda: not window.session.is_busy())
    assert ask(window, WHERE, tmp_path / "two/a")
    assert window.session.catalog_path == tmp_path / "catalog.db" and window.find_file_page.places_tab.places.rowCount() == 2


def test_nothing_is_done_with_the_other_catalog_if_it_cannot_be_left(window, tmp_path, monkeypatch):
    """"Add to hashtrail" must not add the folder to an old copy of the catalog."""
    window.open_catalog(tmp_path / "other.db", may_be_new=True)
    wait_until(lambda: not window.session.is_busy())
    told, added = [], []
    monkeypatch.setattr(main_window, "show_error", lambda parent, error: told.append(error.message))
    monkeypatch.setattr(window.roots_page, "add_folders", added.append)
    with monkeypatch.context() as scanning:
        scanning.setattr(window.session, "is_collecting", lambda: True)
        window.carry_out(make_request(ADD, [str(tmp_path / "two")]))
    assert len(told) == 1 and "Please wait" in told[0] and added == []


def test_open_question_comes_first(window, tmp_path):
    box = QMessageBox(QMessageBox.Icon.Question, "x", "x", parent=window)
    box.open()
    window.carry_out(make_request(CHECK, [str(tmp_path / "one/x")]))
    assert window.page_stack.currentWidget() is window.roots_page
    box.close()
    wait_until(lambda: window.page_stack.currentWidget() is window.backup_check_page)


def test_without_a_window_nobody_takes_a_request(qt_app, tmp_path, monkeypatch):
    catalog = tmp_path / "catalog.db"
    request = make_request(WHERE, ["a"])
    assert request.paths == (os.path.join(os.getcwd(), "a"),)
    assert not hand_over(catalog, request) and not hand_over(tmp_path / "missing/catalog.db", request)
    inbox = RequestInbox(qt_app, catalog)  # a window that hangs: it doesn't look
    second = RequestInbox(qt_app, catalog)
    assert second._lock is None and not second._timer.isActive()  # only the first one takes requests
    monkeypatch.setattr(requests, "SECONDS_TO_ANSWER", 0.1)
    assert not hand_over(catalog, request)
    assert not list(tmp_path.glob("*.json")) and not list(tmp_path.glob("*.unfinished"))
    for damaged in ("", "[]", '{"action": 1}', "{"):
        (tmp_path / "catalog.db.request.json").write_text(damaged)
        inbox.look()
        assert not (tmp_path / "catalog.db.request.json").exists()
    inbox.close()
    assert not hand_over(catalog, request)


@pytest.mark.parametrize("has_hard_links", [True, False])
def test_requests_at_the_same_moment_do_not_get_lost(qt_app, tmp_path, monkeypatch, has_hard_links):
    def refuse(*places):
        raise PermissionError("not on this disk")

    if not has_hard_links:  # e.g. on exFAT
        monkeypatch.setattr(requests.os, "link", refuse)
    catalog, answers, received = tmp_path / "catalog.db", [], []
    inbox = RequestInbox(qt_app, catalog)
    inbox.received.connect(lambda request: received.append(request.paths[0]))
    names = [f"/{number}" for number in range(8)]
    everybody_is_ready = threading.Barrier(len(names))

    def click(name: str) -> None:
        everybody_is_ready.wait()
        answers.append(hand_over(catalog, make_request(WHERE, [name])))

    for name in names:
        threading.Thread(target=click, args=(name,), daemon=True).start()
    while len(answers) < len(names):
        inbox.look()
        time.sleep(0.001)
    inbox.close()
    if has_hard_links:
        assert answers == [True] * len(names) and sorted(received) == names
    else:  # nobody can be sure there, but whoever was told so was heard
        assert answers.count(True) >= 1 and len(received) == len(set(received))


def test_new_window_does_what_it_was_started_for(qt_app, tmp_path, monkeypatch):
    done = []
    monkeypatch.setattr(MainWindow, "carry_out", lambda window, request: done.append(request) or window.close())
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)  # it is changed by the program, and put back after the test
    monkeypatch.setattr(gui_app, "_close_on_ctrl_c", lambda window: None)
    monkeypatch.setattr(gui_app, "QSettings", lambda *names: QSettings(str(tmp_path / "s.ini"), QSettings.Format.IniFormat))
    request = make_request(CHECK, ["/x"])
    assert gui_app.main(tmp_path / "catalog.db", request) == 0 and done == [request]
    monkeypatch.setattr(gui_app, "hand_over", lambda catalog, request: True)
    assert gui_app.main(tmp_path / "catalog.db", request) == 0 and len(done) == 1  # another window has done it
    qt_app.setStyleSheet("")


def test_entries_are_switched_in_the_menu(window, services, tmp_path, monkeypatch):
    told = []
    monkeypatch.setattr(QMessageBox, "information", lambda parent, title, text: told.append(text))
    assert not window.finder_action.isChecked()
    window.finder_action.trigger()
    wait_until(lambda: not window.session.is_busy())
    assert are_on() and "Where else is this file?" in told[0]
    window.finder_action.trigger()
    wait_until(lambda: not window.session.is_busy())
    assert not are_on() and not window.finder_action.isChecked()
    window.open_catalog(tmp_path / "other.db", may_be_new=True)  # e.g. a backup, to look at it: the entries stay for much longer
    window.finder_action.trigger()
    wait_until(lambda: not window.session.is_busy())
    assert finder_actions._catalog_of(ACTIONS[0]) == tmp_path / "catalog.db"
