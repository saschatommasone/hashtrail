"""Tests of the scans that the window starts by itself. When a root is due is tested in test_schedule.py.

Run without a screen (Qt's "offscreen" platform). Skipped if PyQt6 is not installed.
"""

import os
import shutil
import threading
import time
from datetime import datetime, timedelta

import pytest

pytest.importorskip("PyQt6.QtWidgets", reason="the GUI extra (PyQt6) is not installed")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox  # noqa: E402  (needs the platform set first)

from hashtrail import launch_agent, notifications  # noqa: E402
from hashtrail.background_scans import scan_what_is_due  # noqa: E402
from hashtrail.backups import back_up  # noqa: E402
from hashtrail.catalog.database import open_catalog, save_copy  # noqa: E402
from hashtrail.catalog.lock import catalog_lock  # noqa: E402
from hashtrail.catalog.roots import (  # noqa: E402
    forget_root,
    list_roots,
    relocate_root,
    rename_root,
    require_root,
    set_root_schedule,
)
from hashtrail.catalog.scans import finish_scan, list_scans, start_scan  # noqa: E402
from hashtrail.gui import automatic_backups, automatic_scans, automatic_scans_bar, main_window, scan_runner  # noqa: E402
from hashtrail.gui.main_window import MainWindow  # noqa: E402
from hashtrail.gui.pages import roots_page  # noqa: E402
from hashtrail.gui.scan_runner import ScanRequest  # noqa: E402
from hashtrail.importing.manifest import import_manifests  # noqa: E402
from hashtrail.remote import connection  # noqa: E402
from hashtrail.scan import scanner  # noqa: E402
from hashtrail.settings import notification_file_for  # noqa: E402
from hashtrail.timestamps import utc_now  # noqa: E402

from helpers import let_days_pass, scan_tree, sha256, write_files  # noqa: E402


@pytest.fixture(autouse=True)
def no_dialogs(monkeypatch):
    """Nobody has started these scans, so nothing may pop up."""
    shown = []
    for kind in ("information", "warning", "critical"):
        monkeypatch.setattr(QMessageBox, kind, lambda parent, title, text: shown.append(text))
    monkeypatch.setattr(QMessageBox, "exec", lambda box: shown.append(box.text()))
    monkeypatch.setattr(QDialog, "exec", lambda dialog: shown.append(dialog.windowTitle()))
    yield shown
    assert not shown


@pytest.fixture
def window(qt_app, tmp_path, monkeypatch):
    """The window, with two roots that were scanned yesterday. Both have to be scanned every day."""
    monkeypatch.setattr(automatic_scans, "FIRST_LOOK_AFTER_MS", 3_600_000)  # the tests decide when
    db = open_catalog(tmp_path / "catalog.db")
    for name in ("one", "two"):
        write_files(tmp_path / name, {f"{number}.txt": f"{name} {number}" for number in range(10)})
        scan_tree(db, tmp_path / name, name)
        set_root_schedule(db, require_root(db, name), "day")
    let_days_pass(db, 1)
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


def look(window) -> None:
    """What the timer does every minute."""
    window.roots_page.automatic_scans.look()
    wait_for_quiet(window)


def scans_of(window, root: str) -> list[str]:
    """The status of every scan of a root."""
    with window.session.catalog() as db:
        return [scan["status"] for scan in list_scans(db, require_root(db, root).id)]


def card_text(window) -> str:
    card = window.roots_page.scans.card
    return "" if card.isHidden() else card.text()


def test_what_is_due_is_scanned_once_a_day(window, tmp_path):
    write_files(tmp_path / "one", {"new.txt": "new"})
    look(window)
    assert card_text(window) == "2 roots are scanned, as scheduled\none: 1 new, 10 unchanged files; read 3 B\ntwo: 10 unchanged files"
    look(window)
    assert scans_of(window, "one") == scans_of(window, "two") == ["complete"] * 2
    with window.session.catalog() as db:
        let_days_pass(db, 1)
    window.roots_page.automatic_scans._not_before.clear()  # a day later, that hour is over
    look(window)
    assert scans_of(window, "one") == ["complete"] * 3


def test_first_look_comes_by_itself(window, monkeypatch):
    window.roots_page.automatic_scans._soon.setInterval(10)
    window.roots_page.automatic_scans.look_soon()
    wait_until(lambda: window.roots_page.scans.is_running())
    wait_for_quiet(window)
    assert scans_of(window, "one") == ["complete"] * 2


def test_schedule_is_chosen_in_the_menu(window, tmp_path):
    page = window.roots_page
    schedule_column = [page.table.horizontalHeaderItem(i).text() for i in range(page.table.columnCount())].index("Schedule")

    def choose(text):
        page.table.select_key("one")
        [menu] = [action.menu() for action in page.table.row_menu(page.table.currentRow()).actions() if action.menu()]
        checked = [action.text() for action in menu.actions() if action.isChecked()]
        next(action for action in menu.actions() if action.text() == text).trigger()
        wait_for_quiet(window)
        return checked, page.table.item(0, schedule_column).text()

    assert choose("Every week") == (["Every day"], "every week")
    assert choose("Off") == (["Every week"], "off")
    assert choose("Every month") == (["Off"], "every month")
    look(window)
    assert scans_of(window, "one") == ["complete"]  # it was scanned yesterday, so not due for a month
    assert scans_of(window, "two") == ["complete"] * 2


def test_imported_root_has_no_schedule(window, tmp_path):
    (tmp_path / "old.sha256").write_text(f"{sha256('a').hex()}  a.txt\n")
    with window.session.catalog() as db:
        import_manifests(db, "old", [tmp_path / "old.sha256"], ".")
    window.session.catalog_changed.emit()
    wait_for_quiet(window)
    page = window.roots_page
    page.table.select_key("old")
    [entry] = [action for action in page.table.row_menu(page.table.currentRow()).actions() if action.menu()]
    assert not entry.isEnabled()


def test_missing_files_are_reported_without_a_question(window, tmp_path):
    for number in range(9):
        (tmp_path / f"one/{number}.txt").unlink()
    look(window)
    assert "one: many files are missing, so nothing was changed in the catalog. To decide what to do" in card_text(window)
    assert scans_of(window, "one") == ["complete", "aborted"] and scans_of(window, "two") == ["complete"] * 2
    window.roots_page.automatic_scans._not_before.clear()
    look(window)
    assert scans_of(window, "one") == ["complete", "aborted"]  # not again today


def test_machine_that_is_switched_off_is_tried_again_after_an_hour(window, monkeypatch):
    attempts = []
    monkeypatch.setattr(connection, "ssh_command", lambda address, command, options: attempts.append(1) or ["sh", "-c", "exit 255"])
    with window.session.catalog() as db:
        relocate_root(db, require_root(db, "one"), require_root(db, "one").path, "ssh://nas")
        set_root_schedule(db, require_root(db, "two"), None)
    look(window)
    assert len(attempts) == 1 and card_text(window).startswith("Nothing was scanned\none: ")
    look(window)
    assert len(attempts) == 1
    not_before = window.roots_page.automatic_scans._not_before
    assert timedelta(minutes=58) < not_before["one"] - datetime.now() <= timedelta(hours=1)
    not_before["one"] = datetime.now()
    look(window)
    assert len(attempts) == 2


@pytest.mark.parametrize("is_looking", [True, False])
def test_notification_if_nobody_is_looking(window, tmp_path, monkeypatch, notified, is_looking):
    monkeypatch.setattr(scan_runner, "is_somebody_looking", lambda: is_looking)
    monkeypatch.setattr(automatic_backups, "is_somebody_looking", lambda: is_looking)
    for file in (tmp_path / "one").iterdir():
        file.unlink()
    look(window)
    assert [title for title, _ in notified] == ([] if is_looking else ["The scan of one failed"])

    (tmp_path / "hashtrail.backups").write_text("no folder")  # so no backup is possible
    window.automatic_backups.look()
    wait_for_quiet(window)
    assert ("No backup of the catalog yet" in [title for title, _ in notified]) == (not is_looking)


def test_notifications_are_switched_in_the_menu(window, tmp_path, notified):
    action = window.notifications_action
    assert action.isChecked()
    action.trigger()
    wait_for_quiet(window)
    assert not notifications.are_on(tmp_path / "catalog.db") and notified == []
    action.trigger()
    wait_for_quiet(window)
    assert notifications.are_on(tmp_path / "catalog.db") and notified[0][0] == "This is how it looks"


def test_switch_for_notifications_is_never_about_a_backup(window, tmp_path, notified, monkeypatch):
    """Something in the folder of a backup would keep it from ever being deleted. And the user would still be disturbed."""
    with window.session.catalog() as db:
        backup = back_up(db)
    window.open_catalog(backup.catalog)
    window.notifications_action.trigger()
    wait_for_quiet(window)
    assert not notifications.are_on(tmp_path / "catalog.db") and not window.notifications_action.isChecked()
    window.notifications_action.trigger()
    monkeypatch.setattr(scan_runner, "is_somebody_looking", lambda: False)
    window.roots_page.scans.run([ScanRequest(str(tmp_path / "missing"))])
    wait_for_quiet(window)
    assert "is not a folder" in card_text(window)
    window.open_catalog(tmp_path / "catalog.db")
    wait_for_quiet(window)
    assert [title for title, _ in notified] == ["This is how it looks"]
    assert not notification_file_for(backup.catalog).exists()
    assert notifications.are_on(tmp_path / "catalog.db") and window.notifications_action.isChecked()


def test_nothing_starts_by_itself_after_the_user_has_stopped_a_scan(window):
    page = window.roots_page
    page.automatic_scans.look()
    wait_until(lambda: page.scans.is_running())
    page.scans.card.cancel_requested.emit()  # a click on Cancel
    wait_for_quiet(window)
    scans_so_far = scans_of(window, "one") + scans_of(window, "two")
    page.automatic_scans._not_before.clear()
    look(window)
    assert scans_of(window, "one") + scans_of(window, "two") == scans_so_far


def test_another_program_that_scans_is_no_problem(window, tmp_path):
    other_program = open_catalog(tmp_path / "catalog.db")
    with catalog_lock(other_program):
        look(window)
        assert card_text(window) == ""  # nothing to tell
    other_program.close()
    window.roots_page.automatic_scans._not_before.clear()  # an hour later
    look(window)
    assert scans_of(window, "one") == ["complete"] * 2


@pytest.fixture
def nothing_due(window):
    """Else, the next look would scan something, and the pages would be refreshed because of that."""
    with window.session.catalog() as db:
        for name in ("one", "two"):
            set_root_schedule(db, require_root(db, name), None)
    window.session.catalog_changed.emit()
    look(window)


def states_shown(window) -> dict[str, str]:
    """The last column of the page "Roots", for every root."""
    table = window.roots_page.table
    return {table.item(row, 0).text(): table.item(row, table.columnCount() - 1).text() for row in range(table.rowCount())}


@pytest.fixture
def other_program(window, tmp_path, nothing_due):
    """It is scanning "one" right now, e.g. the background job. The result is a function that ends this scan."""
    db = open_catalog(tmp_path / "catalog.db")
    lock = catalog_lock(db)
    lock.__enter__()
    scan_id = start_scan(db, require_root(db, "one").id, "", "scan", "one", utc_now())

    def ends(status: str) -> None:
        if status != "killed":
            finish_scan(db, scan_id, status, {})
        lock.__exit__(None, None, None)

    yield ends
    db.close()


@pytest.mark.parametrize(
    "status, state", [("complete", ""), ("aborted", "last scan not finished"), ("killed", "last scan not finished")]
)
def test_end_of_a_scan_in_another_program_is_noticed(window, no_dialogs, other_program, status, state):
    """Also if the pages were refreshed in the middle of it, because the user has tried something."""
    window.roots_page.table.select_key("one")
    window.roots_page.scan_button.click()
    wait_for_quiet(window)
    assert "Another scan or import is using this catalog" in card_text(window) + "".join(no_dialogs)
    no_dialogs.clear()
    assert states_shown(window)["one"] == "being scanned right now"
    other_program(status)
    look(window)
    assert states_shown(window)["one"] == state


def test_window_that_was_opened_during_a_scan_notices_its_end(window, tmp_path, other_program):
    second_window = MainWindow(tmp_path / "catalog.db")
    try:
        wait_for_quiet(second_window)
        assert states_shown(second_window)["one"] == "being scanned right now"
        other_program("complete")
        look(second_window)
        assert states_shown(second_window)["one"] == ""
    finally:
        second_window.session.stop_all_jobs()
        second_window.close()


def test_changes_of_a_root_by_another_program_are_noticed(window, tmp_path, nothing_due):
    db = open_catalog(tmp_path / "catalog.db")
    rename_root(db, require_root(db, "one"), "photos")
    db.close()
    look(window)
    assert states_shown(window) == {"photos": "", "two": ""}


def test_answers_do_not_disappear_without_a_reason(window, tmp_path, nothing_due):
    """Every refresh drops the answers on some pages. After a scan in this window, there is one, and no second one a minute later."""
    new_window, refreshed = MainWindow(tmp_path / "catalog.db"), []
    new_window.session.catalog_changed.connect(lambda: refreshed.append(1))
    try:
        look(new_window)
        assert refreshed == []
        new_window.roots_page.scans.run([ScanRequest(str(tmp_path / "one"))])
        wait_for_quiet(new_window)
        look(new_window)
        look(new_window)
        assert refreshed == [1]
        new_window.roots_page.table.select_key("one")
        new_window.roots_page.set_schedule("month")
        assert refreshed == [1, 1]  # right away, and not once more after a while
        look(new_window)
        assert refreshed == [1, 1] and "every month" in [new_window.roots_page.table.item(0, column).text() for column in range(8)]
    finally:
        new_window.session.stop_all_jobs()
        new_window.close()


def test_running_scan_or_import_is_not_disturbed(window):
    may_end = []
    window.session.run_in_background(
        lambda db, report_progress, should_stop: [time.sleep(0.01) for _ in range(1000) if not may_end and not should_stop()],
        on_success=lambda result: None, on_failure=lambda error: None, collects=True,
    )  # fmt: skip
    window.roots_page.automatic_scans.look()
    assert not window.roots_page.scans.is_running()
    may_end.append(True)
    wait_for_quiet(window)
    assert scans_of(window, "one") == ["complete"]


def test_other_catalogs_are_only_looked_at(window, tmp_path, monkeypatch):
    # E.g. a copy from before a root was removed: opening it must not add new scans to the old history.
    with window.session.catalog() as db:
        copy = save_copy(db, "before removing one")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *arguments, **options: (str(copy), ""))
    window.choose_catalog()
    wait_for_quiet(window)
    look(window)
    assert scans_of(window, "one") == ["complete"]


def test_scans_in_line_do_not_go_on_in_another_catalog(window, tmp_path, monkeypatch):
    other = tmp_path / "other.db"
    open_catalog(other).close()
    errors = []

    def choose_slowly(*arguments, **options):
        """While the user is choosing a file, a minute passes."""
        window.roots_page.automatic_scans.look()
        wait_until(lambda: window.roots_page.scans.is_running())
        return str(other), ""

    monkeypatch.setattr(QFileDialog, "getSaveFileName", choose_slowly)
    monkeypatch.setattr(main_window, "show_error", lambda parent, error: errors.append(error.message))
    window.choose_catalog()
    assert errors == ["Please wait until the running scan or import is done."]
    assert window.session.catalog_path == tmp_path / "catalog.db"
    wait_for_quiet(window)
    assert scans_of(window, "one") == scans_of(window, "two") == ["complete"] * 2
    db = open_catalog(other)
    assert list_scans(db) == []  # "two" was scanned into this one before
    db.close()


@pytest.fixture
def slow_look(monkeypatch):
    """Looking what is due takes as long as the test wants, e.g. because of a network share."""
    may_answer, looks = threading.Event(), []

    def slowly(db, only_due=False):
        roots = scanner.roots_to_scan_again(db, only_due)
        looks.append(1)
        may_answer.wait(10)
        return roots

    monkeypatch.setattr(automatic_scans, "roots_to_scan_again", slowly)
    yield may_answer, looks
    may_answer.set()


def test_late_answer_about_another_catalog_is_ignored(window, tmp_path, slow_look):
    may_answer, looks = slow_look
    with window.session.catalog() as db:
        copy = save_copy(db, "before removing one")
        forget_root(db, require_root(db, "one"))
    window.session.open_other_catalog(copy)
    window.roots_page.automatic_scans.look()  # there, "one" is due
    wait_until(lambda: looks)
    window.session.open_other_catalog(tmp_path / "catalog.db")
    may_answer.set()
    wait_for_quiet(window)
    with window.session.catalog() as db:
        assert [root.name for root in list_roots(db)] == ["two"]  # "one" was back before


def test_what_has_changed_since_the_look_is_not_scanned(window, tmp_path, slow_look):
    may_answer, looks = slow_look
    window.roots_page.automatic_scans.look()
    wait_until(lambda: looks)
    with window.session.catalog() as db:  # on the command line, somebody removes the one and switches off the other
        forget_root(db, require_root(db, "one"))
        set_root_schedule(db, require_root(db, "two"), None)
    may_answer.set()
    wait_for_quiet(window)
    with window.session.catalog() as db:
        assert [root.name for root in list_roots(db)] == ["two"]
    assert scans_of(window, "two") == ["complete"] and card_text(window) == ""  # and nothing to complain about


def test_disk_that_does_not_answer_is_only_asked_once_at_a_time(window, slow_look):
    # Before, every minute added a thread that hangs, and a few open files, until no more could be opened.
    may_answer, looks = slow_look
    for _ in range(5):
        window.roots_page.automatic_scans.look()
        wait_until(lambda: looks)
    assert len(looks) == 1
    may_answer.set()
    wait_for_quiet(window)
    look(window)
    assert len(looks) == 2


def test_scan_that_begins_during_the_question_about_removing_a_root(window, monkeypatch):
    may_go_on, messages = threading.Event(), []
    walk = scanner.walk_folders

    def walk_later(*arguments, **options):
        may_go_on.wait(10)
        yield from walk(*arguments, **options)

    def answer_slowly(*arguments):
        window.roots_page.automatic_scans.look()
        wait_until(lambda: window.roots_page.scans.is_running())
        return True

    monkeypatch.setattr(scanner, "walk_folders", walk_later)
    monkeypatch.setattr(roots_page, "confirm", answer_slowly)
    monkeypatch.setattr(roots_page, "show_busy", lambda parent: messages.append("busy"))
    window.roots_page.table.select_key("two")
    window.roots_page.remove_selected_root()
    assert messages == ["busy"] and card_text(window).startswith("Scanning one, as scheduled")  # it can be cancelled
    may_go_on.set()
    wait_for_quiet(window)
    assert scans_of(window, "two") == ["complete"] * 2


def test_nothing_begins_anymore_when_the_window_is_closed(window):
    window.roots_page.automatic_scans.look_soon()
    window.close()
    assert not window.roots_page.automatic_scans._timer.isActive() and not window.roots_page.automatic_scans._soon.isActive()


def test_deleted_folder_is_left_to_the_user(window, tmp_path):
    shutil.rmtree(tmp_path / "one")
    look(window)
    assert card_text(window) == "two is scanned, as scheduled\n10 unchanged files"
    assert scans_of(window, "one") == ["complete"]


# --- while the window is closed (what happens then is tested in test_background_scans.py) --------


def bar_of(window):
    bar = window.roots_page.automatic_scans_bar
    bar.refresh()
    wait_for_quiet(window)
    return bar


def test_line_below_the_roots_appears_with_the_first_schedule(window):
    bar = bar_of(window)
    assert not bar.isHidden() and bar.when_label.text() == "Automatic scans only run while hashtrail is open."
    with window.session.catalog() as db:
        for name in ("one", "two"):
            set_root_schedule(db, require_root(db, name), None)
    assert bar_of(window).isHidden()


def test_scans_with_a_closed_window_are_switched_on_and_off(window, launchctl, monkeypatch):
    answers, questions = [False, True], []
    monkeypatch.setattr(automatic_scans_bar, "confirm", lambda parent, title, text, button: questions.append(text) or answers.pop(0))
    bar = bar_of(window)
    launchctl.calls.clear()
    bar.switch.click()
    wait_for_quiet(window)
    assert launchctl.calls == [] and "please allow that" in questions[0]  # not confirmed
    bar.switch.click()
    assert not bar.switch.isEnabled()  # until macOS has answered
    wait_for_quiet(window)
    assert launchctl.is_loaded and bar.switch.isEnabled() and bar.switch.text() == "Only while it is open"
    assert "It hasn't looked yet." in bar.when_label.text()

    # A root gets a schedule: if macOS has to ask about its folder, it should do so now.
    launchctl.calls.clear()
    window.roots_page.table.select_key("one")
    window.roots_page.set_schedule("week")
    wait_for_quiet(window)
    assert launchctl.calls == ["kickstart"]
    bar.switch.click()
    wait_for_quiet(window)
    assert not launchctl.is_loaded and bar.switch.text() == "Also while it is closed…" and len(questions) == 2


def test_other_catalog_is_not_scanned_with_a_closed_window_either(window, launchctl):
    # There is one job, for one catalog. With one click on the switch, it had scanned an old copy from then on.
    with window.session.catalog() as db:
        copy = save_copy(db, "before removing one")
    launch_agent.switch_on(window.session.catalog_path)
    window.session.open_other_catalog(copy)
    bar = bar_of(window)
    assert bar.when_label.text().startswith("Nothing is scanned automatically in this catalog") and bar.switch.isHidden()
    window.session.open_other_catalog(window.session.catalog_path.with_name("catalog.db"))
    bar = bar_of(window)
    assert "macOS looks every hour" in bar.when_label.text() and not bar.switch.isHidden()


def test_switching_it_on_says_what_happens_to_the_catalog_that_had_it(window, launchctl, tmp_path, monkeypatch):
    questions = []
    monkeypatch.setattr(automatic_scans_bar, "confirm", lambda parent, title, text, button: questions.append(text))
    launch_agent.switch_on(tmp_path / "first.db")
    bar = bar_of(window)
    assert f"macOS looks after another catalog: {tmp_path / 'first.db'}" in bar.when_label.text()
    bar.switch.click()
    assert f"which won't be scanned anymore then: {tmp_path / 'first.db'}" in questions[0]


def test_refusal_of_macos_is_shown(window, launchctl, monkeypatch):
    errors = []
    monkeypatch.setattr(automatic_scans_bar, "confirm", lambda *arguments: True)
    monkeypatch.setattr(automatic_scans_bar, "show_error", lambda parent, error: errors.append(error.message))
    monkeypatch.setattr(launch_agent, "SECONDS_TO_WAIT_FOR_MACOS", 0)
    launchctl.refusals = 100
    bar = bar_of(window)
    bar.switch.click()
    wait_for_quiet(window)
    assert "macOS didn't accept the background job" in errors[0] and bar.switch.text() == "Also while it is closed…"


def test_problems_of_scans_with_a_closed_window_are_shown(window, tmp_path):
    for number in range(9):
        (tmp_path / f"one/{number}.txt").unlink()
    with window.session.catalog() as db:
        scan_what_is_due(db, should_stop=lambda: False)
    bar = bar_of(window)
    assert "The last automatic scan of one failed: 9 of 10 files are missing." in bar.problems_label.text()
    assert not bar.problems_label.isHidden() and bar.problems_label.property("tone") == "bad"


def test_scans_of_another_program_are_noticed(window, tmp_path):
    history, changes = window.history_page.table, []
    look(window)  # both are scanned
    window.session.catalog_changed.connect(lambda: changes.append(1))
    look(window)
    look(window)
    assert changes == []  # its own scans are no news
    with window.session.catalog() as db:
        scan_tree(db, tmp_path / "one", "one")  # e.g. the background job
    look(window)
    assert changes == [1] and history.rowCount() == 5
    look(window)
    assert changes == [1]
