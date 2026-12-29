"""Files that were changed, but have their old size and date, as the containers of encrypted disks: no scan notices that.

So before anybody hears that a folder can be deleted, files that were touched since hashtrail has read them are read once more.
"""

import os
from pathlib import Path

import pytest

from hashtrail.analysis import touched_files
from hashtrail.analysis.coverage import check_coverage, check_outside_folder
from hashtrail.analysis.file_history import CHANGED, MAYBE_CHANGED, THERE, describe_sightings, sightings_of_content
from hashtrail.analysis.outside import read_outside_folder
from hashtrail.catalog.roots import require_root
from hashtrail.scan.hashing import HashOutcome, read_and_hash

from helpers import FIXED_MTIME, let_days_pass, scan_tree, sha256, write_files


def container(number: int) -> str:
    """Its size can be divided by 512, as that of every container."""
    return f"container {number}".ljust(1024)


def scan(db, tmp_path: Path, **roots: dict[str, str]) -> None:
    for name, files in roots.items():
        write_files(tmp_path / name, files)
        scan_tree(db, (tmp_path / name).resolve(), name)


def change(file: Path, text: str) -> None:
    """With the old date, as some programs do."""
    details = file.stat()
    assert len(text) == details.st_size
    file.write_text(text)
    os.utime(file, ns=(details.st_atime_ns, details.st_mtime_ns))


@pytest.fixture
def files_read(monkeypatch) -> list[str]:
    """The files that a check reads once more, each with its folder."""
    files: list[str] = []
    monkeypatch.setattr(touched_files, "read_and_hash", lambda path, on_chunk: files.append("/".join(path.parts[-2:])) or read_and_hash(path, on_chunk))
    return files


def test_old_copy_of_a_container_is_no_copy(db, tmp_path, files_read):
    files = {"old/secret": container(1), "old/a.txt": "a"}
    scan(db, tmp_path, usb=files, nas=files)
    let_days_pass(db, 2)
    usb, nas = require_root(db, "usb"), require_root(db, "nas")
    change(tmp_path / "usb/old/secret", container(2))
    report = check_coverage(db, usb, "old")
    assert (report.tone, report.changed_since_scan) == ("bad", ["old/secret"])
    assert "Don't delete usb:old yet" in report.verdict
    # The other way round: it is the copy that was changed.
    [file] = check_coverage(db, nas, "").uncovered
    assert file.location.label == "nas:old/secret" and "the copy is gone or has changed since the last scan" in file.note
    write_files(tmp_path / "card", files)
    assert check_outside_folder(db, read_outside_folder(db, (tmp_path / "card").resolve()), ["usb"]).tone == "bad"
    # A verify reads it, so it finds the new content. Then nothing has to be read anymore.
    scan_tree(db, tmp_path / "usb", "usb", verify=True)
    scan_tree(db, tmp_path / "nas", "nas", verify=True)
    files_read.clear()
    assert [file.location.label for file in check_coverage(db, usb, "old").uncovered] == ["usb:old/secret"] and files_read == []


@pytest.mark.parametrize("changed_root", ["usb", "nas"])
def test_container_that_was_moved_after_it_was_changed(db, tmp_path, files_read, changed_root):
    """The next scan recognises it by its number, and doesn't read it. So it knows the new place, but not the new content."""
    files = {"old/secret": container(1), "old/a.jpg": "a", "b": "b"}
    for name in ("usb", "nas"):
        write_files(tmp_path / name, files)
        os.utime(tmp_path / name / "old/secret", ns=(FIXED_MTIME * 10**9 + 123_456_789,) * 2)
    scan(db, tmp_path, usb={}, nas={})
    let_days_pass(db, 30)
    change(tmp_path / changed_root / "old/secret", container(2))
    (tmp_path / changed_root / "old").rename(tmp_path / changed_root / "moved")
    scan_tree(db, tmp_path / changed_root, changed_root)
    let_days_pass(db, -1)  # the scan that finds it is a day later
    rows = db.execute("SELECT f.path FROM file_version AS v JOIN folder AS f ON f.id = v.folder_id WHERE name = 'secret' AND removed_in_scan_id IS NULL")
    assert {path for (path,) in rows} == {"old", "moved"}  # both with the same content
    report = check_coverage(db, require_root(db, "usb"), "moved" if changed_root == "usb" else "old")
    assert report.tone == "bad" and "secret" in str(report.changed_since_scan or report.uncovered)
    assert "moved/a.jpg" not in files_read  # photos are sorted into other folders all the time: they aren't read because of that


def test_files_that_were_only_touched_are_still_copies(db, tmp_path, monkeypatch, files_read):
    """After opening, tagging or renaming a file, it seems to be touched as well. That must not raise doubts all the time."""
    files = {f"{number}.jpg": f"photo {number}" for number in range(5)} | {"film.mkv": "a film that somebody has watched"}
    scan(db, tmp_path, usb=files, nas=files)
    let_days_pass(db, 2)
    # All files were made after "the last scans" here.
    assert check_coverage(db, require_root(db, "usb"), "").tone == "good" and len(files_read) == 12
    files_read.clear()
    monkeypatch.setattr(touched_files, "MOST_BYTES", 25)
    assert check_coverage(db, require_root(db, "usb"), "").tone == "good" and files_read == ["usb/0.jpg", "usb/1.jpg", "usb/2.jpg"]


def test_doubt_about_containers_that_are_too_big(db, tmp_path, monkeypatch, files_read):
    files = {"small": container(1), "big": container(2) * 2, "photo 1": "x" * 900, "photo 2": "y" * 901, "photo 3": "z" * 4000}
    scan(db, tmp_path, usb=files, nas=files)
    let_days_pass(db, 2)
    usb = require_root(db, "usb")
    monkeypatch.setattr(touched_files, "MOST_BYTES", 5000)  # for the containers, and as much for the photos
    report = check_coverage(db, usb, "")
    assert report.is_covered and report.tone == "neutral" and report.verdict.startswith("According to the last scans")
    assert files_read[:4] == ["usb/photo 1", "usb/photo 2", "usb/small", "usb/big"] and sorted(files_read[4:]) == ["nas/photo 1", "nas/photo 2", "nas/small"]
    [doubt] = report.maybe_changed
    assert doubt.startswith("1 file (2.0 KB) of nas was touched after hashtrail had read it, although the date is the same, e.g. nas:big.")
    assert doubt in report.remarks and doubt.endswith("To be sure, verify nas, then check again.")
    monkeypatch.setattr(touched_files, "MOST_BYTES", 0)
    here, there = check_coverage(db, usb, "").maybe_changed
    assert here.startswith("2 files (3.1 KB) of usb were touched after hashtrail had read them") and "of nas were" in there
    for name in ("usb", "nas"):
        scan_tree(db, tmp_path / name, name, verify=True)
    files_read.clear()
    assert check_coverage(db, usb, "").tone == "good" and files_read == []


def test_where_else_a_container_is(db, tmp_path, monkeypatch):
    """Before somebody deletes a file, "there" has to mean that this content is there."""
    scan(db, tmp_path, one={"secret": container(1)}, two={"secret": container(1)}, three={"secret": container(1)})
    let_days_pass(db, 2)

    def states(**options) -> dict[str, str]:
        return {it.location.root_name: it.state for it in sightings_of_content(db, sha256(container(1)), **options)}

    change(tmp_path / "two/secret", container(2))
    assert states() == {"one": THERE, "two": THERE, "three": THERE}  # without reading, nobody knows better
    assert states(read_again=True) == {"one": THERE, "two": CHANGED, "three": THERE}
    monkeypatch.setattr(touched_files, "MOST_BYTES", 1024)
    assert states(read_again=True) == {"one": THERE, "two": MAYBE_CHANGED, "three": MAYBE_CHANGED}
    text = describe_sightings(sightings_of_content(db, sha256(container(1)), read_again=True))
    assert "2 of them maybe changed since it was read, although the date is the same" in text


def test_touched_file_that_cannot_be_read_anymore(db, tmp_path, monkeypatch):
    scan(db, tmp_path, usb={"a": "a", "b": "b"}, nas={"a": "a", "b": "b"})
    let_days_pass(db, 2)
    broken = HashOutcome(error="Input/output error")
    monkeypatch.setattr(touched_files, "read_and_hash", lambda path, on_chunk: broken if path.name == "a" else read_and_hash(path, on_chunk))
    report = check_coverage(db, require_root(db, "usb"), "")
    assert [(problem.path, problem.reason) for problem in report.unreadable] == [("a", "Input/output error")]
    [file] = report.uncovered
    assert file.location.label == "usb:a" and "the copy can't be read (Input/output error): nas:a" in file.note


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_verify_that_could_not_read_a_file_says_nothing_about_it(db, tmp_path):
    """The container was changed, and after that, the disk couldn't read it anymore. So nobody knows the new content, but there is one."""
    scan(db, tmp_path, usb={"secret": container(1)}, nas={"secret": container(1)})
    let_days_pass(db, 5)
    change(tmp_path / "usb/secret", container(2))
    (tmp_path / "usb/secret").chmod(0)
    scan_tree(db, tmp_path / "usb", "usb", verify=True)
    let_days_pass(db, -1)  # that was a day after the change
    report = check_coverage(db, require_root(db, "usb"), "")
    assert report.tone == "bad" and [problem.path for problem in report.unreadable] == ["secret"]


def test_date_in_the_future_says_nothing(db, tmp_path, files_read, monkeypatch):
    """The clock of a NAS can be wrong. Then everything on it would seem to be touched, for years."""
    scan(db, tmp_path, usb={"a": "a"}, nas={"a": "a"})
    let_days_pass(db, 2)
    monkeypatch.setattr(touched_files.time, "time_ns", lambda: (FIXED_MTIME - 10**6) * 10**9)
    assert check_coverage(db, require_root(db, "usb"), "").tone == "good" and files_read == []
