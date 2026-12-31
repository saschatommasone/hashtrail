"""Tests of listing folders on network disks: several at a time, and all files of a folder at once. The result must be the usual one."""

import errno
import os
import random
import sys
import threading
import time
from pathlib import Path

import pytest

from hashtrail.remote import helper
from hashtrail.scan import walker
from hashtrail.scan.bulk_listing import Entry, NotPossible, list_at_once
from hashtrail.scan.excludes import ExcludeRules
from hashtrail.scan.walker import FOLDERS_AHEAD, walk_folders

from helpers import catalog_state, disk_state, scan_tree, write_files

only_on_a_mac = pytest.mark.skipif(sys.platform != "darwin", reason="only a Mac can do that")


@pytest.fixture
def network_disk(monkeypatch) -> list[str]:
    """All folders are said to be on a network disk. Returns the log: why files are listed one by one."""
    monkeypatch.setattr(walker, "is_on_network_disk", lambda folder: True)
    reasons: list[str] = []
    monkeypatch.setattr(walker.log, "info", lambda event, **fields: reasons.append(fields["reason"]), raising=False)
    return reasons


def make_tree(top: Path, rng: random.Random) -> None:
    for _ in range(60):
        folder = top / "/".join(rng.choices(["a", "b", "Übung", "x y", ".git", "@eaDir"], k=rng.randrange(4)))
        folder.mkdir(parents=True, exist_ok=True)
        file = folder / rng.choice(["1.jpg", "Ä.txt", "日本", "-rf", ".DS_Store", f"{rng.randrange(99)}"])
        file.write_bytes(b"x" * rng.randrange(2000))
        os.utime(file, ns=(0, rng.randrange(10**18)))
    (top / "link").symlink_to(top / "a")
    os.link(rng.choice([path for path in top.rglob("*") if path.is_file() and not path.is_symlink()]), top / "second name")
    (top / "empty").mkdir()


@pytest.mark.parametrize("seed", range(12))
def test_same_answer_in_the_same_order(tmp_path, monkeypatch, seed):
    make_tree(tmp_path / "data", random.Random(seed))
    options = {"skip_files": {str(tmp_path / "data/a/1.jpg")}}
    usual = list(walk_folders(tmp_path / "data", "", ExcludeRules(["b*"]), **options))
    monkeypatch.setattr(walker, "is_on_network_disk", lambda folder: True)
    assert list(walk_folders(tmp_path / "data", "", ExcludeRules(["b*"]), **options)) == usual and len(usual) > 3


@only_on_a_mac
def test_all_at_once_is_what_the_system_says(tmp_path, network_disk):
    make_tree(tmp_path / "data", random.Random(1))
    os.mkfifo(tmp_path / "data/pipe")
    for folder in [tmp_path / "data", *(path for path in (tmp_path / "data").rglob("*") if path.is_dir() and not path.is_symlink())]:
        assert walker._what_matters(list_at_once(str(folder))) == walker._what_matters(walker._ask_one_by_one(folder))
    write_files(tmp_path / "many", {f"{'long name ' * 20}{number}": "x" for number in range(3000)})  # more than one answer of the system
    assert len(list_at_once(str(tmp_path / "many"))) == 3000
    with pytest.raises(FileNotFoundError):
        list_at_once(str(tmp_path / "missing"))
    list(walk_folders(tmp_path / "data", "", ExcludeRules()))
    assert network_disk == []  # it was trusted


def test_answers_are_only_trusted_after_enough_comparisons(tmp_path, monkeypatch, network_disk):
    """Also not while the first comparisons are still going on in other threads."""
    write_files(tmp_path / "data", {f"{number}/a": "12345" for number in range(30)})
    ask, compared = walker._ask_one_by_one, []

    def compare_slowly(folder: Path) -> list[Entry]:
        time.sleep(0.01)
        compared.append(folder)
        return list(ask(folder))

    monkeypatch.setattr(walker, "_ask_one_by_one", compare_slowly)
    monkeypatch.setattr(walker, "list_at_once", lambda folder: [entry._replace(st_size=7) if entry.is_file else entry for entry in ask(Path(folder))])
    sizes = {file.size for listing in walk_folders(tmp_path / "data", "", ExcludeRules()) for file in listing.files}
    assert sizes == {5} and len(compared) >= 31  # nothing of the wrong answers was used
    compared.clear()
    monkeypatch.setattr(walker, "list_at_once", lambda folder: list(ask(Path(folder))))
    list(walk_folders(tmp_path / "data", "", ExcludeRules()))
    assert walker.FOLDERS_TO_COMPARE <= len(compared) <= walker.FOLDERS_TO_COMPARE + 2 * walker.FOLDERS_AHEAD


def test_wrong_answers_are_noticed(tmp_path, monkeypatch, network_disk):
    write_files(tmp_path / "data", {f"{number}/a": "12345" for number in range(20)})
    usual = [(listing.path, [(file.name, file.size) for file in listing.files]) for listing in walk_folders(tmp_path / "data", "", ExcludeRules())]
    network_disk.clear()
    asked = []

    def with_wrong_sizes(folder: str) -> list[Entry]:
        asked.append(folder)
        return [entry._replace(st_size=entry.st_size + 1) if entry.is_file else entry for entry in walker._ask_one_by_one(Path(folder))]

    monkeypatch.setattr(walker, "list_at_once", with_wrong_sizes)
    found = [(listing.path, [(file.name, file.size) for file in listing.files]) for listing in walk_folders(tmp_path / "data", "", ExcludeRules())]
    assert found == usual and network_disk == ["other answers than usual"] and len(asked) <= walker.FOLDERS_AHEAD + 1

    def not_possible(folder: str) -> list[Entry]:
        raise NotPossible("Operation not supported")

    monkeypatch.setattr(walker, "list_at_once", not_possible)
    assert list(walk_folders(tmp_path / "data", "", ExcludeRules())) and network_disk[-1] == "Operation not supported"


def test_name_that_the_system_cannot_find_is_no_socket(tmp_path, monkeypatch):
    """If a disk doesn't say of what kind something is, Python looks. If it can't be found then, it says that it isn't a file."""

    class Unknown:
        name, path = "Übung.jpg", str(tmp_path / "Übung.jpg")

        def is_symlink(self) -> bool:
            return False

        is_dir = is_file = lambda self, follow_symlinks: False

        def stat(self, follow_symlinks: bool):
            return os.lstat(self.path)

    assert walker._entry_from(Unknown()).error == errno.ENOENT and helper.cannot_be_found(Unknown())
    os.mkfifo(tmp_path / "Übung.jpg")
    assert walker._entry_from(Unknown()).error == 0 and not helper.cannot_be_found(Unknown())


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every folder")
def test_folder_that_cannot_be_read(tmp_path, network_disk):
    write_files(tmp_path / "data", {"a/1": "1", "locked/2": "2", "z/3": "3"})
    (tmp_path / "data/locked").chmod(0)
    listings = {listing.path: listing for listing in walk_folders(tmp_path / "data", "", ExcludeRules())}
    (tmp_path / "data/locked").chmod(0o755)
    assert listings["locked"].error == "Permission denied" and [file.name for file in listings["z"].files] == ["3"]


def test_scan_of_a_network_disk(db, tmp_path, network_disk):
    rng = random.Random(5)
    make_tree(tmp_path / "data", rng)
    scan_tree(db, tmp_path / "data", "data")
    write_files(tmp_path / "data", {"new/file": "new"})
    (tmp_path / "data/second name").unlink()
    result = scan_tree(db, tmp_path / "data", "data")
    assert (result.stats.added, result.stats.removed, result.stats.files_hashed) == (1, 1, 1)
    clutter = {path: content for path, content in disk_state(tmp_path / "data").items() if ExcludeRules().matches_any_part(path)}
    assert catalog_state(db, "data") == {path: content for path, content in disk_state(tmp_path / "data").items() if path not in clutter}


def test_several_folders_are_listed_at_the_same_time(tmp_path, monkeypatch, network_disk):
    """No answer comes before all others that can be on their way have been asked for, too. (How long that takes says nothing: some computers are slow.)"""
    write_files(tmp_path / "data", {f"{number}/a": "x" for number in range(4 * FOLDERS_AHEAD)})
    ask, all_asked = walker._ask_one_by_one, threading.Barrier(FOLDERS_AHEAD)

    def together(folder: Path) -> list[Entry]:
        if folder != tmp_path / "data":  # that one comes first, and alone
            all_asked.wait(30)  # an error if the others don't come
        return list(ask(folder))

    monkeypatch.setattr(walker, "_ask_one_by_one", lambda folder: list(ask(folder)))
    monkeypatch.setattr(walker, "list_at_once", lambda folder: together(Path(folder)))
    assert len(list(walk_folders(tmp_path / "data", "", ExcludeRules()))) == 4 * FOLDERS_AHEAD + 1


def test_walk_can_be_given_up(tmp_path, network_disk):
    write_files(tmp_path / "data", {f"{number}/{below}/a": "x" for number in range(9) for below in range(9)})
    walk = walk_folders(tmp_path / "data", "", ExcludeRules())
    next(walk)
    walk.close()
