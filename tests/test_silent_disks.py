"""Tests of disks that don't answer, as macOS lets a network disk do that is gone."""

import os
import threading
import time

import pytest

from hashtrail import silent_disks
from hashtrail.analysis.coverage import check_coverage
from hashtrail.backups import choose_folder, look_at_backups
from hashtrail.catalog import roots
from hashtrail.catalog.roots import describe_state, is_connected, is_gone, require_root, root_summaries, set_root_schedule
from hashtrail.scan.scanner import roots_to_scan_again
from hashtrail.silent_disks import ask_disk

from helpers import let_days_pass, scan_tree, write_files


@pytest.fixture
def share(monkeypatch):
    """A network share that is gone until the test sets it. Questions about folders called "nas" wait for it.

    Whoever looks at such a folder without `ask_disk` would wait forever. Here, that is an error.
    """
    is_back = threading.Event()
    isdir = roots.os.path.isdir

    def refuse_to_wait(look):
        def look_or_refuse(path=".", *arguments, **options):
            is_asked = threading.current_thread().name == "ask-disk"
            assert is_back.is_set() or is_asked or "/nas" not in str(path), f"this would wait forever for {path}"
            return look(path, *arguments, **options)

        return look_or_refuse

    for name in ("stat", "lstat", "listdir", "scandir"):
        monkeypatch.setattr(os, name, refuse_to_wait(getattr(os, name)))

    def isdir_with_a_share(folder):
        if "nas" in str(folder):
            is_back.wait(10)
        return isdir(folder)

    monkeypatch.setattr(roots.os.path, "isdir", isdir_with_a_share)
    monkeypatch.setattr(silent_disks, "SECONDS_TO_WAIT", 0.1)
    monkeypatch.setattr(silent_disks, "_hanging", {})
    yield is_back
    is_back.set()


def test_disk_that_answers(share):
    assert ask_disk(str.upper, "/data", if_silent=None) == "/DATA"
    share.set()
    assert ask_disk(roots.os.path.isdir, "/nas", if_silent=None) is False


def test_disk_that_does_not_answer_is_left_alone_until_it_does(share):
    ask = roots.os.path.isdir
    threads_before = threading.active_count()
    began = time.monotonic()
    assert [ask_disk(ask, f"/Volumes/nas/{folder}", if_silent="silent") for folder in range(20)] == ["silent"] * 20
    assert time.monotonic() - began < 1  # only the first one has waited
    assert threading.active_count() == threads_before + 1
    assert ask_disk(ask, "/Volumes/usb", if_silent="silent") is False  # another disk
    share.set()
    while threading.active_count() > threads_before:
        time.sleep(0.001)
    assert ask_disk(ask, "/Volumes/nas/1", if_silent="silent") is False


@pytest.mark.parametrize(
    "folder, disk",
    [
        ("/Volumes/nas/photos/2019", "/Volumes/nas"),
        ("/Volumes/nas", "/Volumes/nas"),
        ("/mnt/pool/x", "/mnt/pool"),
        ("/media/me/usb/x", "/media/me/usb"),  # not /media/me: other disks are there, too
        ("/run/media/me/usb/x", "/run/media/me/usb"),
        ("/home/me/x", "/home/me/x"),
    ],
)
def test_which_folders_are_on_one_disk(folder, disk):
    assert silent_disks._disk_in_name_of(folder) == disk


def test_root_on_a_silent_disk_does_not_hinder_the_others(db, tmp_path, share):
    share.set()
    for name in ("laptop", "nas"):
        write_files(tmp_path / name, {"a.txt": name})
        scan_tree(db, tmp_path / name, name)
        set_root_schedule(db, require_root(db, name), "day")
    let_days_pass(db, 1)
    share.clear()
    root = require_root(db, "nas")
    assert not is_connected(root) and not is_gone(root)  # nobody knows
    assert [describe_state(summary) for summary in root_summaries(db)] == ["", "disk doesn't answer"]
    due = roots_to_scan_again(db, only_due=True)
    assert ([root.name for root in due.connected], [root.name for root in due.not_connected]) == (["laptop"], ["nas"])


def test_check_of_a_folder_does_not_wait_for_its_silent_disk(db, tmp_path, share):
    share.set()
    for name in ("nas", "usb"):
        write_files(tmp_path / name, {"a.txt": "the same"})
        scan_tree(db, tmp_path / name, name)
    share.clear()
    for look_at_disks in (True, False):
        report = check_coverage(db, require_root(db, "nas"), "", look_at_disks=look_at_disks)
        assert report.verdict == "According to the last scans, everything in nas:/ (1 file, 8 B) also exists somewhere else."


def test_list_of_the_backups_does_not_wait_for_their_silent_disk(db, tmp_path, share):
    share.set()
    write_files(tmp_path / "laptop", {"a.txt": "1"})
    scan_tree(db, tmp_path / "laptop", "laptop")
    (tmp_path / "nas").mkdir()
    choose_folder(db, tmp_path / "nas")
    share.clear()
    overview = look_at_backups(db)
    assert overview.backups == () and "isn't there. Is its disk connected?" in overview.problem
    assert not overview.is_on_same_disk  # nobody knows
