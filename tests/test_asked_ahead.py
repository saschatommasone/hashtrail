"""On a network disk, the folder check asks several questions at the same time. That must not change any answer, because people delete folders after it."""

import dataclasses
import os
import random
import threading
import time
from pathlib import Path

import pytest

from hashtrail import steps
from hashtrail.analysis import asked_ahead, coverage, disk_check
from hashtrail.analysis.asked_ahead import FILES_AHEAD, AskedAhead
from hashtrail.analysis.coverage import check_coverage, check_outside_folder
from hashtrail.analysis.locations import Location
from hashtrail.analysis.outside import read_outside_folder
from hashtrail.catalog.database import open_catalog
from hashtrail.catalog.roots import list_roots, require_root
from hashtrail.scan.results import ScanCancelled
from hashtrail.steps import Step, listening

from helpers import FIXED_MTIME, scan_tree, set_mtime, two_ways_to_write, write_files


@pytest.fixture
def on_network(monkeypatch):
    monkeypatch.setattr(coverage, "is_on_network_disk", lambda folder: True)


@pytest.fixture
def questions(monkeypatch) -> list[Path]:
    """About which files the disk was asked, in this order. Each answer takes a moment, and not always the same."""
    asked, original, rng = [], disk_check.details_of, random.Random(1)

    def slowly(place: Path):
        asked.append(place)
        time.sleep(rng.random() / 2000)
        return original(place)

    monkeypatch.setattr(disk_check, "details_of", slowly)
    return asked


NAMES = [f"{folder}{name}" for folder in ("", "x/", "x/y/", two_ways_to_write("ü")[0] + "/") for name in ("1", "2", two_ways_to_write("ö")[0], "a\\b")]
TEXTS = ["", *(f"text {number}" for number in range(9))]


def make_world(db, top: Path, rng: random.Random) -> None:
    """Three roots with many copies. After the last scan, some files are changed, moved, deleted, linked or replaced."""
    date = FIXED_MTIME
    for root in ("usb", "nas", "mac"):
        for name in rng.sample(NAMES, rng.randint(6, len(NAMES))):
            write_files(top / root, {name: rng.choice(TEXTS)})
            set_mtime(top / root / name, date := date + 1)
    for name in rng.sample(NAMES, 3):  # another name for the same file
        file, link = top / "usb" / name, top / rng.choice(["usb", "nas"]) / f"link to {name.replace('/', ' ')}"
        if file.exists() and not link.exists():
            os.link(file, link)
    for root in ("usb", "nas", "mac"):
        scan_tree(db, top / root, root)
    for _ in range(rng.randint(0, 5)):
        file = top / rng.choice(["usb", "nas", "mac"]) / rng.choice(NAMES)
        if not file.is_file():
            continue
        action = rng.choice(["delete", "change", "move", "replace by a link", "folder becomes a link"])
        if action == "delete":
            file.unlink()
        elif action == "change":
            file.write_text("something else")
        elif action == "move":
            file.rename(file.with_name("moved"))
        elif action == "replace by a link":
            file.unlink()
            file.symlink_to(top / "usb/1")
        elif file.parent.parent == top / "nas":
            file.parent.rename(top / f"{file.parent.name} elsewhere")
            file.parent.symlink_to(top / f"{file.parent.name} elsewhere")


@pytest.mark.parametrize("seed", range(60))
def test_answers_are_the_same_as_one_by_one(db, tmp_path, monkeypatch, questions, seed):
    rng = random.Random(seed)
    make_world(db, tmp_path, rng)
    roots = {root.name: root for root in list_roots(db)}
    options = {
        "copy_roots": rng.choice([[], [], ["nas"], ["nas", "mac"]]),
        "could_go": rng.choice([(), (Location("nas", roots["nas"].path, "x"),)]),
    }
    folder = rng.choice(["", "x"])
    write_files(tmp_path / "card", {str(number): text for number, text in enumerate(rng.sample(TEXTS, 6))})

    def ask() -> tuple[dict, dict, set[Path]]:
        questions.clear()
        report = check_coverage(db, roots["usb"], folder, **options)
        outside = check_outside_folder(db, read_outside_folder(db, (tmp_path / "card").resolve()), **options)
        return dataclasses.asdict(report) | {"says": (report.verdict, report.tone, report.remarks)}, dataclasses.asdict(outside), set(questions)

    one_by_one = ask()
    monkeypatch.setattr(coverage, "is_on_network_disk", lambda folder: rng.random() < 0.8)
    monkeypatch.setattr(asked_ahead, "FILES_AHEAD", rng.choice([1, 3, FILES_AHEAD]))
    ahead = ask()
    assert ahead[:2] == one_by_one[:2]
    assert ahead[2] >= one_by_one[2]  # nothing that was looked at before is only taken for granted now


def test_worlds_have_good_and_bad_answers(tmp_path):
    """Else, the test above would say nothing."""
    verdicts = set()
    for seed in range(12):
        (tmp_path / str(seed)).mkdir()
        with_db = open_catalog(tmp_path / str(seed) / "catalog.db")
        make_world(with_db, tmp_path / str(seed), random.Random(seed))
        verdicts |= {check_coverage(with_db, root, "x").is_covered for root in list_roots(with_db)}
        with_db.close()
    assert verdicts == {True, False}


def make_copies(db, top: Path, count: int) -> None:
    for root in ("usb", "nas"):
        write_files(top / root, {f"{number:03}": f"text {number}" for number in range(count)})
        scan_tree(db, top / root, root)


def test_several_questions_at_the_same_time(db, tmp_path, monkeypatch, on_network):
    make_copies(db, tmp_path, 100)
    at_once, most, lock, asked, enough = 0, 0, threading.Lock(), [], threading.Event()

    def details_of(place: Path):
        nonlocal at_once, most
        with lock:
            at_once += 1
            most = max(most, at_once)
            asked.append(place)
            are_enough = at_once == 8
        if are_enough:
            time.sleep(0.1)  # if there were more threads, they would ask now
            enough.set()
        enough.wait(20)  # the first answers only come when 8 were asked for
        enough.set()  # if there are never so many, `most` tells, and nobody has to wait again
        with lock:
            at_once -= 1
        return os.lstat(place)

    monkeypatch.setattr(disk_check, "details_of", details_of)
    assert check_coverage(db, require_root(db, "usb"), "").tone == "good"
    assert most == 8  # and not more: a NAS has other things to do, too
    # Each file and each copy once. (Before, each copy twice.)
    assert sorted(asked) == sorted(require_root(db, root).path / f"{number:03}" for root in ("usb", "nas") for number in range(100))
    assert all(wait_for_end(thread) for thread in threading.enumerate() if thread.name.startswith("ask-"))


def wait_for_end(thread: threading.Thread) -> bool:
    thread.join(5)
    return not thread.is_alive()


def test_nothing_is_asked_too_early(db, tmp_path, on_network):
    """A copy that is deleted while the check is running is noticed, if its file wasn't one of the next ones."""
    make_copies(db, tmp_path, 200)
    calls = 0

    def should_stop() -> bool:
        nonlocal calls
        if threading.current_thread() is threading.main_thread():
            calls += 1
            if calls == 5:  # the first files are being checked
                time.sleep(0.5)  # by now, everything has an answer that was asked for
                (tmp_path / f"nas/{FILES_AHEAD + 50:03}").unlink()
        return False

    report = check_coverage(db, require_root(db, "usb"), "", should_stop=should_stop)
    assert [file.location.path for file in report.uncovered] == [f"{FILES_AHEAD + 50:03}"]


def test_disk_that_stops_answering_does_not_hinder_stopping(db, tmp_path, monkeypatch, on_network):
    make_copies(db, tmp_path, 30)
    is_back, is_silent, has_answered = threading.Event(), threading.Event(), []

    def details_of(place: Path):
        if place.name == "010" and threading.current_thread() is not threading.main_thread():
            is_silent.set()
            is_back.wait(20)
            has_answered.append(place)
        return os.lstat(place)

    monkeypatch.setattr(disk_check, "details_of", details_of)
    monkeypatch.setattr(steps, "SECONDS_BETWEEN", 0)
    heard: list[Step] = []
    try:
        with pytest.raises(ScanCancelled), listening(heard.append):
            # It has checked the files before that one, and now it waits for the disk.
            check_coverage(db, require_root(db, "usb"), "", should_stop=lambda: is_silent.is_set() and bool(heard) and heard[-1].done == 10)
        assert heard[-1].done == 10 and not has_answered  # the disk is still silent
    finally:
        is_back.set()


def test_disk_in_the_computer_is_asked_directly(db, tmp_path, monkeypatch):
    make_copies(db, tmp_path, 5)
    monkeypatch.setattr(asked_ahead, "Workers", None)  # nobody needs them
    assert check_coverage(db, require_root(db, "usb"), "").tone == "good"


def test_answers_that_were_asked_ahead():
    ahead, asked = AskedAhead(), []

    def double(number: int) -> int:
        asked.append(number)
        if number == 13:
            raise TimeoutError("no answer")
        return number * 2

    seen = list(ahead.one_by_one(range(10), lambda number: [ahead.ask(double, number)] if number % 2 else []))
    assert seen == list(range(10)) and not ahead._answers  # nobody wanted the answers, and they aren't kept
    ahead.ask(double, 50), ahead.ask(double, 50), ahead.ask(double, 13)
    assert (ahead.answer(double, 50), ahead.answer(double, 60)) == (100, 120) and (asked.count(50), asked.count(60)) == (1, 1)
    assert ahead.answer(double, 50) == 100 and asked.count(50) == 2  # an answer is only used once: who asks again wants a new one
    with pytest.raises(TimeoutError, match="no answer"):
        ahead.answer(double, 13)
    ahead.close()
    assert ahead.answer(double, 7) == 14
