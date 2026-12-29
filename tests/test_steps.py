"""Whoever waits for a long check can see what it is doing."""

import threading

import pytest

from hashtrail import silent_disks, steps
from hashtrail.analysis.coverage import check_coverage
from hashtrail.catalog.roots import require_root
from hashtrail.silent_disks import ask_disk
from hashtrail.steps import Step, listening, tell

from helpers import scan_tree, write_files


@pytest.fixture
def every_step(monkeypatch):
    monkeypatch.setattr(steps, "SECONDS_BETWEEN", 0)


def test_step_in_words():
    assert Step("Looking for copies", 1200, 5000).describe() == "Looking for copies: 1,200 of 5,000 files"
    assert Step("Looking", 7, 5).describe() == "Looking: 5 of 5 files"  # there are more by now than the catalog knows
    assert (Step("Waiting for nas").describe(), Step("").describe()) == ("Waiting for nas", "")


def test_not_every_file_is_told(monkeypatch):
    heard: list[Step] = []
    tell("nobody listens")
    with listening(heard.append):
        for number in range(1000):
            tell("one", number, 1000)
        tell("two")
        with listening(lambda step: None):
            tell("three")
        tell("four")
        other = threading.Thread(target=lambda: tell("in another thread"))
        other.start()
        other.join()
    tell("nobody listens anymore")
    assert [step.what for step in heard if step.done == 0] == ["one", "two", "four"] and len(heard) < 100


def test_disk_that_does_not_answer_is_named(monkeypatch):
    monkeypatch.setattr(silent_disks, "SECONDS_UNTIL_TOLD", 0.01)
    monkeypatch.setattr(silent_disks, "_hanging", {})
    has_told, heard = threading.Event(), []

    def listen(step: Step) -> None:
        heard.append(step.what)
        has_told.set()

    with listening(listen):
        assert ask_disk(lambda folder: "there", "/Volumes/usb/photos", "silent") == "there" and heard == []
        assert ask_disk(lambda folder: has_told.wait(10) and "there", "/Volumes/nas/photos", "silent") == "there"
    assert heard == ["Waiting for /Volumes/nas, which doesn't answer yet", ""]


def test_check_of_a_folder_says_what_it_does(db, tmp_path, every_step):
    for root in ("usb", "nas"):
        write_files(tmp_path / root, {f"{number}/{name}": f"{number}{name}" for number in range(3) for name in "ab"})
        scan_tree(db, tmp_path / root, root)
    heard: list[Step] = []
    with listening(heard.append):
        assert check_coverage(db, require_root(db, "usb"), "").is_covered
    looked = [(step.done, step.total) for step in heard if step.what == "Looking what is in usb:/ right now"]
    assert looked[-1] == (6, 6) and looked == sorted(looked)
    assert [(step.done, step.total) for step in heard if step.what == "Looking for copies"] == [(number, 6) for number in range(6)]
