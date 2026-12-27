"""Tests of the notifications about problems. (`notified` in conftest.py stands in for macOS.)"""

import json
import os
import subprocess
from datetime import datetime, timedelta

import pytest
from typer.testing import CliRunner

from hashtrail import notifications
from hashtrail.background_scans import scan_what_is_due
from hashtrail.backups import _change_status, back_up_if_due, choose_folder
from hashtrail.catalog.roots import require_root, set_root_schedule
from hashtrail.cli import app
from hashtrail.errors import HashtrailError
from hashtrail.notifications import are_on, switch, tell_about_backup, tell_about_result, tell_scan_failed
from hashtrail.settings import notification_file_for

from helpers import FIXED_MTIME, let_days_pass, move_to_cloud, scan_tree, set_mtime, simulate_cloud, unplug, write_files

needs_locked_files = pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")


@pytest.fixture
def catalog(db, tmp_path):
    return tmp_path / "catalog.db"


def let_time_pass(catalog, days: int) -> None:
    file = notification_file_for(catalog)
    memory = json.loads(file.read_text())
    memory["told"] = {name: (datetime.fromisoformat(moment) - timedelta(days=days)).isoformat() for name, moment in memory["told"].items()}
    file.write_text(json.dumps(memory))


def run_job(db) -> None:
    scan_what_is_due(db, should_stop=lambda: False)


def test_same_problem_is_told_once_a_week_until_it_is_solved(db, tmp_path, catalog, notified):
    write_files(tmp_path / "data", {"a": "a"})
    result = scan_tree(db, tmp_path / "data", "data")
    tell_scan_failed(catalog, "data", "The NAS is off.")
    tell_scan_failed(catalog, "data", "The NAS is still off.")
    tell_scan_failed(catalog, "other", "It is full.")
    assert notified == [("The scan of data failed", "The NAS is off."), ("The scan of other failed", "It is full.")]
    let_time_pass(catalog, 8)
    tell_scan_failed(catalog, "data", "The NAS is still off.")
    assert len(notified) == 3
    tell_about_result(catalog, result)  # it went well now
    tell_scan_failed(catalog, "data", "Another problem.")
    assert notified[3:] == [("The scan of data failed", "Another problem.")]


def test_nobody_is_disturbed_who_sees_it_anyway(db, tmp_path, catalog, notified):
    tell_scan_failed(catalog, "data", "The NAS is off.", is_watched=True)
    tell_about_backup(catalog, "The disk isn't there.", is_watched=True)
    assert notified == []
    tell_scan_failed(catalog, "data", "The NAS is off.")
    assert len(notified) == 1


def test_switching_them_off_and_on(db, tmp_path, catalog, notified, monkeypatch):
    assert are_on(catalog)
    tell_scan_failed(catalog, "data", "x")
    switch(catalog, is_on=False)
    tell_scan_failed(catalog, "other", "x")
    assert len(notified) == 1 and not are_on(catalog)
    switch(catalog, is_on=True)
    tell_scan_failed(catalog, "data", "x")
    assert len(notified) == 2
    monkeypatch.setattr(notifications, "is_possible", lambda: False)  # not on a Mac
    tell_scan_failed(catalog, "third", "x")
    assert len(notified) == 2 and not are_on(catalog)


@pytest.mark.parametrize("text", ["", "[]", "{", '{"told": {"x": "yesterday"}}', '{"told": 5}', '{"another": "version"}'])
def test_memory_that_nobody_understands_is_no_problem(catalog, notified, text):
    notification_file_for(catalog).write_text(text)
    tell_scan_failed(catalog, "data", "x")
    tell_scan_failed(catalog, "data", "x")
    assert len(notified) == 1


def test_notification_that_cannot_be_shown_is_tried_again(catalog, notified, monkeypatch):
    monkeypatch.setattr(notifications, "_show", lambda title, text: False)
    tell_scan_failed(catalog, "data", "x")
    assert not notification_file_for(catalog).exists()


@needs_locked_files
def test_scan_with_a_closed_window(db, tmp_path, catalog, notified):
    for name in ("one", "two"):
        write_files(tmp_path / name, {f"{number}.txt": f"{name} {number}" for number in range(6)} | {"sub/a": name, "sub/b": name})
        scan_tree(db, tmp_path / name, name)
        set_root_schedule(db, require_root(db, name), "day")
    let_days_pass(db, 1)
    for number in range(5):
        (tmp_path / f"one/{number}.txt").unlink()  # too many to be believed
    (tmp_path / "two/sub").chmod(0)  # an unchanged file isn't read again, but every folder is
    run_job(db)
    titles = [title for title, _ in notified]
    assert titles == ["The scan of one failed", "Files in two can't be read anymore"]
    assert "5 of 8 files are missing" in notified[0][1]
    assert "could read 2 files that this one could not, e.g. sub (Permission denied)" in notified[1][1]
    let_days_pass(db, 1)
    run_job(db)
    assert len(notified) == 2  # no news
    (tmp_path / "two/sub").chmod(0o700)
    let_days_pass(db, 1)
    run_job(db)
    assert "unreadable files in two" not in notification_file_for(catalog).read_text()  # solved


def test_verify_tells_about_damage(db, tmp_path, catalog, notified):
    write_files(tmp_path / "data", {"a": "alpha", "b": "b"})
    scan_tree(db, tmp_path / "data", "data")
    for content in ("ALPHA", "Alpha"):  # the second time is news again
        (tmp_path / "data/a").write_text(content)
        set_mtime(tmp_path / "data/a", FIXED_MTIME)
        tell_about_result(catalog, scan_tree(db, tmp_path / "data", "data", verify=True))
    assert notified == [("Damaged files in data?", "1 file has changed without being saved, e.g. a")] * 2


@pytest.mark.skipif(not hasattr(os, "chflags"), reason="only on a Mac")
def test_files_that_go_to_the_cloud_are_no_problem(db, tmp_path, catalog, notified, monkeypatch):
    simulate_cloud(monkeypatch)
    write_files(tmp_path / "data", {"a": "a"})
    scan_tree(db, tmp_path / "data", "data")
    move_to_cloud(tmp_path / "data/a")
    result = scan_tree(db, tmp_path / "data", "data")
    tell_about_result(catalog, result)
    assert result.unreadable and not result.no_longer_readable and notified == []


def test_missing_disk_for_backups_is_a_problem_after_a_week(db, tmp_path, catalog, notified):
    write_files(tmp_path / "data", {"a": "a"})
    scan_tree(db, tmp_path / "data", "data")
    (tmp_path / "disks/usb").mkdir(parents=True)
    choose_folder(db, tmp_path / "disks/usb")
    unplug(tmp_path / "disks/usb")
    for days, expected in ((2, 0), (6, 1), (1, 1)):  # 2, 8 and 9 days without it
        write_files(tmp_path / "data", {f"after {days}": f"{days} {expected}"})
        scan_tree(db, tmp_path / "data", "data")
        made_at = json.loads((tmp_path / "catalog.db.backups.json").read_text())["made_at"]
        _change_status(catalog, made_at=(datetime.fromisoformat(made_at) - timedelta(days=days)).isoformat())
        tell_about_backup(catalog, back_up_if_due(db))
        assert len(notified) == expected
    assert notified[0][0].startswith("No backup of the catalog since 20") and "Is its disk connected?" in notified[0][1]
    tell_about_backup(catalog, "")
    _change_status(catalog, made_at="")
    tell_about_backup(catalog, "There isn't enough space.")
    assert notified[1] == ("No backup of the catalog yet", "There isn't enough space.")


def test_texts_are_no_commands(monkeypatch):
    monkeypatch.undo()  # the stand-in of conftest.py
    commands = []

    def run(command, **options):
        commands.append(command)
        return subprocess.CompletedProcess(command, 1 if len(commands) > 1 else 0, "", "not allowed\n")

    monkeypatch.setattr(subprocess, "run", run)
    text = 'a" with title "b" & (do shell script "touch pwned")'
    assert notifications._show("title", text) and not notifications._show("title", text)
    assert commands[0][-2:] == ["title", text] and not any("pwned" in part for part in commands[0][:-1])


def test_command(tmp_path, notified, monkeypatch):
    def run(*arguments):
        result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), *arguments])
        assert result.exit_code == 0, result.output
        return result.stdout

    write_files(tmp_path / "data", {"a": "a"})
    run("scan", str(tmp_path / "data"))
    assert "are on" in run("notifications") and notified == []
    assert "are off" in run("notifications", "off") and "are off" in run("notifications")
    assert "Script Editor" in run("notifications", "test") and len(notified) == 1
    assert "are on" in run("notifications", "on") and len(notified) == 2
    monkeypatch.setattr(notifications, "is_possible", lambda: False)
    with pytest.raises(HashtrailError, match="Only a Mac"):
        CliRunner().invoke(app, ["notifications"], catch_exceptions=False, env={"HASHTRAIL_CATALOG": str(tmp_path / "catalog.db")})
