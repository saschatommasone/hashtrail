"""Tests of finding damaged files, and of the script that replaces them by intact copies.

The script is really run here, with invented files.
"""

import json
import os
import random
import shutil
import signal
import subprocess
import time
from collections import Counter
from contextlib import suppress
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hashtrail.analysis.damage import DamageReport, find_damaged_files
from hashtrail.catalog.roots import describe_state, require_root, root_summaries
from hashtrail.cli import app
from hashtrail.errors import HashtrailError
from hashtrail.importing.manifest import import_manifests
from hashtrail.repair_script import save_script

from helpers import (
    FIXED_MTIME,
    SHELLS,
    interrupt_question,
    let_days_pass,
    listen_to_signals,
    replace_by_link,
    scan_tree,
    sha256,
    simulate_inodes,
    unplug,
    write_files,
)
from test_cleanup import ODD_NAMES


def scan(db, tmp_path: Path, **roots: dict[str, str]) -> None:
    for name, files in roots.items():
        write_files(tmp_path / name, files)
        scan_tree(db, tmp_path / name, name)


def damage(file: Path, content: str) -> None:
    """Change a file as a failing disk does: with the same size and date, in the same place on the disk."""
    details = file.stat()
    assert len(content.encode()) == details.st_size
    with open(file, "r+b") as stream:
        stream.write(content.encode())
    os.utime(file, ns=(details.st_atime_ns, details.st_mtime_ns))


def damaged(report: DamageReport) -> dict[str, str]:
    return {file.location.label: file.problem for file in report.files}


def run(script: Path, *arguments: str, answer: str = "y\n", shell: str = "/bin/sh") -> subprocess.CompletedProcess:
    return subprocess.run(
        [*shell.split(), str(script), *arguments], input=answer, capture_output=True, text=True, errors="replace", timeout=60, preexec_fn=listen_to_signals
    )


def contents(*folders: Path) -> dict[str, str]:
    return {str(path): path.read_text() for folder in folders for path in folder.rglob("*") if path.is_file()}


def test_damaged_file_is_found_until_it_is_repaired(db, tmp_path):
    scan(db, tmp_path, usb={"P/a.jpg": "good one", "b": "b"}, nas={"copy.jpg": "good one"})
    assert find_damaged_files(db).verdict == "No damaged files are known, because nobody has looked yet."
    damage(tmp_path / "usb/P/a.jpg", "bad one!")
    scan_tree(db, tmp_path / "usb", "usb")
    assert not find_damaged_files(db).files  # a normal scan doesn't notice it
    assert len(scan_tree(db, tmp_path / "usb", "usb", verify=True).silent_changes) == 1
    for _ in range(2):
        [file] = find_damaged_files(db).files
        assert (file.location.label, file.copies, file.problem) == ("usb:P/a.jpg", "nas:copy.jpg", "")
        assert (file.sha256, file.intact_sha256) == (sha256("bad one!"), sha256("good one"))
        scan_tree(db, tmp_path / "usb", "usb", verify=True)  # it is still damaged, and that is no news
    assert not find_damaged_files(db, ["nas"]).files

    save_script(find_damaged_files(db), tmp_path / "repair.sh")
    date = (tmp_path / "usb/P/a.jpg").stat().st_mtime_ns
    assert "1 could be replaced" in run(tmp_path / "repair.sh", "--check").stdout and "Nothing was changed" in run(tmp_path / "repair.sh", answer="n\n").stdout
    assert (tmp_path / "usb/P/a.jpg").read_text() == "bad one!"
    result = run(tmp_path / "repair.sh")
    assert (result.returncode, result.stderr) == (0, "") and "1 replaced, 0 are fine already, 0 left alone." in result.stdout
    assert contents(tmp_path / "usb/P") == {str(tmp_path / "usb/P/a.jpg"): "good one", str(tmp_path / "usb/P/a (damaged).jpg"): "bad one!"}
    assert (tmp_path / "usb/P/a.jpg").stat().st_mtime_ns // 1000 == date // 1000
    assert "0 replaced, 1 are fine already" in run(tmp_path / "repair.sh").stdout  # once more


@pytest.mark.parametrize("verify", [False, True])
def test_repaired_file_is_not_damaged_once_more(db, tmp_path, verify):
    # A verify saw that its content was another one than before. So the repaired file was "damaged", and its intact copy the damaged one.
    scan(db, tmp_path, usb={"a": "good", "b": "b"}, nas={"a": "good"})
    damage(tmp_path / "usb/a", "bad!")
    scan_tree(db, tmp_path / "usb", "usb", verify=True)
    save_script(find_damaged_files(db), tmp_path / "repair.sh")
    run(tmp_path / "repair.sh")
    assert scan_tree(db, tmp_path / "usb", "usb", verify=verify).silent_changes == ()
    assert not find_damaged_files(db).files
    damage(tmp_path / "usb/a", "bad!")  # but if it is damaged again, that is noticed
    [change] = scan_tree(db, tmp_path / "usb", "usb", verify=True).silent_changes
    assert change.old_sha256 == sha256("good") and [file.intact_sha256 for file in find_damaged_files(db).files] == [sha256("good")]


def test_answer_is_only_good_if_somebody_has_looked(db, tmp_path):
    """It was green, even if nothing had ever been verified."""
    assert find_damaged_files(db).tone == "neutral"  # nothing was scanned
    scan(db, tmp_path, usb={"a": "a"}, nas={"a": "a"})
    assert find_damaged_files(db).tone == "neutral"
    scan_tree(db, tmp_path / "usb", "usb", verify=True)
    report = find_damaged_files(db)
    assert (report.tone, report.verdict) == ("neutral", "No damaged files are known.") and report.remark.endswith("Never verified: nas.")
    assert find_damaged_files(db, ["usb"]).tone == "good"
    scan_tree(db, tmp_path / "nas", "nas", verify=True)
    assert find_damaged_files(db).tone == "good"
    write_files(tmp_path, {"list": f"{sha256('a').hex()}  /old/a\n"})
    import_manifests(db, "old list", [tmp_path / "list"], "/old")
    assert find_damaged_files(db).tone == "good"  # nobody can verify a list
    let_days_pass(db, 400)
    assert find_damaged_files(db).tone == "neutral"  # that says little about today


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_files_that_cannot_be_read_are_mentioned(db, tmp_path):
    """A disk that fails mostly begins with that. But here, there was only: "No damaged files are known"."""
    scan(db, tmp_path, usb={"a": "a", "b": "b"})
    write_files(tmp_path / "usb", {"never": "x"})
    (tmp_path / "usb/never").chmod(0)
    scan_tree(db, tmp_path / "usb", "usb", verify=True)
    report = find_damaged_files(db)
    assert (report.tone, report.verdict) == ("neutral", "No damaged files are known.")
    assert report.remarks[0] == "1 file or folder could not be read by the last scan, so what is in there is unknown, e.g. usb:never (Permission denied)."
    (tmp_path / "usb/a").chmod(0)
    scan_tree(db, tmp_path / "usb", "usb", verify=True)
    report = find_damaged_files(db)
    assert (report.tone, report.verdict) == ("bad", "1 file can't be read anymore. Apart from that, no damaged files are known.")
    assert report.remarks[0].startswith("2 files or folders could not be read") and find_damaged_files(db, []).no_longer_readable == 1


@pytest.fixture
def usb(db, tmp_path) -> Path:
    """The folder of a root with a few files, all with a date of their own."""
    write_files(tmp_path / "usb", {"P/a.jpg": "good", "P/b.jpg": "fine", "c.jpg": "c"})
    for number, name in enumerate(("P/a.jpg", "P/b.jpg", "c.jpg")):
        os.utime(tmp_path / "usb" / name, ns=(FIXED_MTIME * 10**9 + 123_456_789 + number,) * 2)
    scan_tree(db, tmp_path / "usb", "usb")
    return tmp_path / "usb"


def damaged_files(db) -> dict[str, bytes]:
    return {file.location.label: file.intact_sha256 for file in find_damaged_files(db).files}


def test_damaged_file_that_is_moved_is_still_damaged(db, usb):
    """Whoever sorted the files after a verify saw "No damaged files are known", in green: hashtrail only knew the damage of the old place."""
    damage(usb / "P/a.jpg", "bad!")
    scan_tree(db, usb, "usb", verify=True)
    assert damaged_files(db) == {"usb:P/a.jpg": sha256("good")}
    (usb / "P").rename(usb / "Q")
    for verify in (False, True):  # the verify reads the same damaged content as before, so it can't tell
        scan_tree(db, usb, "usb", verify=verify)
        assert damaged_files(db) == {"usb:Q/a.jpg": sha256("good")} and find_damaged_files(db).tone == "bad"
    (usb / "Q/a.jpg").rename(usb / "Q/renamed.jpg")
    scan_tree(db, usb, "usb")
    assert damaged_files(db) == {"usb:Q/renamed.jpg": sha256("good")}
    # It is damaged once more. What it should contain is still what somebody has saved.
    damage(usb / "Q/renamed.jpg", "BAD?")
    [change] = scan_tree(db, usb, "usb", verify=True).silent_changes
    assert change.old_sha256 == sha256("good") and damaged_files(db) == {"usb:Q/renamed.jpg": sha256("good")}
    damage(usb / "Q/renamed.jpg", "good")  # repaired
    assert scan_tree(db, usb, "usb", verify=True).silent_changes == () and damaged_files(db) == {}


@pytest.mark.parametrize("numbers_begin_at", [0, 2**63])
def test_file_that_is_found_damaged_in_a_new_place(db, usb, monkeypatch, numbers_begin_at):
    """The verify has said it once. But after that, "Damaged files" didn't know anything about it.

    Some disks have numbers that only fit into the catalog as negative ones. So has every second file on a disk that is mounted within a root.
    """
    simulate_inodes(monkeypatch, lambda number: number + numbers_begin_at)
    scan_tree(db, usb, "usb")
    assert (db.execute("SELECT MIN(inode) FROM file_version").fetchone()[0] < 0) == (numbers_begin_at > 0)
    (usb / "P").rename(usb / "Q")
    damage(usb / "Q/a.jpg", "bad!")
    [change] = scan_tree(db, usb, "usb", verify=True).silent_changes
    assert change.path == "Q/a.jpg" and damaged_files(db) == {"usb:Q/a.jpg": sha256("good")}
    (usb / "Q").rename(usb / "R")
    scan_tree(db, usb, "usb")
    assert damaged_files(db) == {"usb:R/a.jpg": sha256("good")}


def test_copies_of_a_damaged_file_are_damaged(db, usb, tmp_path):
    """E.g. if the folder was moved to another disk after the verify. But a file that was there before isn't: it was read on its own."""
    write_files(tmp_path / "nas", {"x/c.jpg": "B"})
    os.utime(tmp_path / "nas/x/c.jpg", ns=(usb.joinpath("c.jpg").stat().st_mtime_ns,) * 2)
    scan_tree(db, tmp_path / "nas", "nas")
    damage(usb / "P/a.jpg", "bad!")
    damage(usb / "c.jpg", "B")
    scan_tree(db, usb, "usb", verify=True)
    shutil.copytree(usb / "P", tmp_path / "nas/P")
    write_files(tmp_path / "nas", {"another file.jpg": "bad!"})  # by chance, with another date and name
    scan_tree(db, tmp_path / "nas", "nas")
    assert damaged_files(db) == {"usb:P/a.jpg": sha256("good"), "usb:c.jpg": sha256("c"), "nas:P/a.jpg": sha256("good")}
    write_files(tmp_path / "nas", {"P/a.jpg": "good"})
    scan_tree(db, tmp_path / "nas", "nas")
    assert "nas:P/a.jpg" not in damaged_files(db)


def test_photos_that_change_their_numbers_are_not_damaged(db, tmp_path, monkeypatch):
    """Those of a burst have the same size and date. If they are deleted and copied to the card again, FAT gives them each other's numbers."""
    numbers: dict[int, int] = {}
    simulate_inodes(monkeypatch, lambda number: numbers.setdefault(number, len(numbers) + 10))
    card = tmp_path / "card"
    scan(db, tmp_path, card={"0.jpg": "good", "x/1.jpg": "photo A", "y/1.jpg": "photo B", "z/1.jpg": "photo C"})
    assert sorted(numbers.values()) == [10, 11, 12, 13]
    for name in "xyz":
        shutil.rmtree(card / name)
    # The first one is new. The others have the same name as before, but the number of another one of this name.
    write_files(card, {"new/9.jpg": "photo D", "x2/1.jpg": "photo A", "y2/1.jpg": "photo B", "z2/1.jpg": "photo C"})
    numbers.clear()
    names = ("0.jpg", "new/9.jpg", "z2/1.jpg", "x2/1.jpg", "y2/1.jpg")
    numbers.update({(card / name).stat().st_ino: number for number, name in enumerate(names, start=10)})
    damage(card / "0.jpg", "bad!")  # so that there is anything to find at all
    result = scan_tree(db, card, "card", verify=True, allow_mass_removal=True)
    assert [change.path for change in result.silent_changes] == ["0.jpg"] and damaged_files(db) == {"card:0.jpg": sha256("good")}


def test_names_that_scans_skip_were_never_verified(db, tmp_path):
    scan(db, tmp_path, usb={"a": "a", "b.raw": "b"})
    scan_tree(db, tmp_path / "usb", "usb", verify=True, also_exclude=["*.raw"])
    report = find_damaged_files(db)
    assert (report.tone, report.verdict) == ("neutral", "No damaged files are known.")
    assert report.remarks[0] == "Scans skip the names that you have chosen (usb: *.raw), so nobody has verified such files."


def test_damaged_files_are_a_part_of_the_state_of_a_root(db, tmp_path):
    """ "Verified: today" alone sounds as if all was well."""

    def states() -> dict[str, str]:
        return {summary["name"]: describe_state(summary) for summary in root_summaries(db)}

    scan(db, tmp_path, usb={"a": "good", "b": "fine", "c": "c"}, nas={"a": "good"})
    damage(tmp_path / "usb/a", "bad!")
    damage(tmp_path / "usb/b", "bad!")
    scan_tree(db, tmp_path / "usb", "usb", verify=True)
    assert states() == {"usb": "2 damaged", "nas": ""}
    db.execute("UPDATE scan SET stats = NULL WHERE kind = 'verify'")  # as if hashtrail had crashed right after that
    assert states()["usb"] == "2 damaged"
    write_files(tmp_path / "usb", {"a": "good"})
    scan_tree(db, tmp_path / "usb", "usb", verify=True)
    assert states()["usb"] == "1 damaged"


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_file_that_can_be_read_again_but_is_damaged(db, tmp_path):
    """A disk that is failing first says that it can't read a file, and later returns something else. Then an ordinary scan notices it."""
    scan(db, tmp_path, usb={"a": "good", "b": "b"}, nas={"a": "good"})
    (tmp_path / "usb/a").chmod(0)
    scan_tree(db, tmp_path / "usb", "usb", verify=True)
    (tmp_path / "usb/a").chmod(0o644)
    damage(tmp_path / "usb/a", "bad!")
    [change] = scan_tree(db, tmp_path / "usb", "usb").silent_changes
    assert (change.path, change.old_sha256) == ("a", sha256("good"))
    [file] = find_damaged_files(db).files
    assert (file.location.label, file.copies, file.intact_sha256) == ("usb:a", "nas:a", sha256("good"))


def test_nothing_is_looked_up_again_for_each_damaged_file(db, tmp_path, monkeypatch):
    """Is the disk connected, does it keep its numbers, and so on. On a network disk, that took longer than all the rest."""
    good = {f"{number}.jpg": f"good {number:02}" for number in range(20)}
    scan(db, tmp_path, usb=good, nas=good)
    with monkeypatch.context() as no_disk:
        no_disk.setattr("hashtrail.analysis.file_history.is_connected", lambda root: pytest.fail("nothing is damaged, so nobody has to wait for a disk"))
        assert not find_damaged_files(db).files
    for name, text in good.items():
        damage(tmp_path / "usb" / name, text.replace("good", "BAD!"))
    scan_tree(db, tmp_path / "usb", "usb", verify=True)
    asked = Counter()
    for name in ("stat", "lstat"):
        ask = getattr(os, name)
        monkeypatch.setattr(os, name, lambda path, *args, ask=ask, **options: asked.update([str(path)]) or ask(path, *args, **options))
    assert len(find_damaged_files(db).repairable) == len(good)
    assert asked[str(tmp_path / "usb/1.jpg")] and max(asked.values()) < 10, asked.most_common(5)


def test_copy_in_a_recycle_bin_helps_if_there_is_no_better_one(db, tmp_path):
    scan(db, tmp_path, usb={"a": "good"}, nas={".recycle/a": "good"})
    damage(tmp_path / "usb/a", "bad!")
    scan_tree(db, tmp_path / "usb", "usb", verify=True)
    assert find_damaged_files(db).files[0].repair.copy.label == "nas:.recycle/a"
    scan(db, tmp_path, zip={"a": "good"})
    assert find_damaged_files(db).files[0].repair.copy.label == "zip:a"


def test_another_file_in_the_place_of_a_file_is_not_damaged(db, tmp_path):
    """It has the same size and date, but another inode number. An ordinary scan reads it because of that."""
    scan(db, tmp_path, usb={"a": "good", "b": "b"})
    write_files(tmp_path / "usb", {"new": "else"})
    (tmp_path / "usb/new").rename(tmp_path / "usb/a")
    result = scan_tree(db, tmp_path / "usb", "usb")
    assert result.stats.modified == 1 and result.silent_changes == () and not find_damaged_files(db).files
    damage(tmp_path / "usb/a", "bad!")
    [change] = scan_tree(db, tmp_path / "usb", "usb", verify=True).silent_changes
    [file] = find_damaged_files(db).files
    assert change.old_sha256 == file.intact_sha256 == sha256("else")  # and not what was in the file before that one


def test_file_that_is_damaged_twice_still_knows_its_first_content(db, tmp_path):
    scan(db, tmp_path, usb={"a": "good"}, nas={"a": "good"})
    for content in ("bad1", "bad2"):
        damage(tmp_path / "usb/a", content)
        [change] = scan_tree(db, tmp_path / "usb", "usb", verify=True).silent_changes
        assert change.old_sha256 == sha256("good")
    [file] = find_damaged_files(db).files
    assert (file.sha256, file.intact_sha256) == (sha256("bad2"), sha256("good"))


def test_saved_files_are_not_damaged(db, tmp_path):
    scan(db, tmp_path, usb={"a": "good", "b": "good"}, nas={"a": "good"})
    write_files(tmp_path / "usb", {"a": "new!"})
    os.utime(tmp_path / "usb/a")  # it was saved
    damage(tmp_path / "usb/b", "bad!")
    scan_tree(db, tmp_path / "usb", "usb", verify=True)
    assert damaged(find_damaged_files(db)) == {"usb:b": ""}
    os.utime(tmp_path / "usb/b")  # somebody has looked at it, and saved it
    scan_tree(db, tmp_path / "usb", "usb")
    assert not find_damaged_files(db).files


def test_files_that_cannot_be_repaired_now(db, tmp_path):
    scan(db, tmp_path, usb={"a": "good", "b": "only here", "c": "12345"}, old={"c": "12345"})
    (tmp_path / "disks").mkdir()
    write_files(tmp_path / "disks/nas", {"a": "good"})
    scan_tree(db, tmp_path / "disks/nas", "nas")
    for name, content in {"a": "bad!", "b": "bad: here", "c": "bad: "}.items():
        damage(tmp_path / "usb" / name, content)
    scan_tree(db, tmp_path / "usb", "usb", verify=True)
    unplug(tmp_path / "disks/nas")
    (tmp_path / "old/c").write_text("somebody has changed it")
    report = find_damaged_files(db)
    assert damaged(report) == {
        "usb:a": "no intact copy can be reached right now",
        "usb:b": "no intact copy can be reached right now",
        "usb:c": "no intact copy can be reached right now",
    }
    assert report.files[0].copies == "nas:a (there at the last scan)" and report.files[1].copies == "none"
    assert report.verdict == "3 files seem to be damaged. No intact copy can be reached right now."
    with pytest.raises(HashtrailError, match="no script to save"):
        save_script(report, tmp_path / "repair.sh")
    (tmp_path / "usb/b").write_text("changed since")
    assert damaged(find_damaged_files(db))["usb:b"] == "it is gone or was changed since: scan it again"
    db.execute("UPDATE root SET host = 'ssh://nas' WHERE name = 'usb'")
    assert set(damaged(find_damaged_files(db)).values()) == {"it is on another machine"}


@pytest.mark.parametrize("shell", SHELLS)
def test_script_in_every_shell_with_odd_names(db, tmp_path, shell):
    odd = {name: f"content of {name}" for name in ODD_NAMES}
    folder = "old $(touch pwned) 'x'"
    scan(db, tmp_path, usb={f"{folder}/{name}": text for name, text in odd.items()}, nas=odd)
    for name, text in odd.items():
        damage(tmp_path / "usb" / folder / name, text.upper() if len(text.upper().encode()) == len(text.encode()) else "X" * len(text.encode()))
    scan_tree(db, tmp_path / "usb", "usb", verify=True)
    save_script(find_damaged_files(db), tmp_path / "repair.sh")
    result = run(tmp_path / "repair.sh", shell=shell)
    assert (result.returncode, result.stderr) == (0, "") and f"{len(odd)} replaced, 0 are fine already, 0 left alone." in result.stdout
    assert {name: (tmp_path / "usb" / folder / name).read_text() for name in odd} == odd
    assert len(list((tmp_path / "usb" / folder).iterdir())) == 2 * len(odd)
    assert not list(tmp_path.rglob("pwned")) and not Path("pwned").exists()


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("how", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM])
def test_ctrl_c_ends_the_script_at_once_while_it_asks(db, tmp_path, shell, how):
    scan(db, tmp_path, usb={"a": "good"}, nas={"a": "good"})
    damage(tmp_path / "usb/a", "bad!")
    scan_tree(db, tmp_path / "usb", "usb", verify=True)
    save_script(find_damaged_files(db), tmp_path / "repair.sh")
    before = contents(tmp_path / "usb", tmp_path / "nas")
    interrupt_question(tmp_path / "repair.sh", shell, how)
    assert contents(tmp_path / "usb", tmp_path / "nas") == before


def test_script_leaves_alone_what_has_changed(db, tmp_path):
    names = ("saved", "gone", "copy damaged", "copy gone", "copy is a link", "name taken", "name is a link", "a link", "fine")
    files = {name: f"good {name}" for name in names}
    scan(db, tmp_path, usb=files, nas=files)
    for name, text in files.items():
        damage(tmp_path / "usb" / name, text.replace("good", "BAD!"))
    scan_tree(db, tmp_path / "usb", "usb", verify=True)
    save_script(find_damaged_files(db), tmp_path / "repair.sh")
    usb, nas = tmp_path / "usb", tmp_path / "nas"
    (usb / "saved").write_text("my new text")
    (usb / "gone").unlink()
    damage(nas / "copy damaged", "BAD?" + files["copy damaged"][4:])
    (nas / "copy gone").unlink()
    (usb / "name taken (damaged)").write_text("mine")
    (usb / "a link").rename(usb / "elsewhere")
    (usb / "a link").symlink_to(usb / "elsewhere")
    replace_by_link(nas / "copy is a link", tmp_path / "other disk/1")
    (usb / "name is a link (damaged)").symlink_to("nowhere")
    before = contents(usb)
    for arguments in (["--check"], []):
        output = run(tmp_path / "repair.sh", *arguments).stdout
        assert output.count("LEFT ALONE") == 8, output
    after = contents(usb)
    assert after.pop(str(usb / "fine (damaged)")) == "BAD! fine" and after.pop(str(usb / "fine")) == "good fine"
    before.pop(str(usb / "fine"))
    assert after == before


def test_script_says_where_the_damaged_file_is(db, tmp_path, monkeypatch):
    """From a certain moment on, a disk can refuse everything. Then there is no file with the old name, and nobody must think that it is gone."""
    scan(db, tmp_path, usb={"a": "good"}, nas={"a": "good"})
    damage(tmp_path / "usb/a", "bad!")
    scan_tree(db, tmp_path / "usb", "usb", verify=True)
    save_script(find_damaged_files(db), tmp_path / "repair.sh")
    new_name = tmp_path / "usb/a (damaged)"
    write_files(tmp_path / "programs", {"mv": f'#!/bin/sh\n[ ! -e "{new_name}" ] && exec /bin/mv "$@"\nexit 1\n'})
    (tmp_path / "programs/mv").chmod(0o755)
    with monkeypatch.context() as refuses:
        refuses.setenv("PATH", f"{tmp_path}/programs:{os.environ['PATH']}")
        for reason in ("The new file can't get its name.", "It isn't there anymore."):
            output = run(tmp_path / "repair.sh").stdout
            assert f"LEFT ALONE. {reason}\nThe old file still exists, but is now called:\n    {new_name}\nRun this script again" in output
            assert contents(tmp_path / "usb") == {str(new_name): "bad!"}
    assert "1 replaced" in run(tmp_path / "repair.sh").stdout  # the disk is all right again
    assert contents(tmp_path / "usb") == {str(new_name): "bad!", str(tmp_path / "usb/a"): "good"}


@pytest.mark.parametrize("seed", range(12))
def test_nothing_is_lost_whatever_happens(db, tmp_path, seed):
    """No content that was on the disks is missing after the script, also if it is killed at any moment, and a file only gets its own content."""
    rng = random.Random(seed)
    texts = {f"{folder}{number}": f"good {rng.randrange(12):02}" for folder in ("", "x/", "x/y/") for number in range(5)}
    scan(db, tmp_path, usb=texts, nas={name: text for name, text in texts.items() if rng.random() < 0.8})
    for name in rng.sample(sorted(texts), 9):
        damage(tmp_path / "usb" / name, f"BAD! {rng.randrange(12):02}")
    scan_tree(db, tmp_path / "usb", "usb", verify=True)
    report = find_damaged_files(db)
    save_script(report, tmp_path / "repair.sh")
    for _ in range(rng.randrange(6)):  # somebody goes on working
        file = rng.choice([path for name in ("usb", "nas") for path in (tmp_path / name).rglob("*") if path.is_file()])
        rng.choice([file.unlink, lambda: file.write_text(f"new {rng.random()}"), lambda: damage(file, "BAD: 77") if file.stat().st_size == 7 else None])()
    before = contents(tmp_path / "usb", tmp_path / "nas")
    for _ in range(3):
        process = subprocess.Popen(["/bin/sh", str(tmp_path / "repair.sh")], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        process.stdin.write(b"y\n")
        process.stdin.close()
        time.sleep(rng.random() * 0.3)
        with suppress(PermissionError, ProcessLookupError):  # it has just ended
            os.killpg(process.pid, rng.choice([signal.SIGKILL, signal.SIGHUP, signal.SIGTERM]))
        process.wait()
        assert set(before.values()) <= set(contents(tmp_path / "usb", tmp_path / "nas").values())
    run(tmp_path / "repair.sh")
    after = contents(tmp_path / "usb", tmp_path / "nas")
    assert set(before.values()) <= set(after.values()) and not list(tmp_path.rglob("*.unfinished"))
    for file in report.repairable:
        place = str(file.repair.file_on_disk)
        if place in before:
            assert after[place] == before[place] or sha256(after[place]) == file.intact_sha256
    assert all(after[place] == text for place, text in before.items() if place not in {str(file.repair.file_on_disk) for file in report.repairable})


def test_command(tmp_path):
    def call(*arguments, exit_code=0):
        result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), *arguments], env={"COLUMNS": "250"})
        assert result.exit_code == exit_code, result.output
        return result.stdout

    for name in ("usb", "nas"):
        write_files(tmp_path / name, {"a": "good"})
        call("scan", str(tmp_path / name))
    assert "No damaged files are known, because nobody has looked yet." in call("damaged")
    damage(tmp_path / "usb/a", "bad!")
    assert "hashtrail damaged --root usb -o repair.sh" in call("scan", "usb", "--verify", exit_code=1)
    answer = call("damaged", "-o", str(tmp_path / "repair.sh"))
    assert "1 file seems to be damaged. It can be replaced by an intact copy (4 B)." in answer and "nas:a" in answer
    assert "1 replaced" in run(tmp_path / "repair.sh").stdout
    [row] = json.loads(call("damaged", "-f", "json"))
    assert (row["location"], row["intact_sha256"]) == ("usb:a", sha256("good").hex())
