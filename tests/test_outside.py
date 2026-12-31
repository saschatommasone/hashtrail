"""Tests of checking a folder that isn't in the catalog, e.g. a memory card: can it be emptied?"""

import os
import random
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hashtrail.analysis.copying import plan_copying
from hashtrail.analysis.coverage import CoverageReport, check_outside_folder
from hashtrail.analysis.outside import read_outside_folder
from hashtrail.catalog.roots import forget_root, require_root
from hashtrail.cli import app
from hashtrail.copy_script import save_script
from hashtrail.errors import HashtrailError
from hashtrail.importing.manifest import import_manifests
from hashtrail.scan.hashing import read_and_hash
from hashtrail.scan.results import ScanCancelled
from hashtrail.scan.targets import folder_outside

from helpers import FIXED_MTIME, cannot_open, scan_tree, set_mtime, sha256, unplug, write_files


def scan(db, tmp_path: Path, **roots: dict[str, str]) -> None:
    for name, files in roots.items():
        write_files(tmp_path / name, files)
        scan_tree(db, tmp_path / name, name)


def check(db, folder: Path, **options) -> CoverageReport:
    return check_outside_folder(db, read_outside_folder(db, folder.resolve()), **options)


def without_copy(report: CoverageReport) -> list[str]:
    return sorted(file.location.path for file in report.uncovered)


@pytest.fixture
def files_read(monkeypatch) -> list[str]:
    """The names of the files that are read."""
    names: list[str] = []
    monkeypatch.setattr("hashtrail.scan.hashing.read_and_hash", lambda path, count: names.append(path.name) or read_and_hash(path, count))
    return names


def test_file_that_is_listed_but_cannot_be_opened(db, tmp_path, monkeypatch):
    """It was left out without a word, and the answer about the rest was green."""
    scan(db, tmp_path, nas={"1.jpg": "photo 1", "2.jpg": "photo 2"})
    write_files(tmp_path / "share", {"1.jpg": "photo 1", "Übung.jpg": "photo 3"})
    cannot_open(monkeypatch, "Übung.jpg")
    report = check(db, tmp_path / "share")
    assert report.tone == "bad" and [(problem.path, problem.reason) for problem in report.unreadable] == [("Übung.jpg", "No such file or directory")]
    cannot_open(monkeypatch)
    assert without_copy(check(db, tmp_path / "share")) == ["Übung.jpg"]


def test_file_that_is_deleted_while_the_folder_is_read(db, tmp_path, monkeypatch):
    scan(db, tmp_path, nas={"1.jpg": "photo 1", "2.jpg": "photo 2"})
    write_files(tmp_path / "CARD", {"1.jpg": "photo 1", "2.jpg": "photo 2"})
    monkeypatch.setattr(
        "hashtrail.scan.hashing.read_and_hash", lambda path, count: (tmp_path / "CARD/2.jpg").unlink(missing_ok=True) or read_and_hash(path, count)
    )
    report = check(db, tmp_path / "CARD")
    assert (report.tone, report.file_count, report.unreadable) == ("good", 1, [])


def test_card_that_was_copied(db, tmp_path):
    photos = {f"DCIM/100/IMG_{number}.JPG": f"photo {number}" for number in range(9)}
    scan(db, tmp_path, nas={f"2026 Trip/{number}.jpg": text for number, text in enumerate(photos.values())})
    write_files(tmp_path / "CARD", photos | {"empty": "", ".DS_Store": "clutter"})
    before = list(db.iterdump())
    report = check(db, tmp_path / "CARD")
    card = (tmp_path / "CARD").resolve()
    assert report.is_covered and report.was_checked_completely and report.tone == "good"
    assert report.verdict == f"Everything in {card} (10 files, 63 B) also exists somewhere else."
    assert report.facts == ["9 files with a copy in nas:2026 Trip (seen on the disk just now)."]
    assert list(db.iterdump()) == before  # nothing is stored

    write_files(tmp_path / "CARD", {"DCIM/100/IMG_9.JPG": "photo 9", "DCIM/a longer one": "a content of another size"})
    report = check(db, tmp_path / "CARD")
    assert without_copy(report) == ["DCIM/100/IMG_9.JPG", "DCIM/a longer one"] and report.tone == "bad"
    assert report.verdict == f"Don't delete {card}: 2 of its 12 files can't be found anywhere else."
    assert f"{card}/DCIM/100/IMG_9.JPG" in {file.location.label for file in report.uncovered}


def test_catalog_changes_after_the_card_was_read(db, tmp_path):
    scan(db, tmp_path, nas={"a": "aaa"}, usb={"b": "bbb"})
    write_files(tmp_path / "card", {"a": "aaa"})
    card = read_outside_folder(db, tmp_path / "card")
    assert check_outside_folder(db, card).is_covered
    forget_root(db, require_root(db, "nas"))
    db.commit()
    db.execute("PRAGMA foreign_keys = OFF")
    db.execute("UPDATE content SET id = 1")  # an id can be given to another content after that
    db.execute("UPDATE file_version SET content_id = 1")
    assert without_copy(check_outside_folder(db, card)) == ["a"]


def test_only_files_that_can_have_a_copy_are_read(db, tmp_path, files_read):
    scan(db, tmp_path, nas={"a": "12345"})
    files_read.clear()
    write_files(tmp_path / "card", {"same": "12345", "same size": "abcde", "other": "123"})
    first = read_outside_folder(db, tmp_path / "card")
    assert sorted(files_read) == ["same", "same size"] and without_copy(check_outside_folder(db, first)) == ["other", "same size"]
    files_read.clear()
    write_files(tmp_path / "card", {"same size": "ABCDE", "new": "54321"})
    set_mtime(tmp_path / "card/same size", FIXED_MTIME + 5)
    scan(db, tmp_path, nas={"b": "123"})  # now, "other" can have a copy, too
    files_read.clear()
    again = read_outside_folder(db, tmp_path / "card", known=first)
    assert sorted(files_read) == ["new", "other", "same size"] and without_copy(check_outside_folder(db, again)) == ["new", "same size"]


def test_copies_that_do_not_count(db, tmp_path):
    (tmp_path / "disks").mkdir()
    write_files(tmp_path / "card", {name: f"text {name}" for name in "abcdef"})
    write_files(tmp_path / "disks/usb", {"a": "text a"})
    scan_tree(db, tmp_path / "disks/usb", "usb")
    scan(db, tmp_path, nas={"b": "text b", "c": "text c", "f": "text f"})
    (tmp_path / "list").write_text(f"{sha256('text d').hex()}  /old/d\n")
    import_manifests(db, "old", [tmp_path / "list"], "/old")
    report = check(db, tmp_path / "card")
    assert without_copy(report) == ["d", "e"]
    (tmp_path / "nas/b").unlink()
    (tmp_path / "nas/c").write_text("something else")
    unplug(tmp_path / "disks/usb")
    report = check(db, tmp_path / "card")
    assert without_copy(report) == ["b", "c", "d", "e"] and [(place.root_name, place.checked_now) for place in report.copy_places] == [("usb", False), ("nas", True)]
    for name in "bcde":
        (tmp_path / "card" / name).unlink()
    report = check(db, tmp_path / "card")
    assert report.tone == "neutral" and report.verdict.startswith("According to the last scans, everything in")
    assert without_copy(check(db, tmp_path / "card", copy_roots=["nas"])) == ["a"]


def test_list_that_does_not_say_how_big_its_files_are(db, tmp_path, files_read):
    """With copies in an imported list: its files were never found on the card, because only files of a known size were read."""
    write_files(tmp_path / "card", {"a": "text a", "b": "another text"})
    scan(db, tmp_path, nas={"c": "text c"})
    (tmp_path / "list").write_text(f"{sha256('another text').hex()}  /old/b\n")
    import_manifests(db, "old", [tmp_path / "list"], "/old")
    card = (tmp_path / "card").resolve()
    files_read.clear()
    first = read_outside_folder(db, card)
    assert files_read == ["a"] and without_copy(check_outside_folder(db, first)) == ["a", "b"]  # nobody has named the list, so it doesn't count
    again = read_outside_folder(db, card, known=first, copy_roots=["old"])
    report = check_outside_folder(db, again, ["old"])
    assert files_read == ["a", "b"] and without_copy(report) == ["a"] and "only known from an imported list" in report.only_because_named[0]
    result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), "covered", str(card), "--in", "old"])
    assert result.exit_code == 1 and "1 of its 2 files can't be found anywhere else" in " ".join(result.output.split())


def test_files_on_the_card_itself_are_no_copies(db, tmp_path):
    """A card can have been a root once, or a part of it is one. Then its own files are in the catalog."""
    write_files(tmp_path / "card", {"DCIM/a": "a", "b": "b"})
    scan_tree(db, tmp_path / "card/DCIM", "dcim")
    assert without_copy(check(db, tmp_path / "card")) == ["DCIM/a", "b"]
    (tmp_path / "link").symlink_to(tmp_path / "card")
    assert without_copy(check_outside_folder(db, read_outside_folder(db, tmp_path / "link"))) == ["DCIM/a", "b"]
    assert folder_outside(db, str(tmp_path / "card/DCIM")) is None and folder_outside(db, "dcim:x") is None
    assert folder_outside(db, str(tmp_path / "card")) == (tmp_path / "card").resolve() and folder_outside(db, str(tmp_path / "card/b")) is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_what_cannot_be_read_is_not_safe(db, tmp_path, monkeypatch):
    scan(db, tmp_path, nas={"a": "a", "b": "b", "x": "x"})
    write_files(tmp_path / "card", {"a": "a", "b": "b", "folder/x": "x"})
    (tmp_path / "card/b").chmod(0)
    (tmp_path / "card/folder").chmod(0)
    report = check(db, tmp_path / "card")
    (tmp_path / "card/folder").chmod(0o755)
    assert not report.uncovered and not report.is_covered and {problem.path for problem in report.unreadable} == {"b", "folder"}
    with pytest.raises(HashtrailError, match="is not a folder"):
        read_outside_folder(db, tmp_path / "nothing")
    (tmp_path / "empty").mkdir()
    with pytest.raises(HashtrailError, match="There are no files"):
        read_outside_folder(db, tmp_path / "empty")
    with pytest.raises(ScanCancelled):
        read_outside_folder(db, tmp_path / "card", should_stop=lambda: True)
    # It was changed while it was read.
    (tmp_path / "card/b").chmod(0o644)

    def change_it(path, count):
        outcome = read_and_hash(path, count)
        set_mtime(path, FIXED_MTIME + 77)
        return read_and_hash(path, count) if path.name == "a" else outcome

    monkeypatch.setattr("hashtrail.scan.hashing.read_and_hash", change_it)
    assert "a" in {problem.path for problem in read_outside_folder(db, tmp_path / "card").unreadable}


def test_script_copies_the_rest(db, tmp_path):
    scan(db, tmp_path, nas={"old/1.jpg": "one"})
    write_files(tmp_path / "CARD", {"DCIM/1.JPG": "one", "DCIM/2.JPG": "two", "DCIM/3.JPG": "two", "DCIM/4.JPG": "a long one", "DCIM/5.JPG": "a long one"})
    outside = read_outside_folder(db, (tmp_path / "CARD").resolve())
    plan = plan_copying(db, outside.root, "", tmp_path / "nas", outside=outside)
    # 2 and 3 were read, so they are known to be the same. 4 and 5 weren't.
    assert [file.file.path for file in plan.files] == ["DCIM/2.JPG", "DCIM/4.JPG", "DCIM/5.JPG"] and plan.target_root == "nas"
    save_script(plan, tmp_path / "copy.sh")
    result = subprocess.run(["sh", str(tmp_path / "copy.sh")], input="y\n", capture_output=True, text=True, timeout=60)
    assert "3 copied" in result.stdout and f"hashtrail scan nas && hashtrail covered {(tmp_path / 'CARD').resolve()}" in result.stdout
    scan_tree(db, tmp_path / "nas", "nas")
    assert check(db, tmp_path / "CARD").tone == "good"


@pytest.mark.parametrize("seed", range(20))
def test_nothing_is_lost_if_a_card_is_emptied_after_a_good_answer(db, tmp_path, seed):
    rng = random.Random(seed)
    for name in ("nas", "usb"):
        scan(db, tmp_path, **{name: {f"{rng.choice(['', 'x/'])}{number}": f"content {rng.randrange(12)}" for number in range(10)}})
    write_files(tmp_path / "card", {f"{rng.choice(['', 'DCIM/'])}{number}": f"content {rng.randrange(rng.choice([6, 13]))}" for number in range(6)})
    first = read_outside_folder(db, tmp_path / "card") if rng.random() < 0.5 else None
    for _ in range(rng.randrange(8)):  # after the last scan
        file = rng.choice([path for name in ("nas", "usb", "card") for path in (tmp_path / name).rglob("*") if path.is_file()])
        rng.choice([file.unlink, lambda file=file: file.write_text(f"new {rng.random()}")])()
    if not any(path.is_file() for path in (tmp_path / "card").rglob("*")):
        return
    report = check_outside_folder(db, read_outside_folder(db, tmp_path / "card", known=first))
    elsewhere = {path.read_text() for name in ("nas", "usb") for path in (tmp_path / name).rglob("*") if path.is_file()}
    on_card = {path.relative_to(tmp_path / "card").as_posix(): path.read_text() for path in (tmp_path / "card").rglob("*") if path.is_file()}
    missing = {path for path, text in on_card.items() if text not in elsewhere}
    assert missing <= set(without_copy(report)) and report.file_count == len(on_card)
    assert not (report.is_covered and missing)


def test_commands(tmp_path):
    def run(*arguments, exit_code=0):
        result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), *arguments], env={"COLUMNS": "250"})
        assert result.exit_code == exit_code, result.output
        return result

    write_files(tmp_path / "nas", {"a": "a"})
    write_files(tmp_path / "CARD", {"a": "a"})
    run("scan", str(tmp_path / "nas"))
    card = str((tmp_path / "CARD").resolve())
    result = run("covered", card)
    assert f"Everything in {card}" in result.stdout and "isn't in the catalog. Its files are read now" in result.stderr
    write_files(tmp_path / "CARD", {"b": "b"})
    assert f"Don't delete {card}: 1 of its 2 files" in run("covered", card, exit_code=1).stdout
    assert "1 file (1 B)" in run("rescue", card, str(tmp_path / "nas"), "-o", str(tmp_path / "copy.sh")).stdout
    assert run("roots", "-f", "json").stdout.count('"name"') == 1
