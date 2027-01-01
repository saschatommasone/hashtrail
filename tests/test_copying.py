"""Tests of copying what exists nowhere else, so that a folder can go: the plan, and the script that hashtrail writes for it.

The script is really run here, with invented files.
"""

import json
import os
import random
import shutil
import signal
import subprocess
from contextlib import closing
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hashtrail import copy_script
from hashtrail.analysis import copying
from hashtrail.analysis.copying import CopyPlan, plan_copying
from hashtrail.analysis.coverage import check_coverage
from hashtrail.catalog.database import open_catalog
from hashtrail.catalog.roots import create_root, require_root
from hashtrail.cli import app
from hashtrail.copy_script import save_script, what_next
from hashtrail.errors import HashtrailError
from hashtrail.mounted_disks import DiskBehind
from hashtrail.scan.targets import resolve_location

from helpers import SHELLS, FIXED_MTIME, OddStat, interrupt_question, replace_by_link, scan_tree, set_mtime, unplug, write_files

needs_a_mac = pytest.mark.skipif(not hasattr(os, "chflags"), reason="only on a Mac")
needs_locked_files = pytest.mark.skipif(os.geteuid() == 0, reason="root can read and write everywhere")


def scan(db, tmp_path: Path, **roots: dict[str, str]) -> None:
    for name, files in roots.items():
        (tmp_path / name).mkdir(exist_ok=True)
        write_files(tmp_path / name, files)
        scan_tree(db, tmp_path / name, name)


def plan(db, folder: str, target: Path, **options) -> CopyPlan:
    return plan_copying(db, *resolve_location(db, folder), target, **options)


def pairs(made: CopyPlan) -> dict[str, str]:
    """{file: place of the copy in the target folder}"""
    return {file.file.path: file.copy_on_disk.relative_to(made.target).as_posix() for file in made.files}


def files_in(folder: Path) -> dict[str, bytes]:
    return {path.relative_to(folder).as_posix(): path.read_bytes() for path in folder.rglob("*") if path.is_file()}


def run(script: Path, *arguments: str, answer: str = "y\n", shell: str = "/bin/sh", path: str = "/usr/bin:/bin") -> subprocess.CompletedProcess:
    return subprocess.run(
        [*shell.split(), str(script), *arguments], input=answer, env={"PATH": path}, capture_output=True, text=True, timeout=60,
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),  # it is ignored if the tests run in the background
    )  # fmt: skip


# --- the plan --------------------------------------------------------------------------------


def test_only_what_exists_nowhere_else_is_copied(db, tmp_path):
    scan(
        db,
        tmp_path,
        usb={"old/a": "a", "old/Letters/b": "only here", "old/c": "only here", "old/empty": "", "else": "x"},
        nas={"Photos/a": "a", "Letters/other": "y"},
    )
    made = plan(db, "usb:old", tmp_path / "nas")
    assert pairs(made) == {"old/Letters/b": "Letters/b"}  # with its folder, but without "old"
    assert made.target_root == "nas" and "1 more file has the same content" in made.remarks[0]
    assert made.verdict == "1 file (9 B) of usb:old has to be copied, so that nothing gets lost if you delete it."
    assert pairs(plan(db, "usb:old", tmp_path / "nas", copy_roots=["nas"])) == {"old/Letters/b": "Letters/b"}
    assert plan(db, "nas:Photos", tmp_path / "usb").verdict == "Nothing has to be copied from nas:Photos."
    with pytest.raises(HashtrailError, match="So there is no script to save"):
        save_script(plan(db, "nas:Photos", tmp_path / "usb"), tmp_path / "copy.sh")


def test_names_that_are_taken(db, tmp_path):
    scan(db, tmp_path, usb={"a.jpg": "mine", "b.jpg": "b", "c": "c"}, nas={})
    write_files(tmp_path / "nas", {"a.jpg": "other", "a (from usb).jpg": "another one", "b.jpg": "b"})  # not scanned yet
    made = plan(db, "usb:", tmp_path / "nas")
    assert pairs(made) == {"a.jpg": "a (from usb 2).jpg", "c": "c"}
    assert any("1 file is in" in remark and "already" in remark for remark in made.remarks)


@needs_locked_files
def test_file_in_the_way_that_cannot_be_read(db, tmp_path):
    """Is it the same one? Nobody can say. Before, there was no answer at all, only an error."""
    scan(db, tmp_path, usb={"a.jpg": "mine"}, nas={})
    write_files(tmp_path / "nas", {"a.jpg": "mine"})
    (tmp_path / "nas/a.jpg").chmod(0)
    assert pairs(plan(db, "usb:", tmp_path / "nas")) == {"a.jpg": "a (from usb).jpg"}


@pytest.mark.parametrize("root_name", ["old/usb", "line\nbreak", "ü" * 200])
def test_name_of_a_root_that_no_file_can_have(db, tmp_path, root_name):
    long_name = "ä" * 120 + ".jpg"
    write_files(tmp_path / "usb", {"a": "mine", long_name: "mine, too"})
    scan_tree(db, tmp_path / "usb", root_name)
    write_files(tmp_path / "nas", {"a": "other", long_name: "another one"})
    made = plan_copying(db, require_root(db, root_name), "", tmp_path / "nas")
    save_script(made, tmp_path / "copy.sh")
    assert "2 copied" in run(tmp_path / "copy.sh").stdout
    contents = list(files_in(tmp_path / "nas").values())
    assert sorted(contents) == sorted([b"mine", b"other", b"mine, too", b"another one"])


def test_names_that_only_differ_in_case(db, tmp_path):
    scan(db, tmp_path, usb={"x/a.jpg": "1", "X2/A.JPG": "2"}, nas={})
    # Such names can come from a disk that tells them apart. Here, both files are made to want the same place.
    names = copying.FreeNames(tmp_path / "nas", "usb", tmp_path / "usb", lambda: False)
    places = [names.find_free_one(tmp_path / "usb" / path, Path(wanted)) for path, wanted in (("x/a.jpg", "a.jpg"), ("X2/A.JPG", "A.JPG"))]
    assert [place.name for place in places] == ["a.jpg", "A (from usb).JPG"]


def test_folders_that_cannot_hold_the_copies(db, tmp_path):
    """Scans don't follow links, so nothing behind one would count as a copy. This one even leads back to the original."""
    scan(db, tmp_path, usb={"old/old/a": "a", "old/link/b": "b", "old/file/c": "c", "old/file/sub/d": "d", "old/fine/e": "e"}, nas={"fine/x": "x"})
    (tmp_path / "nas/link").symlink_to(tmp_path / "usb/old/link")
    write_files(tmp_path / "nas", {"file": "a file, not a folder"})
    assert pairs(plan(db, "usb:old", tmp_path / "nas")) == {
        "old/old/a": "old/a",
        "old/link/b": "link (from usb)/b",
        "old/file/c": "file (from usb)/c",
        "old/file/sub/d": "file (from usb)/sub/d",
        "old/fine/e": "fine/e",
    }
    # Next to the folder itself: its subfolder "old" would become "old", so the copies would be deleted, too.
    assert pairs(plan(db, "usb:old", tmp_path / "usb"))["old/old/a"] == "old (from usb)/a"


def test_copies_that_no_scan_will_see(db, tmp_path):
    """Without that, the check says "Don't delete" again and again, and nobody knows why."""
    scan(db, tmp_path, usb={"a.tmp": "a", "drafts/b": "b", "c": "c"})
    write_files(tmp_path / "nas", {"x": "x"})
    scan_tree(db, tmp_path / "nas", "nas", also_exclude=["*.tmp", "drafts"])
    [remark] = [remark for remark in plan(db, "usb:", tmp_path / "nas").remarks if "skip" in remark]
    assert remark == "2 of these copies will never count, because scans of nas skip their names, e.g. a.tmp. Change which names it skips before."
    (tmp_path / "nas/drafts").mkdir()
    assert any(remark.startswith("3 of these copies") and "e.g. drafts/a.tmp" in remark for remark in plan(db, "usb:", tmp_path / "nas/drafts").remarks)
    (tmp_path / "new").mkdir()  # not in the catalog yet: then only the usual clutter is skipped
    assert not [remark for remark in plan(db, "usb:", tmp_path / "new").remarks if "Change which" in remark]


def test_places_that_make_no_sense(db, tmp_path, monkeypatch):
    scan(db, tmp_path, usb={"old/x/a": "a"}, nas={"b": "b"})
    (tmp_path / "way").symlink_to(tmp_path / "usb/old/x")
    for inside in (tmp_path / "usb/old", tmp_path / "usb/old/x", tmp_path / "way"):
        with pytest.raises(HashtrailError, match="is in usb:old itself"):
            plan(db, "usb:old", inside)
    assert pairs(plan(db, "usb:old", tmp_path / "usb")) == {"old/x/a": "x/a"}  # next to it: that is fine
    with pytest.raises(HashtrailError, match="is not a folder"):
        plan(db, "usb:old", tmp_path / "missing")
    with pytest.raises(HashtrailError, match="The catalog has no files in usb:missing"):
        plan(db, "usb:missing", tmp_path / "nas")
    (tmp_path / "line\nbreak").mkdir()
    with pytest.raises(HashtrailError, match="line break"):
        plan(db, "usb:old", tmp_path / "line\nbreak")
    monkeypatch.setattr(shutil, "disk_usage", lambda folder: shutil._ntuple_diskusage(10, 10, 0))
    with pytest.raises(HashtrailError, match="There isn't enough space"):
        plan(db, "usb:old", tmp_path / "nas")


@pytest.mark.parametrize("is_same_share", [True, False])
def test_share_that_is_mounted_twice(db, tmp_path, monkeypatch, is_same_share):
    """The system gives the two places different numbers. The top folders of most shares have the same inode number."""
    scan(db, tmp_path, one={"a": "a"}, two={"a" if is_same_share else "b": "b"})
    real_stat = os.stat

    def stat(place, *arguments, **options):
        details, name = real_stat(place, *arguments, **options), Path(str(place)).name
        return OddStat(details, st_ino=2, st_mtime_ns=5, st_dev=name) if name in ("one", "two") else details

    monkeypatch.setattr(copying.os, "stat", stat)
    monkeypatch.setattr(copying, "are_different_disks", lambda one, other: False)
    if is_same_share:
        with pytest.raises(HashtrailError, match="is in one:/ itself"):
            plan(db, "one:", tmp_path / "two")
    else:
        assert pairs(plan(db, "one:", tmp_path / "two")) == {"a": "a"}


@needs_locked_files
def test_what_the_catalog_does_not_know(db, tmp_path):
    scan(db, tmp_path, usb={"a": "a", "gone": "gone", "changed": "before", "line\nbreak": "x"})
    (tmp_path / "usb/gone").unlink()
    write_files(tmp_path / "usb", {"changed": "changed since", "new": "new", "secret": "s"})
    (tmp_path / "usb/secret").chmod(0)
    (tmp_path / "target").mkdir()
    made = plan(db, "usb:", tmp_path / "target")
    assert set(pairs(made)) == {"a"}
    remarks = "\n".join(made.remarks)
    assert "3 more files aren’t in the catalog as they are now" in remarks and "Copy 1 file yourself" in remarks
    assert "isn't in the catalog yet" in remarks and "Both folders are on the same disk" in remarks


def test_nothing_to_copy_is_only_good_news_if_nothing_is_missing(db, tmp_path):
    """The answer was green, and only a remark below said that there are files that nobody knows."""
    scan(db, tmp_path, usb={"a": "a", "b": "b"}, nas={"a": "a"})

    def answer() -> tuple[str, str]:
        made = plan(db, "usb:", tmp_path / "nas")
        assert not made.files
        return made.tone, made.verdict

    write_files(tmp_path / "nas", {"b": "b"})  # copied already, but not scanned
    assert answer() == ("neutral", "Nothing more has to be copied from usb:/. But the copies only count when nas was scanned.")
    scan_tree(db, tmp_path / "nas", "nas")
    assert answer() == ("good", "Nothing has to be copied from usb:/.")
    write_files(tmp_path / "usb", {"new": "new"})
    assert answer() == ("bad", "Don't delete usb:/ yet: 1 file or folder in it is unknown, so nobody can say whether it has to be copied.")
    (tmp_path / "usb/new").rename(tmp_path / "usb/line\nbreak")
    scan_tree(db, tmp_path / "usb", "usb")
    assert answer() == ("bad", "Don't delete usb:/ yet: 1 file has to be copied, but a script can't do that.")
    write_files(tmp_path / "usb", {"c": "c"})
    scan_tree(db, tmp_path / "usb", "usb")
    made = plan(db, "usb:", tmp_path / "nas")
    assert made.tone == "bad" and made.verdict == "At least 1 file (1 B) of usb:/ has to be copied before you can delete it, but that isn't all."


def test_nothing_to_copy_although_not_everything_is_certain(db, tmp_path):
    scan(db, tmp_path, usb={f"{number}": str(number) for number in range(1, 10)}, nas={})
    write_files(tmp_path / "disks/backup", {f"{number}": str(number) for number in range(1, 10)})
    scan_tree(db, tmp_path / "disks/backup", "backup")
    unplug(tmp_path / "disks/backup")
    made = plan(db, "usb:", tmp_path / "nas")
    assert (made.tone, made.verdict) == ("neutral", "Nothing has to be copied from usb:/, if the copies are still there.")
    db.execute("UPDATE file_version SET mtime_ns = NULL WHERE folder_id IN (SELECT id FROM folder WHERE root_id = ?)", (require_root(db, "backup").id,))
    made = plan(db, "usb:", tmp_path / "nas", copy_roots=["backup"])  # as if it was an imported list
    assert made.tone == "neutral" and "only known from an imported list" in made.remarks[0]


def test_folder_with_the_catalog_of_hashtrail(tmp_path):
    with closing(open_catalog(tmp_path / "home/.hashtrail/catalog.db")) as db:
        scan(db, tmp_path, home={"a": "a"}, nas={"a": "a"})
        made = plan(db, "home:", tmp_path / "nas")
        assert (made.tone, made.verdict) == ("bad", "Don't delete home:/: the catalog of hashtrail is in it.") and "its backups" in made.remarks[0]


@pytest.mark.parametrize("is_machine", [False, True])
def test_two_volumes_of_one_disk_and_two_shares_of_one_nas_break_together(db, tmp_path, monkeypatch, is_machine):
    scan(db, tmp_path, usb={"a": "a"}, nas={})
    monkeypatch.setattr(copying, "disk_behind", lambda folder, is_there: DiskBehind("one", "nas", is_machine=is_machine))
    assert f"Both folders are on {'nas' if is_machine else 'the same disk'}. If it breaks, both are gone." in plan(db, "usb:", tmp_path / "nas").remarks
    monkeypatch.setattr(copying, "disk_behind", lambda folder, is_there: DiskBehind(str(folder), "x"))
    assert not any("If it breaks" in remark for remark in plan(db, "usb:", tmp_path / "nas").remarks)


@pytest.mark.parametrize("problem", ["changed", pytest.param("not readable", marks=needs_locked_files)])
def test_file_that_is_not_as_the_catalog_says_stands_for_no_other_one(db, tmp_path, problem):
    """Two files had the same content. One of them was changed since: then the other one is the last that has it."""
    scan(db, tmp_path, usb={"a": "same", "b": "same", "c": "c"}, nas={})
    if problem == "changed":
        write_files(tmp_path / "usb", {"a": "something else"})
    else:
        (tmp_path / "usb/a").chmod(0)
        scan_tree(db, tmp_path / "usb", "usb", verify=True)
    made = plan(db, "usb:", tmp_path / "nas")
    assert pairs(made) == {"b": "b", "c": "c"}
    save_script(made, tmp_path / "copy.sh")
    run(tmp_path / "copy.sh")
    assert files_in(tmp_path / "nas") == {"b": b"same", "c": b"c"}
    assert problem != "changed" or any("Scan usb again" in remark for remark in made.remarks)


def test_disk_that_is_not_connected(db, tmp_path):
    write_files(tmp_path / "disks/usb", {"a": "a"})
    scan_tree(db, tmp_path / "disks/usb", "usb")
    unplug(tmp_path / "disks/usb")
    with pytest.raises(HashtrailError, match="Is its disk connected"):
        plan(db, "usb:", tmp_path)


# --- the script ------------------------------------------------------------------------------

ODD_NAMES = ["it's", "$(touch pwned)", "`touch pwned`", "-rf", "Übung 日本", "back\\slash", '"q"', "*", " space ", "a;b&c|d>e", "#", "%s%n", "~", ".hidden"]


@pytest.mark.parametrize("shell", SHELLS)
def test_script_in_every_shell_with_odd_names(db, tmp_path, shell):
    files = {f"{name}/{name}.jpg": name for name in ODD_NAMES}
    scan(db, tmp_path, usb=files, nas={"x": "x"})
    save_script(plan(db, "usb:", tmp_path / "nas"), tmp_path / "copy.sh")
    before = files_in(tmp_path / "usb")
    result = run(tmp_path / "copy.sh", "--check", shell=shell)
    assert f"{len(files)} would be copied" in result.stdout and set(files_in(tmp_path / "nas")) == {"x"}
    assert "Nothing was changed" in run(tmp_path / "copy.sh", shell=shell, answer="\n").stdout
    result = run(tmp_path / "copy.sh", shell=shell)
    assert result.returncode == 0 and f"{len(files)} copied, 0 there already, 0 not copied" in result.stdout, result.stdout + result.stderr
    assert files_in(tmp_path / "nas") == {**{path: name.encode() for path, name in files.items()}, "x": b"x"}
    assert (tmp_path / "nas/it's/it's.jpg").stat().st_mtime == FIXED_MTIME  # with the same date
    assert f"0 copied, {len(files)} there already" in run(tmp_path / "copy.sh", shell=shell).stdout
    assert files_in(tmp_path / "usb") == before and not list(tmp_path.rglob("pwned"))

    assert not check_coverage(db, require_root(db, "usb"), "").is_covered
    scan_tree(db, tmp_path / "nas", "nas")
    assert check_coverage(db, require_root(db, "usb"), "").is_covered  # now it can go


def test_nothing_is_ever_replaced(db, tmp_path):
    usb = {"a": "a", "b": "b", "c": "c", "d/e": "e", "f": "f", "taken by a link": "g", "taken by a broken link": "h", "gone": "i", "is a link": "j"}
    scan(db, tmp_path, usb=usb, nas={})
    save_script(plan(db, "usb:", tmp_path / "nas"), tmp_path / "copy.sh")
    write_files(tmp_path / "nas", {"a": "somebody's", "d": "a file, not a folder"})
    (tmp_path / "nas/b").symlink_to(tmp_path / "usb/b")
    os.link(tmp_path / "usb/c", tmp_path / "nas/c")  # the same file is no copy
    write_files(tmp_path, {"other disk/g": "g"})
    (tmp_path / "nas/taken by a link").symlink_to(tmp_path / "other disk/g")
    (tmp_path / "nas/taken by a broken link").symlink_to("nowhere")
    (tmp_path / "usb/gone").unlink()
    replace_by_link(tmp_path / "usb/is a link", tmp_path / "other disk/j")
    result = run(tmp_path / "copy.sh")
    assert "1 copied, 0 there already, 8 not copied" in result.stdout and result.stdout.count("NOT COPIED. It isn't there anymore.") == 2
    assert os.readlink(tmp_path / "nas/taken by a broken link") == "nowhere" and not (tmp_path / "nas/is a link").exists()
    assert (tmp_path / "nas/a").read_text() == "somebody's" and (tmp_path / "nas/b").is_symlink()
    shutil.rmtree(tmp_path / "nas")
    result = run(tmp_path / "copy.sh")
    assert result.returncode == 1 and "This folder is not there" in result.stderr and not (tmp_path / "nas").exists()


def test_copies_that_are_damaged_or_not_complete(db, tmp_path):
    scan(db, tmp_path, usb={"a": "a", "b": "b"}, nas={})
    save_script(plan(db, "usb:", tmp_path / "nas"), tmp_path / "copy.sh")
    write_files(tmp_path / "programs", {"cp": '#!/bin/sh\ncase $1 in */a) printf X > "$2" ;; *) /bin/cp "$@" ;; esac\n'})
    (tmp_path / "programs/cp").chmod(0o755)
    result = run(tmp_path / "copy.sh", path=f"{tmp_path}/programs:/usr/bin:/bin")
    assert "1 copied, 0 there already, 1 not copied" in result.stdout and "The copy isn't the same" in result.stdout
    assert files_in(tmp_path / "nas") == {"b": b"b"}  # and nothing is left behind


@pytest.mark.parametrize("how", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM])
def test_stopping_the_script(db, tmp_path, how):
    scan(db, tmp_path, usb={f"{number}": str(number) for number in range(20)}, nas={})
    save_script(plan(db, "usb:", tmp_path / "nas"), tmp_path / "copy.sh")
    write_files(tmp_path / "programs", {"cp": f'#!/bin/sh\n/bin/cp "$@"\ncase $1 in */12) kill -{how.value} $PPID ;; esac\n'})
    (tmp_path / "programs/cp").chmod(0o755)
    result = run(tmp_path / "copy.sh", path=f"{tmp_path}/programs:/usr/bin:/bin")
    assert result.returncode == 130 and "You have stopped the script" in result.stdout
    copied = files_in(tmp_path / "nas")
    assert 0 < len(copied) < 20 and "12" not in copied and all(content == name.encode() for name, content in copied.items())
    # If it was killed in the middle of a file, the next time begins with that one again.
    [unfinished_name] = {line.split("}/")[1].split('"')[0] for line in (tmp_path / "copy.sh").read_text().splitlines() if "unfinished=" in line}
    (tmp_path / "nas" / unfinished_name).write_text("half")
    assert "0 not copied" in run(tmp_path / "copy.sh").stdout
    assert files_in(tmp_path / "nas") == files_in(tmp_path / "usb")


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("how", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM])
def test_ctrl_c_ends_the_script_at_once_while_it_asks(db, tmp_path, shell, how):
    scan(db, tmp_path, usb={"a": "a"}, nas={})
    save_script(plan(db, "usb:", tmp_path / "nas"), tmp_path / "copy.sh")
    interrupt_question(tmp_path / "copy.sh", shell, how)
    assert files_in(tmp_path / "nas") == {}


@needs_a_mac
def test_locked_files_and_tags_of_a_mac(db, tmp_path):
    scan(db, tmp_path, usb={"a": "a"}, nas={})
    subprocess.run(["xattr", "-w", "com.example.tag", "blue", str(tmp_path / "usb/a")], check=True)
    os.chflags(tmp_path / "usb/a", 0x2)  # locked in the Finder
    try:
        save_script(plan(db, "usb:", tmp_path / "nas"), tmp_path / "copy.sh")
        assert "1 copied" in run(tmp_path / "copy.sh").stdout and files_in(tmp_path / "nas") == {"a": b"a"}
        tags = subprocess.run(["xattr", "-p", "com.example.tag", str(tmp_path / "nas/a")], capture_output=True, text=True).stdout
        assert tags.strip() == "blue"
    finally:
        os.chflags(tmp_path / "usb/a", 0)


@pytest.mark.parametrize("seed", range(25))
def test_after_the_script_the_folder_can_go(db, tmp_path, seed):
    """The key promise: whatever happens before the script is run, it changes no file, and if the check says so after that,
    the folder can be deleted without losing any content."""
    rng = random.Random(seed)
    names, texts = ["a", "b", "c d", "x/a", "x/y/b", "x/y/é"], [f"content {number}" for number in range(9)]
    for root in ("one", "two"):
        for name in names:
            if rng.random() < 0.7:
                write_files(tmp_path / root, {name: rng.choice(texts)})
        write_files(tmp_path / root, {"always": root})
        scan_tree(db, tmp_path / root, root)
    folder, target = rng.choice(["", "x"]), tmp_path / "two" / rng.choice(["", "x", "new"])
    target.mkdir(parents=True, exist_ok=True)
    try:
        made = plan(db, f"one:{folder}", target)
    except HashtrailError:  # no files there
        return
    for _ in range(rng.choice([0, 0, 2, 5])):  # some time passes
        place = tmp_path / rng.choice(["one", "two"]) / rng.choice(names)
        if rng.random() < 0.3 and place.exists():
            place.unlink()
        else:
            write_files(place.parent, {place.name: rng.choice(texts)})
            set_mtime(place, FIXED_MTIME + 1 + rng.randrange(9))  # without a new time, only a verify would notice it
    before = files_in(tmp_path / "one") | {f"two/{path}": content for path, content in files_in(tmp_path / "two").items()}
    if made.files:
        save_script(made, tmp_path / "copy.sh")
        for _ in range(2):
            assert run(tmp_path / "copy.sh", shell=rng.choice(SHELLS)).returncode == 0
    after = files_in(tmp_path / "one") | {f"two/{path}": content for path, content in files_in(tmp_path / "two").items()}
    assert after.items() >= before.items()
    for root in ("one", "two"):
        scan_tree(db, tmp_path / root, root, allow_mass_removal=True)
    top = tmp_path / "one" / folder
    if top.exists() and files_in(top) and check_coverage(db, require_root(db, "one"), folder).is_covered:
        contents = set(files_in(tmp_path / "one").values()) | set(files_in(tmp_path / "two").values())
        shutil.rmtree(top)
        assert set(files_in(tmp_path / "one").values() if top.parent.exists() and (tmp_path / "one").exists() else ()) | set(files_in(tmp_path / "two").values()) == contents


@pytest.mark.parametrize("seed", range(25))
def test_copying_really_helps(db, tmp_path, seed):
    """If nothing changes in the meantime, the folder can go after the script and a scan, whatever is in the other folder."""
    rng = random.Random(seed)
    names = ["old/a", "old/old/b", "x/a", "x/y/b", "x/y/c.txt", "b", "y"]
    write_files(tmp_path / "usb", {f"old/{name}": f"content {rng.randrange(9)}" for name in rng.sample(names, 5)})
    write_files(tmp_path / "nas", {"always": "?"})
    target = tmp_path / rng.choice(["usb", "nas", "nas"])
    for name in rng.sample(["old", "old/old", "x", "x/y", "a", "b", "y"], 4):
        place = target / name
        if place.exists() or place.is_symlink() or place.parent.is_symlink() or not place.parent.is_dir() or target / "old" in place.parents:
            continue
        kind = rng.choice(["link", "dead link", "file", "folder"])
        if kind == "folder":
            write_files(place, {"b": "content 1"})
        elif kind == "file":
            write_files(target, {name: "content 2"})
        else:
            place.symlink_to(tmp_path / "usb/old" / (name if kind == "link" else "nowhere"))
    for root in ("usb", "nas"):
        scan_tree(db, tmp_path / root, root)
    made = plan(db, "usb:old", target)
    if made.files:
        save_script(made, tmp_path / "copy.sh")
        result = run(tmp_path / "copy.sh", shell=rng.choice(SHELLS))
        assert result.returncode == 0 and ", 0 not copied" in result.stdout, result.stdout
        scan_tree(db, target, target.name)
    report = check_coverage(db, require_root(db, "usb"), "old")
    assert report.is_covered, (report.verdict, report.remarks, pairs(made))


def test_advice_to_eject_the_disk_with_the_copies(db, tmp_path, monkeypatch):
    """What was written a moment ago is still in the memory. So neither the script nor the next scan notice if the disk has not stored it well."""
    scan(db, tmp_path, usb={"old/a": "a"}, nas={"b": "b"})
    kinds = {"system": True, "network": False}
    monkeypatch.setattr(copy_script, "is_on_system_disk", lambda folder: kinds["system"])
    monkeypatch.setattr(copy_script, "is_on_network_disk", lambda folder: kinds["network"])
    plan = plan_copying(db, require_root(db, "usb"), "old", tmp_path / "nas")
    assert what_next(plan).startswith("Now scan nas, and then check once more")
    kinds.update(system=False)
    assert what_next(plan).startswith("If the disk with the copies can be ejected, eject it now, and connect it again: then the next scan reads what is really on it. Now scan nas")
    kinds.update(network=True)
    assert what_next(plan).startswith("Now scan nas")


def test_rescue_command(tmp_path):
    def call(*arguments, exit_code=0):
        result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), *arguments])
        assert result.exit_code == exit_code, result.output
        return result.stdout

    for name, files in {"usb": {"old/a": "a", "old/b": "b"}, "nas": {"Photos/a": "a"}}.items():
        write_files(tmp_path / name, files)
        call("scan", str(tmp_path / name))
    assert "hashtrail rescue usb:old OTHER_FOLDER" in call("covered", "usb:old", exit_code=1)
    answer = call("rescue", "usb:old", str(tmp_path / "nas"))
    assert "1 file (1 B) of usb:old has to be copied" in answer and "-o copy.sh" in answer
    [listed] = json.loads(call("rescue", "usb:old", "nas:Photos", "-f", "json"))  # the folder can be one in the catalog
    assert listed["location"] == "usb:old/b" and listed["copy"].endswith("nas/Photos/b")
    assert "Now scan nas" in call("rescue", "usb:old", "nas", "-o", str(tmp_path / "copy.sh"))
    assert "hashtrail scan nas && hashtrail covered usb:old" in run(tmp_path / "copy.sh").stdout
    call("scan", "nas")
    call("covered", "usb:old")
    assert "Nothing has to be copied" in call("rescue", "usb:old", "nas")
    with closing(open_catalog(tmp_path / "catalog.db")) as db:  # a root on another machine, whose path also exists here
        (tmp_path / "server").mkdir()
        create_root(db, "server", tmp_path / "server", "ssh://nas")
    for target, problem in (("/missing", "is not a folder"), ("", "is empty"), ("server:", "server:/ is on another machine")):
        with pytest.raises(HashtrailError, match=problem):
            CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), "rescue", "usb:old", target], catch_exceptions=False)
