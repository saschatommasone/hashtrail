"""Tests of retiring a disk: is everything on it also on others, and what has to be done before it can go?"""

import json
import random
import shutil
import subprocess
from contextlib import closing
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hashtrail import backups
from hashtrail.analysis import disk_risks, retiring
from hashtrail.analysis.copying import plan_copying
from hashtrail.analysis.coverage import check_coverage
from hashtrail.analysis.retiring import plan_retiring
from hashtrail.catalog.database import open_catalog
from hashtrail.catalog.roots import forget_root, require_root
from hashtrail.cli import app
from hashtrail.copy_script import save_script
from hashtrail.errors import HashtrailError
from hashtrail.mounted_disks import DiskBehind
from hashtrail.scan.results import ScanCancelled

from helpers import scan_tree, unplug, write_files


@pytest.fixture
def on_disk(monkeypatch) -> dict[str, str]:
    """root name -> name of the disk that it is said to be on. The others are on a disk of their own."""
    disks: dict[str, str] = {}
    monkeypatch.setattr(disk_risks, "_disk_behind_root", lambda root: DiskBehind(name := disks.get(root.name, f"disk of {root.name}"), name))
    return disks


def scan(db, tmp_path: Path, **roots: dict[str, str]) -> None:
    for name, files in roots.items():
        write_files(tmp_path / name, files)
        scan_tree(db, tmp_path / name, name)


def test_from_the_first_question_to_the_end(db, tmp_path, on_disk):
    on_disk.update(photos="old", music="old")
    scan(db, tmp_path, photos={"a": "a", "b": "bb", "c": "ccc"}, music={"a": "a", "b": "bb"}, nas={"a": "a"})
    assert check_coverage(db, require_root(db, "music"), "").is_covered  # but its copies in "photos" go with it
    plan = plan_retiring(db, "old")
    assert {root.name: (root.missing, root.missing_bytes) for root in plan.roots} == {"photos": (2, 5), "music": (1, 2)}
    assert plan.verdict == "old can't go yet: 3 files (7 B) can't be found on any other disk." and not plan.can_go
    names = [root.name for root in plan.roots]
    for name in names:
        copies = plan_copying(db, require_root(db, name), "", tmp_path / "nas", without_roots=names)
        if copies.files:
            save_script(copies, tmp_path / "copy.sh")
            subprocess.run(["sh", str(tmp_path / "copy.sh")], input="y\n", capture_output=True, text=True, timeout=60, check=True)
            scan_tree(db, tmp_path / "nas", "nas")
    plan = plan_retiring(db, "old")
    assert plan.verdict == "old can go: everything on it is also on other disks." and plan.tone == "good"
    assert {root.state for root in plan.roots} == {"all of it is on other disks"}
    for name in names:
        forget_root(db, require_root(db, name))
    with pytest.raises(HashtrailError, match="no disk named 'old'"):
        plan_retiring(db, "old")
    with pytest.raises(HashtrailError, match="copies there don't count now"):
        plan_copying(db, require_root(db, "nas"), "", _root_on_same_disk(db, tmp_path), without_roots=["same"])


def test_two_disks_that_only_have_each_other(db, tmp_path, on_disk):
    """Each of them can go, but not both. In the window, hashtrail remembers what it has said about the first one."""
    scan(db, tmp_path, usb={"a": "a", "b": "b"}, nas={"x/a": "a", "x/b": "b"}, third={"a": "a"})
    first, second = plan_retiring(db, "disk of usb"), plan_retiring(db, "disk of nas")
    assert first.tone == second.tone == "good" and "So retire only one disk, and check the next one after that." in first.remarks[0]
    could_go = [root.report.folder for root in first.roots]
    second = plan_retiring(db, "disk of nas", could_go=could_go)
    assert (second.tone, second.can_go, second.either_or) == ("neutral", True, ["usb:/"])
    assert second.verdict == "Either disk of nas can go or usb:/, but not both: 1 file would be gone!"
    assert plan_retiring(db, "disk of usb", could_go=could_go).tone == "good"
    assert check_coverage(db, require_root(db, "nas"), "x", could_go=could_go).verdict.startswith("Either nas:x can go or usb:/")


def _root_on_same_disk(db, tmp_path: Path) -> Path:
    scan(db, tmp_path, same={"x": "x"})
    return tmp_path / "same"


def test_disk_that_is_broken_already(db, tmp_path, on_disk):
    (tmp_path / "disks").mkdir()
    write_files(tmp_path / "disks/usb", {"a": "a", "b": "b"})
    scan_tree(db, tmp_path / "disks/usb", "usb")
    scan(db, tmp_path, nas={"a": "a"})
    unplug(tmp_path / "disks/usb")
    assert plan_retiring(db, "disk of usb").roots[0].state == "1 file (1 B) only here"
    scan(db, tmp_path, nas={"b": "b"})
    plan = plan_retiring(db, "disk of usb")
    assert plan.tone == "neutral" and plan.can_go and plan.verdict.startswith("According to the last scans, everything that was scanned on disk of usb")


def test_empty_root_and_files_that_are_not_in_the_catalog(db, tmp_path, on_disk):
    on_disk.update(empty="old", usb="old")
    (tmp_path / "empty").mkdir()
    scan_tree(db, tmp_path / "empty", "empty")
    scan(db, tmp_path, usb={"a": "a"}, nas={"a": "a"})
    assert plan_retiring(db, "old").can_go and {root.state for root in plan_retiring(db, "old").roots} == {"empty", "all of it is on other disks"}
    write_files(tmp_path / "usb", {"new": "new"})
    plan = plan_retiring(db, "old")
    assert not plan.can_go and "nothing can be said about some of its files" in plan.verdict


def test_folders_that_were_never_scanned(db, tmp_path, on_disk, monkeypatch):
    """The catalog only knows the scanned folders, but the whole disk goes. Before, the answer was "everything on it is also on other disks"."""
    files = {"photos/a": "a", "photos/2019/b": "b"}
    write_files(tmp_path / "disks/usb", files)
    write_files(tmp_path / "disks/usb too", {"x/c": "c"})
    write_files(tmp_path / "nas", {"a": "a", "b": "b", "c": "c"})
    on_disk.update({"photos": "old", "x": "old"})
    for folder in ("disks/usb/photos", "disks/usb too/x", "nas"):
        scan_tree(db, tmp_path / folder, Path(folder).name)
    volumes = [tmp_path / "disks/usb", tmp_path / "disks/usb too"]
    monkeypatch.setattr(retiring, "volumes_on", lambda disk: volumes)
    write_files(tmp_path / "disks/usb", {".DS_Store": "clutter", ".Trashes/x": "deleted", "only empty/file": "", "empty.txt": ""})
    (tmp_path / "disks/usb/empty folder").mkdir()
    plan = plan_retiring(db, "old")
    assert plan.never_scanned == () and plan.can_go and plan.verdict == "old can go: everything on it is also on other disks."
    write_files(tmp_path / "disks/usb", {".hashtrail/catalog.db": "of another computer", "empty folder/lost+found/x": "x"})
    assert [Path(place).name for place in plan_retiring(db, "old").never_scanned] == [".hashtrail", "empty folder"]
    shutil.rmtree(tmp_path / "disks/usb/.hashtrail")
    shutil.rmtree(tmp_path / "disks/usb/empty folder/lost+found")
    write_files(tmp_path / "disks/usb", {"my thesis/final.doc": "thesis", "loose.txt": "loose"})
    volumes.append(tmp_path / "disks/third")  # another volume on the same disk, without any root
    write_files(tmp_path / "disks/third", {"deep/er/file": "file"})
    plan = plan_retiring(db, "old")
    assert [Path(place).name for place in plan.never_scanned] == ["deep", "loose.txt", "my thesis"] and not plan.can_go
    assert plan.verdict == "old can't go yet: 3 files or folders on it were never scanned." and "my thesis" in plan.remarks[0]


def test_disks_that_nobody_can_look_through(db, tmp_path, on_disk, monkeypatch):
    scan(db, tmp_path, usb={"a": "a"}, nas={"a": "a"})
    monkeypatch.setattr(disk_risks, "_disk_behind_root", lambda root: DiskBehind(root.name, root.name, is_machine=True))
    plan = plan_retiring(db, "usb")
    assert plan.tone == "neutral" and plan.can_go and "Only the scanned folders on usb are known." in plan.remarks[0]
    monkeypatch.setattr(disk_risks, "_disk_behind_root", lambda root: DiskBehind(root.name, "this computer" if root.name == "usb" else root.name, is_this_computer=root.name == "usb"))
    plan = plan_retiring(db, "this computer")
    assert not plan.can_go and "it only knows the folders that were scanned" in plan.verdict


def test_root_that_was_never_read(db, tmp_path, on_disk):
    """Its first scan was stopped before it stored anything. Before, it counted as empty, and the disk could go."""
    scan(db, tmp_path, nas={"a": "a"})
    write_files(tmp_path / "usb", {"x": "only here"})
    with pytest.raises(ScanCancelled):
        scan_tree(db, tmp_path / "usb", "usb", should_stop=lambda: True)
    plan = plan_retiring(db, "disk of usb")
    assert not plan.can_go and plan.roots[0].state == "it was never scanned to the end"
    (tmp_path / "usb/x").unlink()
    scan_tree(db, tmp_path / "usb", "usb")
    assert plan_retiring(db, "disk of usb").can_go
    write_files(tmp_path / "usb", {"new": "new"})
    plan = plan_retiring(db, "disk of usb")
    assert not plan.can_go and plan.roots[0].state == "there are files in it that no scan has seen, or that scans skip"


def test_root_with_nothing_but_files_that_scans_skip(db, tmp_path, on_disk):
    """The catalog has no files in it, because the user has said that the raw versions don't matter for scans. So it counted as empty."""
    scan(db, tmp_path, nas={"a": "a"})
    write_files(tmp_path / "usb", {"1.raw": "only here"})
    scan_tree(db, tmp_path / "usb", "usb", also_exclude=["*.raw"])
    plan = plan_retiring(db, "disk of usb")
    assert not plan.can_go and plan.roots[0].state == "there are files in it that no scan has seen, or that scans skip"


def test_backups_of_the_catalog_on_the_disk(db, tmp_path, on_disk, monkeypatch):
    scan(db, tmp_path, usb={"a": "a"}, nas={"a": "a"})
    (tmp_path / "for backups").mkdir()
    backups.choose_folder(db, tmp_path / "for backups")
    assert plan_retiring(db, "disk of usb").can_go
    monkeypatch.setattr(retiring, "disk_behind", lambda folder, is_there: DiskBehind("disk of usb" if "for backups" in str(folder) else "x", "usb"))
    plan = plan_retiring(db, "disk of usb")
    assert not plan.can_go and "the backups of hashtrail's catalog are on it" in plan.verdict


@pytest.mark.parametrize("place", [".hashtrail/catalog.db", "catalog.db", "photos/catalog.db"])
def test_catalog_itself_on_the_disk(tmp_path, on_disk, monkeypatch, place):
    """Scans skip the files of hashtrail. So nothing noticed them, and the answer was "everything on it is also on other disks"."""
    on_disk["photos"] = "usb"
    disk = tmp_path / "disks/usb"
    with closing(open_catalog(disk / place)) as db:
        write_files(tmp_path, {"disks/usb/photos/a": "a", "nas/a": "a"})
        scan_tree(db, disk / "photos", "photos")
        scan_tree(db, tmp_path / "nas", "nas")
        monkeypatch.setattr(retiring, "volumes_on", lambda which: [disk])
        assert plan_retiring(db, "usb").can_go == (place != "photos/catalog.db")  # as long as nobody looks where the catalog is
        monkeypatch.setattr(retiring, "disk_behind", lambda folder, is_there: DiskBehind("usb" if folder.is_relative_to(disk.resolve()) else "x", "usb"))
        plan = plan_retiring(db, "usb")
        assert (plan.tone, plan.can_go) == ("bad", False) and str((disk / place).resolve()) in plan.remarks[0]


def test_volumes_that_are_not_mounted(db, tmp_path, on_disk, monkeypatch):
    """E.g. an encrypted one, or a partition of Linux. "Everything on it is also on other disks" isn't true then."""
    scan(db, tmp_path, usb={"a": "a"}, nas={"a": "a"})
    assert plan_retiring(db, "disk of usb").tone == "good"
    monkeypatch.setattr(retiring, "volumes_not_mounted_on", lambda disk: ["locked (300 MB)", "Linux Filesystem (500 GB)"])
    plan = plan_retiring(db, "disk of usb")
    assert (plan.tone, plan.can_go) == ("neutral", True) and plan.verdict.startswith("According to the last scans")
    assert plan.remarks[0].startswith("There are other volumes on this disk that aren't mounted") and "locked (300 MB), Linux" in plan.remarks[0]


def test_what_matters_most_is_said_first(db, tmp_path, on_disk):
    """With many roots on a disk, there are many remarks. Most of them only say where the copies are."""
    names = [f"root {number}" for number in range(9)]
    on_disk.update(dict.fromkeys(names, "old"))
    scan(db, tmp_path, nas={"a": "a"}, **{name: {"a": "a"} for name in names})
    write_files(tmp_path / "root 8", {"new": "new"})
    plan = plan_retiring(db, "old")
    assert plan.remarks[0].startswith("root 8: 1 file new or changed since the last scan") and len(plan.remarks) == 10


@pytest.mark.parametrize("seed", range(20))
def test_nothing_is_lost_if_a_disk_goes_after_a_good_answer(db, tmp_path, on_disk, seed):
    rng = random.Random(seed)
    names = "abcd"
    on_disk.update({name: rng.choice(["x", "y"]) for name in names})
    for name in names:
        scan(db, tmp_path, **{name: {str(number): f"content {rng.randrange(rng.choice([3, 8]))}" for number in range(6)}})
    for _ in range(rng.randrange(3)):  # after the last scan
        rng.choice([path for name in names for path in (tmp_path / name).iterdir()]).write_text(f"new {rng.random()}")
    for disk in sorted(set(on_disk.values())):
        contents = {name: {path.read_text() for path in (tmp_path / name).iterdir()} for name in names}
        here = set().union(*(contents[name] for name in names if on_disk[name] == disk))
        elsewhere = set().union(*(contents[name] for name in names if on_disk[name] != disk), set())
        assert not (plan_retiring(db, disk).can_go and here - elsewhere)


def test_command(tmp_path, on_disk):
    def run(*arguments, exit_code=0):
        result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), *arguments], env={"COLUMNS": "250"})
        assert result.exit_code == exit_code, result.output
        return result.stdout

    on_disk.update(a="old", b="old")
    for name, files in {"a": {"1": "1"}, "b": {"1": "1"}, "nas": {"x": "x"}}.items():
        write_files(tmp_path / name, files)
        run("scan", str(tmp_path / name))
    answer = run("retire", "old", exit_code=1)
    assert "old can't go yet: 2 files" in answer and "hashtrail rescue a: OTHER_FOLDER --without a --without b -o copy.sh" in answer
    assert "1 file (1 B)" in run("rescue", "a:", str(tmp_path / "nas"), "--without", "a", "--without", "b")
    write_files(tmp_path / "nas", {"1": "1"})
    run("scan", "nas")
    assert "hashtrail forget a && hashtrail forget b" in run("retire", "old")
    assert [row["state"] for row in json.loads(run("retire", "old", "-f", "json"))] == ["all of it is on other disks"] * 2
