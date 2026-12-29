"""Tests of scans while the window is closed: the job itself, and telling macOS about it.

macOS is replaced by the fixture `launchctl` (see conftest.py). The window's part is in test_automatic_scans.py.
"""

import json
import os
import plistlib
import sys
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from hashtrail import background_scans, launch_agent
from hashtrail.background_scans import describe_automatic_scans, read_status, scan_what_is_due
from hashtrail.catalog.database import open_catalog
from hashtrail.catalog.lock import catalog_lock, is_locked
from hashtrail.catalog.roots import (
    describe_state,
    relocate_root,
    rename_root,
    require_root,
    root_summaries,
    set_root_schedule,
)
from hashtrail.catalog.scans import list_scans, start_scan
from hashtrail.cli import app
from hashtrail.errors import HashtrailError
from hashtrail.logging_setup import configure_logging
from hashtrail.remote import connection
from hashtrail.scan import scanner
from hashtrail.scan.progress import ScanProgress
from hashtrail.scan.results import MassRemovalRefused
from hashtrail.timestamps import format_day, utc_now
from hashtrail.watchdog import Watchdog

from helpers import let_days_pass, scan_tree, write_files

needs_locked_files = pytest.mark.skipif(os.geteuid() == 0, reason="root can read every folder")


@pytest.fixture
def roots(db, tmp_path):
    """Two roots that were scanned yesterday, and have to be scanned every day."""
    for name in ("one", "two"):
        write_files(tmp_path / name, {f"{number}.txt": f"{name} {number}" for number in range(6)})
        scan_tree(db, tmp_path / name, name)
        set_root_schedule(db, require_root(db, name), "day")
    let_days_pass(db, 1)
    return tmp_path


def run_job(db) -> None:
    scan_what_is_due(db, should_stop=lambda: False)


def scans_of(db, name: str) -> list[str]:
    return [scan["status"] for scan in list_scans(db, require_root(db, name).id)]


def logged(folder: Path) -> list[tuple[str, str]]:
    lines = (folder / "hashtrail.log.jsonl").read_text().splitlines()
    return [(entry["event"], entry.get("root")) for entry in map(json.loads, lines)]


# --- the job -------------------------------------------------------------------------------


def test_job_scans_what_is_due_and_tells_when_it_looked(db, roots):
    set_root_schedule(db, require_root(db, "two"), "week")
    assert read_status(roots / "catalog.db") is None
    run_job(db)
    run_job(db)  # an hour later
    assert scans_of(db, "one") == ["complete"] * 2 and scans_of(db, "two") == ["complete"]
    assert list_scans(db)[-1]["is_automatic"] and not list_scans(db)[0].get("is_automatic")
    assert read_status(roots / "catalog.db").not_readable == {}


@needs_locked_files
def test_folder_that_cannot_be_read_is_a_problem_before_its_scan_is_due(db, roots, monkeypatch):
    # macOS asks the user about a folder when it is read for the first time: best right after switching this on.
    configure_logging(roots / "hashtrail.log.jsonl")
    monkeypatch.setattr(launch_agent, "is_switched_on", lambda catalog: True)
    set_root_schedule(db, require_root(db, "one"), "month")
    (roots / "one").chmod(0)
    try:
        run_job(db)
        run_job(db)
    finally:
        (roots / "one").chmod(0o700)
    assert logged(roots).count(("background.folder_not_readable", "one")) == 1  # not again every hour
    when, problems = describe_automatic_scans(db, roots / "catalog.db")
    assert "macOS looks every hour" in when and "Last look: " in when
    assert problems[0] == "one can't be read in the background: Permission denied." and "Full Disk Access" in problems[1]
    assert scans_of(db, "one") == ["complete"] and scans_of(db, "two") == ["complete"] * 2
    run_job(db)
    assert describe_automatic_scans(db, roots / "catalog.db")[1] == []


def test_disks_may_sleep_until_a_scan_is_due(db, roots, monkeypatch):
    looked_into = []
    monkeypatch.setattr(background_scans, "os", SimpleNamespace(listdir=lambda folder: looked_into.append(folder.name)))
    for name in ("one", "two"):
        set_root_schedule(db, require_root(db, name), "week")
    run_job(db)
    assert looked_into == ["one", "two"]  # once, because macOS may have to ask the user
    run_job(db)
    assert looked_into == ["one", "two"]  # before, this went on every hour
    set_root_schedule(db, require_root(db, "two"), "day")
    run_job(db)
    assert looked_into == ["one", "two", "two"]
    rename_root(db, require_root(db, "one"), "renamed")
    run_job(db)
    assert looked_into == ["one", "two", "two", "one"]


def test_missing_files_are_a_problem_until_somebody_scans(db, roots):
    for number in range(5):
        (roots / f"one/{number}.txt").unlink()
    run_job(db)
    assert scans_of(db, "one") == ["complete", "aborted"]
    assert scans_of(db, "two") == ["complete"] * 2  # the other one is scanned nevertheless
    _, [failed, advice] = describe_automatic_scans(db, roots / "catalog.db")
    assert failed.startswith("The last automatic scan of one failed: 5 of 6 files are missing.")
    assert "--allow" not in failed and advice == "To decide what to do, scan it yourself."
    scan_tree(db, roots / "one", "one")
    assert describe_automatic_scans(db, roots / "catalog.db")[1] == []


def test_scan_that_somebody_has_stopped_or_started_is_no_problem(db, roots):
    answers = iter([False])
    scan_what_is_due(db, should_stop=lambda: next(answers, True))  # e.g. the Mac is shut down during the scan
    assert scans_of(db, "one") == ["complete", "aborted"] and scans_of(db, "two") == ["complete"]
    assert describe_automatic_scans(db, roots / "catalog.db")[1] == []
    for number in range(6):
        (roots / f"two/{number}.txt").unlink()
    with pytest.raises(MassRemovalRefused):
        scan_tree(db, roots / "two", "two")
    assert describe_automatic_scans(db, roots / "catalog.db")[1] == []  # who has started it knows it already


def test_no_scan_begins_when_the_mac_is_being_shut_down(db, roots):
    scan_what_is_due(db, should_stop=lambda: True)
    assert scans_of(db, "one") == scans_of(db, "two") == ["complete"]  # else, today's only try would be used up


def test_job_leaves_the_catalog_to_a_scan_that_is_running(db, roots):
    window = open_catalog(roots / "catalog.db")
    with catalog_lock(window):
        run_job(db)
    assert scans_of(db, "one") == ["complete"]
    run_job(db)
    assert scans_of(db, "one") == ["complete"] * 2
    window.close()


def test_machine_that_cannot_be_reached_is_a_problem_until_it_can_be(db, roots, monkeypatch):
    # That scan can't even begin, so the catalog knows nothing about it. Before, the window said that all is well.
    configure_logging(roots / "hashtrail.log.jsonl")
    monkeypatch.setattr(launch_agent, "is_switched_on", lambda catalog: True)
    monkeypatch.setattr(connection, "ssh_command", lambda address, command, options: ["sh", "-c", "echo No key >&2; exit 255"])
    folder = require_root(db, "one").path
    relocate_root(db, require_root(db, "one"), folder, "ssh://nas")
    run_job(db)
    assert ("scan.failed", "one") in logged(roots) and ("scan.finished", "two") in logged(roots)
    [failed, advice] = describe_automatic_scans(db, roots / "catalog.db")[1]
    assert "The last automatic scan of one failed: Can't connect to nas over SSH. It says: No key" in failed
    run_job(db)  # an hour later, it is still like that
    assert describe_automatic_scans(db, roots / "catalog.db")[1] == [failed, advice]
    relocate_root(db, require_root(db, "one"), folder, require_root(db, "two").host)
    scan_tree(db, folder, "one")  # by hand: the job doesn't know that yet
    assert describe_automatic_scans(db, roots / "catalog.db")[1] == []
    run_job(db)
    assert read_status(roots / "catalog.db").failed == {}


def test_unexpected_error_does_not_keep_the_others_from_being_scanned(db, roots, monkeypatch):
    configure_logging(roots / "hashtrail.log.jsonl")
    monkeypatch.setattr(launch_agent, "is_switched_on", lambda catalog: True)
    scan = background_scans.scan_address

    def fail_for_one(db, address, **options):
        if options["root_name"] == "one":
            raise RuntimeError("something odd")
        return scan(db, address, **options)

    monkeypatch.setattr(background_scans, "scan_address", fail_for_one)
    run_job(db)
    assert scans_of(db, "two") == ["complete"] * 2
    assert "one failed: something odd" in describe_automatic_scans(db, roots / "catalog.db")[1][0]
    [entry] = [json.loads(line) for line in (roots / "hashtrail.log.jsonl").read_text().splitlines() if "exception" in line]
    assert (entry["event"], entry["root"]) == ("scan.failed", "one") and "RuntimeError: something odd" in entry["exception"]


def test_scan_that_hangs_is_given_up(db, roots, monkeypatch):
    # E.g. because a network disk is gone. Else, the catalog stays locked for days, and nobody knows why.
    disk_answers, found = threading.Event(), []
    walk = scanner.walk_folders

    def walk_a_disk_that_is_gone(folder, *arguments, **options):
        if folder.name == "one":
            disk_answers.wait(10)
        yield from walk(folder, *arguments, **options)

    def end_program(code):
        connection = open_catalog(roots / "catalog.db")
        found.extend([code, *describe_automatic_scans(connection, roots / "catalog.db")[1]])
        connection.close()
        disk_answers.set()

    monkeypatch.setattr(scanner, "walk_folders", walk_a_disk_that_is_gone)
    monkeypatch.setattr(background_scans, "os", SimpleNamespace(listdir=os.listdir, _exit=end_program))
    monkeypatch.setattr(background_scans, "HANGS_AFTER_SECONDS", 0.1)
    run_job(db)
    assert found[0] == 1 and found[1].startswith("The last automatic scan of one failed: it didn't get on for an hour")


def test_root_that_has_failed_is_tried_after_the_others(db, roots, monkeypatch):
    # If its disk hangs before its scan can begin, this is all that is known. It must not hinder the others every hour.
    order = []
    monkeypatch.setattr(background_scans, "scan_address", lambda db, address, root_name, **options: order.append(root_name))
    status = {"looked_at": "2026-12-26T10:00:00+00:00", "failed": {"one": "hangs"}}
    (roots / "hashtrail.background.json").write_text(json.dumps(status))
    run_job(db)
    assert order == ["two", "one"]


def test_watchdog_only_barks_without_progress():
    barks = []
    progress = ScanProgress(files_seen=0, files_expected=0)
    with Watchdog(0.2, lambda: barks.append(1)) as watchdog:
        for number in range(40):
            watchdog.note(replace(progress, files_seen=number))
            time.sleep(0.01)
        assert barks == []
        for _ in range(60):
            watchdog.note(progress)  # the scan still reports, but there is nothing new
            time.sleep(0.01)
    assert barks == [1]


def test_only_roots_that_are_still_scanned_automatically_are_mentioned(db, roots, monkeypatch):
    monkeypatch.setattr(launch_agent, "is_switched_on", lambda catalog: True)
    status = {"looked_at": utc_now(), "not_readable": {"one": "x", "two": "y"}, "failed": {"gone": "z"}}
    (roots / "hashtrail.background.json").write_text(json.dumps(status))
    rename_root(db, require_root(db, "one"), "renamed")
    assert describe_automatic_scans(db, roots / "catalog.db")[1] == ["two can't be read in the background: y."]
    set_root_schedule(db, require_root(db, "two"), None)
    assert describe_automatic_scans(db, roots / "catalog.db")[1] == []


@pytest.mark.parametrize(
    "text",
    [
        '{"looked_at": "2026-12-26T10:00:00+00:00", "something": "else"}',  # of another version
        '{"looked_at": 5}',
        '{"looked_at": "yesterday"}',
        '{"looked_at": "2026-12-26T10:00:00+00:00", "failed": ["one"]}',
        "[]",
        '{"looked',
        "",
    ],
)
def test_status_that_nobody_understands_is_no_problem(db, roots, monkeypatch, text):
    monkeypatch.setattr(launch_agent, "is_switched_on", lambda catalog: True)
    (roots / "hashtrail.background.json").write_text(text)
    assert read_status(roots / "catalog.db") is None
    assert "It hasn't looked yet." in describe_automatic_scans(db, roots / "catalog.db")[0]


def test_status_that_cannot_be_written_is_no_problem(db, roots, monkeypatch):
    monkeypatch.setattr(background_scans, "background_status_file_for", lambda catalog: roots / "missing/status.json")
    run_job(db)
    assert scans_of(db, "one") == ["complete"] * 2


# --- is somebody scanning? -----------------------------------------------------------------


def test_root_that_is_being_scanned_is_shown_as_such(db, roots):
    start_scan(db, require_root(db, "one").id, "", "scan", "x", "2026-12-26T10:00:00+00:00")
    other_program = open_catalog(roots / "catalog.db")
    with catalog_lock(other_program):
        assert is_locked(db)
        assert [describe_state(summary) for summary in root_summaries(db)] == ["being scanned right now", ""]
    assert not is_locked(db)
    assert describe_state(root_summaries(db)[0]) == "last scan not finished"  # the program has crashed
    other_program.close()


def test_short_look_at_the_lock_does_not_make_a_scan_fail(db, roots):
    other_program = open_catalog(roots / "catalog.db")
    looking, may_go_on = threading.Event(), threading.Event()

    def look():
        connection = open_catalog(roots / "catalog.db")
        with catalog_lock(connection):
            looking.set()
            may_go_on.wait(0.1)
        connection.close()

    thread = threading.Thread(target=look)
    thread.start()
    looking.wait()
    scan_tree(db, roots / "one", "one")  # failed before: "Another scan or import is using this catalog"
    thread.join()
    other_program.close()


# --- telling macOS -------------------------------------------------------------------------


def test_switching_it_on_and_off(launchctl, tmp_path):
    catalog = tmp_path / "Mein Katalog" / "catalog.db"
    file = launch_agent.AGENTS_FOLDER / "hashtrail.automatic-scans.plist"
    assert not launch_agent.is_switched_on(catalog)
    launch_agent.switch_on(catalog)
    assert launchctl.is_loaded and launchctl.calls[-1] == "kickstart"  # it looks right away
    assert launch_agent.is_switched_on(catalog) and not launch_agent.is_switched_on(tmp_path / "other.db")
    job = plistlib.loads(file.read_bytes())
    assert job["ProgramArguments"][1:] == ["-m", "hashtrail", "--catalog", str(catalog), "background", "run"]
    assert Path(job["ProgramArguments"][0]).samefile(sys.executable) and job["StartCalendarInterval"] == {"Minute": 7}

    launch_agent.switch_on(tmp_path / "other.db")  # there is only one job
    assert launch_agent.is_switched_on(tmp_path / "other.db") and not launch_agent.is_switched_on(catalog)
    launch_agent.switch_off()
    assert not launchctl.is_loaded and not file.exists() and not launch_agent.is_switched_on(tmp_path / "other.db")
    launch_agent.switch_off()  # nothing to do


def test_macos_can_need_a_moment_to_end_the_former_job(launchctl, tmp_path):
    launchctl.refusals = 1
    launch_agent.switch_on(tmp_path / "catalog.db")
    assert launchctl.is_loaded


def test_refused_job_leaves_nothing_behind(launchctl, tmp_path, monkeypatch):
    monkeypatch.setattr(launch_agent, "SECONDS_TO_WAIT_FOR_MACOS", 0)
    launchctl.refusals = 100
    with pytest.raises(HashtrailError, match="macOS didn't accept the background job: Bootstrap failed: 5"):
        launch_agent.switch_on(tmp_path / "catalog.db")
    assert not launch_agent.is_switched_on(tmp_path / "catalog.db") and not list(launch_agent.AGENTS_FOLDER.iterdir())


@pytest.mark.parametrize("damage", [lambda text: text[:300], lambda text: b"", lambda text: b'<plist version="1.0"><array/></plist>'])
def test_damaged_description_counts_as_switched_off(launchctl, tmp_path, damage):
    catalog = tmp_path / "catalog.db"
    launch_agent.switch_on(catalog)
    file = launch_agent.AGENTS_FOLDER / "hashtrail.automatic-scans.plist"
    file.write_bytes(damage(file.read_bytes()))
    assert not launch_agent.is_switched_on(catalog)
    launch_agent.update_if_needed(catalog)
    launch_agent.switch_on(catalog)
    assert launch_agent.is_switched_on(catalog)


def test_full_disk_does_not_damage_the_description(launchctl, tmp_path, monkeypatch):
    launch_agent.switch_on(tmp_path / "catalog.db")

    def write_a_part(file, content):
        with open(file, "wb") as stream:
            stream.write(content[:100])
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Path, "write_bytes", write_a_part)
    with pytest.raises(HashtrailError, match="can't be written to .*: No space left on device"):
        launch_agent.switch_on(tmp_path / "other.db")
    assert launch_agent.is_switched_on(tmp_path / "catalog.db")
    assert [file.name for file in launch_agent.AGENTS_FOLDER.iterdir()] == ["hashtrail.automatic-scans.plist"]


def test_catalog_can_be_reached_in_two_ways(launchctl, tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    launch_agent.switch_on(tmp_path / "real/catalog.db")
    launchctl.calls.clear()
    assert launch_agent.is_switched_on(tmp_path / "link/catalog.db")
    launch_agent.update_if_needed(tmp_path / "link/catalog.db")
    assert launchctl.calls == []  # that would stop a scan that is running


def test_job_is_described_anew_if_hashtrail_has_moved(launchctl, tmp_path, monkeypatch):
    catalog = tmp_path / "catalog.db"
    launch_agent.update_if_needed(catalog)
    assert launchctl.calls == []  # it isn't switched on, and stays like that
    launch_agent.switch_on(catalog)
    launchctl.calls.clear()
    launch_agent.update_if_needed(catalog)
    assert launchctl.calls == []
    monkeypatch.setattr(sys, "executable", "/somewhere/else/bin/python")
    launch_agent.update_if_needed(catalog)
    file = launch_agent.AGENTS_FOLDER / "hashtrail.automatic-scans.plist"
    assert plistlib.loads(file.read_bytes())["ProgramArguments"][0] == "/somewhere/else/bin/python"
    assert "bootstrap" in launchctl.calls


# --- the command ---------------------------------------------------------------------------


def test_background_command(db, roots, launchctl, monkeypatch):
    def run(*arguments):
        return CliRunner().invoke(app, ["--catalog", str(roots / "catalog.db"), "background", *arguments])

    assert run().stdout == "Automatic scans only run while hashtrail is open.\n"
    printed = run("on").stdout
    assert "macOS can ask now whether Python may read your folders." in printed and "It hasn't looked yet." in printed
    result = run("run")  # what macOS starts
    assert (result.exit_code, result.output) == (0, "")
    assert scans_of(db, "one") == scans_of(db, "two") == ["complete"] * 2
    assert "Last look: " in run().stdout
    assert run("off").stdout == "Automatic scans only run while hashtrail is open.\n" and not launchctl.is_loaded

    monkeypatch.setattr(launch_agent, "is_possible", lambda: False)
    refused = run("on")
    assert refused.exit_code != 0 and "Only a Mac can do that" in str(refused.exception)


def test_job_that_macos_does_not_start_anymore(db, roots, launchctl):
    """E.g. because hashtrail was moved. Nobody was told, and the scans that everybody relied on were never made."""
    catalog = roots / "catalog.db"

    def problems() -> list[str]:
        return describe_automatic_scans(db, catalog)[1]

    def days_ago(days: int) -> datetime:
        return datetime.now(timezone.utc) - timedelta(days=days)

    def set_dates(described: int, looked: int | None) -> None:
        moment = days_ago(described).timestamp()
        os.utime(launch_agent.AGENTS_FOLDER / "hashtrail.automatic-scans.plist", (moment, moment))
        if looked is not None:
            background_scans._write_status(catalog, replace(read_status(catalog), looked_at=days_ago(looked).isoformat()))

    launch_agent.switch_on(catalog)
    assert problems() == []
    set_dates(described=4, looked=None)  # it has never looked
    [problem] = problems()
    assert problem.startswith(f"macOS hasn't looked since {format_day(days_ago(4).isoformat())}.") and "Switch it off here and on again" in problem
    run_job(db)
    assert problems() == []
    set_dates(described=100, looked=2)
    assert problems() == []  # the Mac can have been off
    set_dates(described=100, looked=21)
    assert format_day(days_ago(21).isoformat()) in problems()[0]
    set_dates(described=0, looked=21)  # somebody has just switched it off and on again
    assert problems() == []
    launch_agent.switch_off()
    assert problems() == []


def test_command_does_not_take_the_job_from_another_catalog_unnoticed(db, roots, launchctl):
    def run(*arguments, catalog="catalog.db"):
        return CliRunner().invoke(app, ["--catalog", str(roots / catalog), "background", *arguments])

    launch_agent.switch_on(roots / "first.db")
    assert f"macOS looks after another catalog: {roots / 'first.db'}" in run().stdout.replace("\n", "")
    refused = run("off")
    assert "macOS doesn't scan this catalog, but another one" in str(refused.exception) and launchctl.is_loaded
    assert f"Before, macOS did that for another catalog: {roots / 'first.db'}" in run("on").stdout.replace("\n", "")
    assert launch_agent.is_switched_on(roots / "catalog.db")


def test_it_can_be_switched_off_after_the_catalog_was_deleted(launchctl, tmp_path):
    launch_agent.switch_on(tmp_path / "deleted.db")
    result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "deleted.db"), "background", "off"])
    assert result.exit_code == 0 and not launchctl.is_loaded and launch_agent.catalog_of_job() is None


def test_job_without_its_catalog_does_nothing(tmp_path):
    # Its disk isn't connected: no reason to create a new, empty catalog.
    result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "disk/catalog.db"), "background", "run"])
    assert (result.exit_code, result.output) == (0, "") and not (tmp_path / "disk").exists()


def test_job_that_fails_unexpectedly_leaves_the_details_in_the_log(db, roots, monkeypatch):
    from hashtrail.cli import background_commands

    def fail(db, should_stop):
        raise RuntimeError("something odd")

    monkeypatch.setattr(background_commands, "scan_what_is_due", fail)
    result = CliRunner().invoke(app, ["--catalog", str(roots / "catalog.db"), "background", "run"])
    assert result.exit_code == 1
    [entry] = [json.loads(line) for line in (roots / "hashtrail.log.jsonl").read_text().splitlines() if "failed" in line]
    assert entry["event"] == "background.failed" and "something odd" in entry["exception"]


def test_keeping_awake_only_while_plugged_in(monkeypatch):
    from hashtrail import keep_awake

    started = []

    class Process:
        def __init__(self, command, **options):
            started.append(command[1])

        def terminate(self): ...
        def wait(self): ...

    monkeypatch.setattr(keep_awake.subprocess, "Popen", Process)
    monkeypatch.setattr(keep_awake.shutil, "which", lambda name: "/usr/bin/caffeinate")
    monkeypatch.setattr(keep_awake.sys, "platform", "darwin")
    for only_if_plugged_in in (False, True):
        with keep_awake.keep_awake(only_if_plugged_in):
            time.sleep(0)
    assert started == ["-i", "-s"]
