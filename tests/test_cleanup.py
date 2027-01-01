"""Tests of cleaning up: which files could go, and what the script does that hashtrail writes for them.

The script is really run here, with invented files. Instead of the Trash of the system, it finds a stand-in.
(The window's part is in test_cleanup_page.py.)
"""

import json
import os
import random
import shlex
import shutil
import signal
import subprocess
from collections import Counter
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hashtrail.analysis import cleanup
from hashtrail.analysis.backup_checks import find_lost_contents
from hashtrail.analysis.cleanup import CleanupPlan, plan_cleanup, why_needed_there
from hashtrail.analysis.locations import Location
from hashtrail.catalog.roots import relocate_root, require_root
from hashtrail.cleanup_script import save_script
from hashtrail.cli import app
from hashtrail.errors import HashtrailError
from hashtrail.importing.manifest import import_manifests
from hashtrail.scan.results import ScanCancelled

from helpers import (
    SHELLS,
    copy_folder,
    interrupt_question,
    listen_to_signals,
    move_to_cloud,
    replace_by_link,
    scan_tree,
    sha256,
    simulate_cloud,
    two_ways_to_write,
    unplug,
    write_files,
)

needs_a_mac = pytest.mark.skipif(not hasattr(os, "chflags"), reason="only on a Mac")
needs_locked_files = pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")


def scan(db, tmp_path: Path, **roots: dict[str, str]) -> None:
    """Create these roots, with files, and scan them."""
    for name, files in roots.items():
        write_files(tmp_path / name, files)
        scan_tree(db, tmp_path / name, name)


def plan(db, folder: str, keep: str | None = None, **options) -> CleanupPlan:
    """For folders written as ROOT:PATH."""

    def place(text):
        name, _, path = text.partition(":")
        return require_root(db, name), path

    return plan_cleanup(db, *place(folder), [place(text) for text in (keep or "").split()], **options)


def pairs(made: CleanupPlan) -> dict[str, str]:
    return {file.file.label: file.stays.label for file in made.files}


def reasons(made: CleanupPlan) -> dict[str, str]:
    return {file.location.label: file.note for file in made.left_alone}


# --- which files could go ------------------------------------------------------------------


def test_files_with_a_copy_elsewhere_could_go(db, tmp_path):
    scan(db, tmp_path, usb={"old/a.jpg": "aaa", "old/sub/b.jpg": "b", "old/only here.jpg": "x", "new/b.jpg": "b"}, nas={"a.jpg": "aaa"})
    made = plan(db, "usb:old")
    assert pairs(made) == {"usb:old/a.jpg": "nas:a.jpg", "usb:old/sub/b.jpg": "usb:new/b.jpg"}
    assert (made.file_count, made.total_bytes) == (3, 4)
    assert made.verdict == "2 of the 3 files in usb:old could go (4 B). A copy of each stays, and was seen on the disk just now."
    assert made.remarks == ["1 file has no copy where one is needed, or is too small."]
    assert made.files[0].file_on_disk == (tmp_path / "usb/old/a.jpg").resolve()


def test_copy_has_to_be_in_the_folder_that_was_named(db, tmp_path):
    scan(db, tmp_path, usb={"old/a.jpg": "a", "old/b.jpg": "b", "new/b.jpg": "b"}, nas={"Photos/a.jpg": "a", "other/b.jpg": "b"})
    assert pairs(plan(db, "usb:old", keep="nas:Photos")) == {"usb:old/a.jpg": "nas:Photos/a.jpg"}
    assert pairs(plan(db, "usb:old", keep="nas:Photos usb:new")).keys() == {"usb:old/a.jpg", "usb:old/b.jpg"}


def test_folders_in_each_other(db, tmp_path):
    scan(db, tmp_path, usb={"a.jpg": "a", "Photos/a.jpg": "a", "Photos/b.jpg": "b", "Photos/to sort/b.jpg": "b", "Photos/to sort/a.jpg": "a"})
    # The whole disk is cleaned up, but one folder in it stays as it is.
    made = plan(db, "usb:", keep="usb:Photos")
    assert pairs(made) == {"usb:a.jpg": "usb:Photos/a.jpg"} and made.file_count == 1
    # Or the other way round: a folder is cleaned up, and what is around it stays.
    made = plan(db, "usb:Photos/to sort", keep="usb:Photos")
    assert pairs(made) == {"usb:Photos/to sort/a.jpg": "usb:Photos/a.jpg", "usb:Photos/to sort/b.jpg": "usb:Photos/b.jpg"}
    with pytest.raises(HashtrailError, match="can't be cleaned up and stay as it is at the same time"):
        plan(db, "usb:Photos", keep="usb:Photos")


def test_copies_that_are_all_in_the_folder_itself(db, tmp_path):
    scan(db, tmp_path, laptop={"a.jpg": "a", "a (1).jpg": "a", "sub/a.jpg": "a", "b.jpg": "b", "c.jpg": "c", "z/c.jpg": "c"}, nas={"c.jpg": "c"})
    made = plan(db, "laptop:")
    assert pairs(made) == {"laptop:c.jpg": "nas:c.jpg", "laptop:z/c.jpg": "nas:c.jpg"}
    assert made.only_inside_count == 3 and "3 files have copies, but only in this folder itself" in made.remarks[0]
    made = plan(db, "laptop:", also_inside=True)
    assert pairs(made) == {
        "laptop:a (1).jpg": "laptop:a.jpg",
        "laptop:sub/a.jpg": "laptop:a.jpg",
        "laptop:c.jpg": "nas:c.jpg",  # there is a copy elsewhere, so both can go
        "laptop:z/c.jpg": "nas:c.jpg",
    }
    assert made.staying_count == 1 and made.remarks == ["1 file has no copy where one is needed, or is too small."]


def test_small_and_empty_files_are_left_alone(db, tmp_path):
    files = {"small.txt": "s", "big.txt": "b" * 2000, "__init__.py": ""}
    scan(db, tmp_path, usb=files, nas=files)
    assert pairs(plan(db, "usb:")).keys() == {"usb:small.txt", "usb:big.txt"}
    assert pairs(plan(db, "usb:", min_size=1000)).keys() == {"usb:big.txt"}
    assert pairs(plan(db, "usb:", min_size=0)).keys() == {"usb:small.txt", "usb:big.txt"}


def test_files_are_looked_at_right_now(db, tmp_path):
    names = ["changed.jpg", "gone.jpg", "copy changed.jpg", "copy gone.jpg", "copy replaced.jpg", "fine.jpg"]
    scan(db, tmp_path, usb={name: name for name in names}, nas={name: name for name in names})
    write_files(tmp_path, {"usb/changed.jpg": "something else", "nas/copy changed.jpg": "something else"})
    (tmp_path / "usb/gone.jpg").unlink()
    (tmp_path / "nas/copy gone.jpg").unlink()
    write_files(tmp_path / "nas", {"new": "COPY REPLACED.JPG"})  # the same size and time
    (tmp_path / "nas/new").rename(tmp_path / "nas/copy replaced.jpg")
    made = plan(db, "usb:")
    assert pairs(made) == {"usb:fine.jpg": "nas:fine.jpg"}
    assert reasons(made) == {
        "usb:changed.jpg": "it is gone or has changed since the last scan",
        "usb:gone.jpg": "it is gone or has changed since the last scan",
        **{
            f"usb:copy {what}.jpg": f"the copy nas:copy {what}.jpg doesn't count: it is gone or has changed since the last scan"
            for what in ("changed", "gone", "replaced")
        },
    }
    assert made.remarks[0].startswith("5 files are left alone, although there is a copy, e.g. usb:changed.jpg: it is gone")


def test_disks_that_cannot_be_looked_at(db, tmp_path):
    files = {"a.jpg": "a"}
    scan(db, tmp_path, laptop=files, over_ssh=files, **{"disks/usb": files})
    db.execute("UPDATE root SET name = 'usb' WHERE name = 'disks/usb'")
    relocate_root(db, require_root(db, "over_ssh"), Path("/volume1/x"), "ssh://nas")
    (tmp_path / "old.sha256").write_text(f"{sha256('a').hex()}  a.jpg\n")
    import_manifests(db, "imported", [tmp_path / "old.sha256"], ".")
    assert pairs(plan(db, "laptop:")) == {"laptop:a.jpg": "usb:a.jpg"}
    unplug(tmp_path / "disks/usb")
    made = plan(db, "laptop:")
    assert made.files == () and reasons(made)["laptop:a.jpg"]
    assert "Copies in over_ssh, usb don't count, because they can't be looked at right now." in made.remarks
    assert made.verdict == "There is nothing to clean up in laptop:/."
    for folder, reason in {"usb:": "Is its disk connected", "over_ssh:": "on another machine", "imported:": "imported lists"}.items():
        with pytest.raises(HashtrailError, match=reason):
            plan(db, folder)
        with pytest.raises(HashtrailError, match=reason):
            plan(db, "laptop:", keep=folder)


def test_hard_links_and_other_ways_to_the_same_file_are_no_copies(db, tmp_path):
    write_files(tmp_path / "pool", {"old/a.jpg": "a", "old/b.jpg": "b", "new/x": "x"})
    os.link(tmp_path / "pool/old/a.jpg", tmp_path / "pool/new/a.jpg")
    scan_tree(db, tmp_path / "pool", "pool")
    # A root whose folder is a link into the other one by now: the same file, not a copy.
    write_files(tmp_path / "photos", {"b.jpg": "b"})
    scan_tree(db, tmp_path / "photos", "photos")
    shutil.rmtree(tmp_path / "photos")
    (tmp_path / "photos").symlink_to(tmp_path / "pool/old")
    made = plan(db, "pool:old", also_inside=True)
    assert made.files == ()
    assert reasons(made)["pool:old/a.jpg"] == "it is the same file as pool:new/a.jpg, not a copy"
    assert "photos:b.jpg" in reasons(made)["pool:old/b.jpg"]


def test_hard_links_in_the_folder_itself(db, tmp_path):
    write_files(tmp_path / "pool", {"a.jpg": "a", "copy.jpg": "a"})
    os.link(tmp_path / "pool/a.jpg", tmp_path / "pool/second name.jpg")
    scan_tree(db, tmp_path / "pool", "pool")
    made = plan(db, "pool:", also_inside=True)
    assert pairs(made) == {"pool:copy.jpg": "pool:a.jpg"}
    assert reasons(made) == {"pool:second name.jpg": "it is the same file as pool:a.jpg, not a copy"}


def test_same_share_that_is_mounted_twice(db, tmp_path, monkeypatch):
    # The system gives the two places different numbers, but the file has the same one.
    scan(db, tmp_path, one={"a.jpg": "a", "b.jpg": "b"}, two={"a.jpg": "a", "b.jpg": "b"})
    real_lstat = os.lstat

    class Details:
        def __init__(self, path, details):
            self._details = details
            self.st_dev = 1 if "/one/" in str(path) else 2
            self.st_ino = 7 if str(path).endswith("a.jpg") else details.st_ino

        def __getattr__(self, name):
            return getattr(self._details, name)

    monkeypatch.setattr("hashtrail.analysis.disk_check.details_of", lambda place: Details(place, real_lstat(place)))
    monkeypatch.setattr("hashtrail.analysis.disk_check.InodeCheck.was_replaced", lambda *arguments: False)
    made = plan(db, "one:")
    assert pairs(made) == {"one:b.jpg": "two:b.jpg"} and "the same file as two:a.jpg" in reasons(made)["one:a.jpg"]


@needs_locked_files
def test_copy_that_the_last_scan_could_not_read_does_not_count(db, tmp_path):
    scan(db, tmp_path, usb={"a.jpg": "a"}, nas={"a.jpg": "a"})
    (tmp_path / "nas/a.jpg").chmod(0)
    scan_tree(db, tmp_path / "nas", "nas", verify=True)
    assert "the last scan could not read it" in reasons(plan(db, "usb:"))["usb:a.jpg"]


@needs_a_mac
def test_files_that_are_only_in_the_cloud_do_not_count(db, tmp_path, monkeypatch):
    simulate_cloud(monkeypatch)
    scan(db, tmp_path, usb={"a.jpg": "a"}, drive={"a.jpg": "a"})
    move_to_cloud(tmp_path / "drive/a.jpg")
    assert "it is only in the cloud" in reasons(plan(db, "usb:"))["usb:a.jpg"]


def test_files_that_are_needed_where_they_are(db, tmp_path):
    needed = [
        "Old.app/Contents/icon.png",
        "Pictures/Photos Library.photoslibrary/originals/1/a.heic",
        "Pictures/OLD.PhotosLibrary/b.heic",
        "website/node_modules/x/index.js",
        "project/.git/objects/ab/cd",
        ".config/x.json",
        "sub/.hidden",
        "Talk.key/Data/image.png",
        "Windows 11.vmwarevm/disk-s001.vmdk",
        "Lightroom Catalog.lrcat-data/x.data",
        "iPhoto Library/Masters/c.jpg",
        "hashtrail.backups/2026-01-31-154933/hashtrail.log.jsonl",
        "NAS/hashtrail.backups-2/2026-01-31-154933/catalog.db",
    ]
    fine = ["Photos.old/a.jpg", "v1.0/a.txt", "www.example.com/index.html", "app/readme.txt", "x.app.txt", "hashtrail.backups.txt"]
    files = {path: f"content of {path}" for path in (*needed, *fine)}
    write_files(tmp_path, {f"usb/{path}": content for path, content in files.items()} | {f"nas/{n}.x": c for n, c in enumerate(files.values())})
    for name in ("usb", "nas"):
        scan_tree(db, tmp_path / name, name)
    made = plan(db, "usb:")
    assert {label.removeprefix("usb:") for label in pairs(made)} == set(fine)
    assert {label.removeprefix("usb:") for label in reasons(made)} == set(needed)
    assert reasons(made)["usb:Old.app/Contents/icon.png"] == "it is a part of Old.app"
    # They don't count as the copy that stays either: with the next update, the app may not have this picture anymore.
    assert {label.removeprefix("usb:") for label in pairs(plan(db, "nas:", keep="usb:")).values()} == set(fine)


@pytest.mark.parametrize("is_noticed_at_once", [True, False])
def test_two_copies_do_not_vouch_for_each_other_through_a_link(db, tmp_path, monkeypatch, is_noticed_at_once):
    """A folder was moved into the one that is cleaned up, and a link was left in its old place. "a" could go because "b" stays, and
    "b" because "a" stays. The script would notice it, but somebody can also delete the files in the list."""
    if not is_noticed_at_once:  # that the two roots overlap: even then, the last copy is never in the list
        monkeypatch.setattr(cleanup, "find_lookalike_roots", lambda db, root: [])
    scan(db, tmp_path, old={"a": "same", "b": "same", **{f"{number}": f"deleted since {number}" for number in range(5)}}, usb={"c": "c"})
    for number in range(5):
        (tmp_path / "old" / str(number)).unlink()
    (tmp_path / "old").rename(tmp_path / "usb/old")
    (tmp_path / "old").symlink_to(tmp_path / "usb/old")
    scan_tree(db, tmp_path / "usb", "usb")
    made = plan(db, "usb:")
    assert made.files == () and set(reasons(made)) == {"usb:old/a", "usb:old/b"}
    reason = "old looks like the same folder" if is_noticed_at_once else "the copy old:b is in this folder itself"
    assert reasons(made)["usb:old/a"] == f"{reason}, reached in another way"
    assert len(plan(db, "usb:", also_inside=True).files) == is_noticed_at_once  # one of them can go, because the other one stays


def test_files_that_must_all_stay_are_not_offered_again(db, tmp_path):
    """The user has asked for copies in the folder itself. If none of them can go, "You can clean them up, too" makes no sense."""
    scan(db, tmp_path, usb={"Old.app/a.png": "a", "Old.app/b.png": "a", "x/c": "c", "y/c": "c"})
    assert [remark for remark in plan(db, "usb:").remarks if "You can clean them up, too" in remark][0].startswith("4 files have copies")
    made = plan(db, "usb:", also_inside=True)
    assert len(made.files) == 1 and not any("You can clean them up, too" in remark for remark in made.remarks)
    assert reasons(made) == dict.fromkeys(["usb:Old.app/a.png", "usb:Old.app/b.png"], "it is a part of Old.app")


def test_recycle_bins_are_no_place_for_the_copy_that_stays(db, tmp_path):
    write_files(tmp_path, {"usb/a.jpg": "a", "nas/@Recycle/a.jpg": "a"})
    scan_tree(db, tmp_path / "usb", "usb")
    scan_tree(db, tmp_path / "nas", "nas", use_default_excludes=False)  # so that it is in the catalog at all
    assert "it is in a recycle bin" in reasons(plan(db, "usb:"))["usb:a.jpg"]


def test_places_of_the_system(monkeypatch):
    monkeypatch.setattr(cleanup, "USER_LIBRARY", Path("/Users/me/Library"))
    monkeypatch.setattr(cleanup, "CLOUD_FOLDERS", (Path("/Users/me/Library/Mobile Documents"),))

    def is_needed(root: str, path: str) -> bool:
        return bool(why_needed_there(Location("root", Path(root), path)))

    assert is_needed("/Users/me", "Library/Fonts/x.ttf") and is_needed("/Library", "Fonts/x.ttf") and is_needed("/", "usr/lib/x")
    assert not is_needed("/Users/me", "Library/Mobile Documents/com~apple~CloudDocs/a.pdf")
    assert not is_needed("/Users/me", "Documents/Library/a.pdf") and not is_needed("/Volumes/usb", "Library/a.pdf")
    assert not is_needed("/Users/me/.photos", "a.jpg")  # whoever scans a hidden folder knows what is in it


def test_names_that_do_not_fit_on_one_line(db, tmp_path):
    names = ["a\nb.jpg", "c\rd.jpg", "fine.jpg"]
    scan(db, tmp_path, usb={name: name for name in names}, nas={f"{number}.jpg": name for number, name in enumerate(names)})
    assert pairs(plan(db, "usb:")).keys() == {"usb:fine.jpg"}
    assert len(pairs(plan(db, "nas:"))) == 1


def test_folder_without_files(db, tmp_path):
    scan(db, tmp_path, usb={"a.jpg": "a"})
    for folder in ("usb:typo", "usb:a.jpg/x"):
        with pytest.raises(HashtrailError, match="The catalog has no files in"):
            plan(db, folder)


def test_search_can_be_stopped(db, tmp_path):
    scan(db, tmp_path, usb={"a.jpg": "a"}, nas={"a.jpg": "a"})
    with pytest.raises(ScanCancelled):
        plan(db, "usb:", should_stop=lambda: True)


@pytest.mark.parametrize("also_inside", [False, True])
def test_disk_is_asked_about_each_file_only_once(db, tmp_path, monkeypatch, also_inside):
    """On a network disk, each question takes some milliseconds, and there can be a hundred thousand files."""
    files, copies = ({f"{folder}{number}.jpg": f"text {number}" for number in range(5)} for folder in ("", "copies/"))
    scan(db, tmp_path, **({"usb": files | copies} if also_inside else {"usb": files, "nas": copies}))
    asked, lstat = Counter(), os.lstat
    monkeypatch.setattr(os, "lstat", lambda path, **options: asked.update([str(path)]) or lstat(path, **options))
    assert len(plan(db, "usb:", also_inside=also_inside).files) == len(files)
    assert [count for path, count in asked.items() if path.endswith(".jpg")] == [1] * 2 * len(files)


def test_files_that_the_user_wants_to_keep(db, tmp_path):
    scan(db, tmp_path, usb={"a.jpg": "a", "b.jpg": "b"}, nas={"a.jpg": "a", "b.jpg": "b"})
    made = plan(db, "usb:")
    changed = made.without([made.files[0]])
    assert pairs(changed).keys() == {"usb:b.jpg"} and reasons(changed) == {"usb:a.jpg": "you want to keep it"}


# --- the script ----------------------------------------------------------------------------


class Script:
    """Runs a script as the user would, but with a stand-in for the Trash."""

    def __init__(self, tmp_path: Path):
        self.file = tmp_path / "cleanup.sh"
        self.trash = tmp_path / "the trash"
        self.trash.mkdir()
        self._programs = tmp_path / "programs"
        self.set_trash(f'mv "$1" {shlex.quote(str(self.trash))}/"$(ls {shlex.quote(str(self.trash))} | wc -l)"')

    def set_trash(self, command: str) -> None:
        write_files(self._programs, {"trash": f"#!/bin/sh\n{command}\n"})
        (self._programs / "trash").chmod(0o755)

    def run(self, *arguments: str, answer: str = "y\n", shell: str = "/bin/sh", path: str | None = None) -> subprocess.CompletedProcess:
        environment = {"PATH": path or f"{self._programs}:/usr/bin:/bin"}
        assert path is None or not (Path(path) / "trash").exists(), "no test may use the real Trash"
        result = subprocess.run(
            [*shell.split(), str(self.file), *arguments],
            input=answer.encode(),
            env=environment,
            capture_output=True,
            check=False,
            timeout=60,
            preexec_fn=listen_to_signals,
        )
        result.stdout, result.stderr = result.stdout.decode(errors="replace"), result.stderr.decode(errors="replace")
        return result

    def trashed(self) -> set[bytes]:
        return {file.read_bytes() for file in self.trash.iterdir()}


@pytest.fixture
def script(tmp_path) -> Script:
    return Script(tmp_path)


def files_in(folder: Path) -> set[str]:
    return {path.relative_to(folder).as_posix() for path in folder.rglob("*") if path.is_file()}


ODD_NAMES = [
    "it's.jpg", "$(touch pwned).jpg", "`touch pwned`.jpg", "'; touch pwned; '.jpg", "-rf.jpg", "Übung 日本.jpg", "back\\slash.jpg",
    '"quoted".jpg', "*.jpg", "?.jpg", " space first", "space last ", "a;b&c|d>e<f.jpg", "#hash", "!!", "%s%n", "~",
]  # fmt: skip


@pytest.mark.parametrize("shell", SHELLS)
def test_script_in_every_shell_with_odd_names(db, tmp_path, script, shell):
    folder = "old $(touch pwned) 'x'"
    odd = {name: f"content of {name}" for name in ODD_NAMES}
    scan(db, tmp_path, usb={f"{folder}/{name}": text for name, text in odd.items()} | {f"{folder}/only here": "x"}, nas=odd)
    save_script(plan(db, f"usb:{folder}"), script.file)
    assert "Nothing was changed." in script.run(answer="n\n", shell=shell).stdout
    assert "Nothing was changed." in script.run(answer="", shell=shell).stdout  # nobody is there to answer
    assert f"{len(odd)} could go, 0 would be left alone" in script.run("--check", shell=shell).stdout
    assert len(files_in(tmp_path / "usb")) == len(odd) + 1
    result = script.run(shell=shell)
    assert (result.returncode, result.stderr) == (0, "") and f"{len(odd)} moved to the Trash, 0 left alone." in result.stdout
    assert files_in(tmp_path / "usb") == {f"{folder}/only here"} and files_in(tmp_path / "nas") == set(odd)
    assert script.trashed() == {text.encode() for text in odd.values()}
    assert not list(tmp_path.rglob("pwned")) and not Path("pwned").exists()
    assert f"0 moved to the Trash, {len(odd)} left alone." in script.run(shell=shell).stdout  # once more


def test_script_can_be_read_and_changed(db, tmp_path, script):
    scan(db, tmp_path, usb={"a.jpg": "a", "b.jpg": "b"}, nas={"a.jpg": "a", "b.jpg": "b"})
    save_script(plan(db, "usb:"), script.file)
    text = script.file.read_text()
    a, b, end = text.splitlines()[-3:]
    usb, nas = (tmp_path / "usb").resolve(), (tmp_path / "nas").resolve()
    assert (a, b, end) == (f"remove '{usb}/a.jpg' '{nas}/a.jpg'", f"remove '{usb}/b.jpg' '{nas}/b.jpg'", "finish")
    assert "hashtrail itself never deletes anything" in text and "2 files (2 B)" in text and os.access(script.file, os.X_OK)
    script.file.write_text(text.replace(f"{a}\n", ""))
    script.run()
    assert files_in(tmp_path / "usb") == {"a.jpg"}


@pytest.mark.parametrize("how", ["", "--delete"])
def test_script_compares_the_files_itself(db, tmp_path, script, how):
    """Anything can have happened since it was written. And size and time can be the same, although the content isn't."""
    names = ["same.jpg", "changed.jpg", "copy changed.jpg", "copy gone.jpg", "gone.jpg", "copy is a link.jpg", "is a link.jpg", "damaged.jpg"]
    names += ["copy is elsewhere.jpg", "is elsewhere.jpg"]
    scan(db, tmp_path, usb={name: name for name in names}, nas={name: name for name in names})
    save_script(plan(db, "usb:"), script.file)
    usb, nas = tmp_path / "usb", tmp_path / "nas"
    write_files(tmp_path, {"usb/changed.jpg": "edited", "nas/copy changed.jpg": "edited", "nas/damaged.jpg": "damageX.jpg"})
    (nas / "copy gone.jpg").unlink()
    (usb / "gone.jpg").unlink()
    (nas / "copy is a link.jpg").unlink()
    (nas / "copy is a link.jpg").symlink_to(usb / "copy is a link.jpg")
    (usb / "is a link.jpg").unlink()
    (usb / "is a link.jpg").symlink_to(nas / "is a link.jpg")
    replace_by_link(nas / "copy is elsewhere.jpg", tmp_path / "other disk/1")
    replace_by_link(usb / "is elsewhere.jpg", tmp_path / "other disk/2")
    before = files_in(usb)
    result = script.run(*filter(None, [how]))
    assert files_in(usb) == before - {"same.jpg"} and result.returncode == 0
    assert "1 deleted, 9 left alone" in result.stdout if how else "1 moved to the Trash, 9 left alone" in result.stdout
    assert (nas / "same.jpg").read_text() == "same.jpg"
    assert "/gone.jpg: LEFT ALONE. It isn't there anymore.\n" in result.stdout
    assert "/copy gone.jpg: LEFT ALONE. The copy isn't there: " in result.stdout


def test_two_scripts_that_clean_up_in_both_directions(db, tmp_path):
    """"Never delete both folders of a pair!" Here, nobody has to remember that."""
    files = {f"{number}.jpg": str(number) for number in range(5)}
    scan(db, tmp_path, a=files, b=files)
    first, second = Script(tmp_path), None
    save_script(plan(db, "a:"), first.file)
    save_script(plan(db, "b:"), tmp_path / "other.sh")
    first.run("--delete")
    first.file = second = tmp_path / "other.sh"
    assert second.exists() and "0 deleted, 5 left alone" in first.run("--delete").stdout
    assert files_in(tmp_path / "a") == set() and files_in(tmp_path / "b") == set(files)


def test_deleting_for_good_is_said_clearly_and_has_to_be_wanted(db, tmp_path, script):
    scan(db, tmp_path, usb={"a.jpg": "a"}, nas={"a.jpg": "a"})
    save_script(plan(db, "usb:"), script.file)
    assert "This deletes 1 file (1 B) FOR GOOD." in script.run("--delete", answer="\n").stdout
    assert "Usage: sh " in script.run("--force").stderr and script.run("--force").returncode == 2
    assert files_in(tmp_path / "usb") == {"a.jpg"}
    assert "/a.jpg: deleted\n" in script.run("--delete", answer="yes\n").stdout and files_in(tmp_path / "usb") == set()
    assert script.trashed() == set()


@pytest.mark.parametrize("is_asked", [False, True])  # because the disk has no Trash
@pytest.mark.parametrize("is_remembered", [False, True])
def test_same_file_reached_in_two_ways_is_not_deleted(db, tmp_path, script, is_remembered, is_asked):
    """If a share is connected twice and doesn't tell the numbers of its files, only this shows that they are one file.

    Two such ways can't be made here. So the copy is one that gets another name together with the file. The computer can
    remember its former name for a while: then the copy still seems to be there, and to be the same.
    """
    scan(db, tmp_path, usb={"a.jpg": "a", "b.jpg": "b"}, nas={"a.jpg": "a", "b.jpg": "b"})
    save_script(plan(db, "usb:"), script.file)
    usb, nas = tmp_path / "usb", tmp_path / "nas"
    copy, renamed = f"{nas}/a.jpg", f"{nas}/a.jpg.hashtrail-delete"
    there, back = (f"/bin/cp {copy} {renamed}", f"/bin/rm {renamed}") if is_remembered else (f"/bin/mv {copy} {renamed}", f"/bin/mv {renamed} {copy}")
    write_files(tmp_path / "programs", {"mv": f'#!/bin/sh\n/bin/mv "$@"\nshift # -n\ncase $1 in *a.jpg) {there} ;; *a.jpg.*) {back} ;; esac\n'})
    (tmp_path / "programs/mv").chmod(0o755)
    script.set_trash(NO_TRASH)
    result = script.run(answer="y\ndelete\n") if is_asked else script.run("--delete")
    assert "1 deleted, 1 left alone" in result.stdout and "is the same file" in result.stdout
    assert files_in(usb) == {"a.jpg"} and (usb / "a.jpg").read_text() == "a"


def test_script_stops_if_the_copy_disappears_too(db, tmp_path, script):
    """In the Trash, nothing is lost. But the script stops at once."""
    scan(db, tmp_path, usb={"a.jpg": "a", "b.jpg": "b"}, nas={"a.jpg": "a", "b.jpg": "b"})
    save_script(plan(db, "usb:"), script.file)
    usb, nas = tmp_path / "usb", tmp_path / "nas"
    script.set_trash(f'/bin/mv "$1" {shlex.quote(str(script.trash))}/; rm {shlex.quote(str(nas))}/a.jpg')
    result = script.run()
    assert result.returncode == 1 and "take the file back out of the Trash" in result.stdout and files_in(usb) == {"b.jpg"}


NO_TRASH = "echo '# Error: the volume does not have one'; exit 0"  # as on a network disk. The exit code can't be relied on


def disk_without_trash(db, tmp_path: Path, script: Script) -> dict[str, str]:
    """Three files that could go, on a disk without a Trash. The programs that compare files note what they do."""
    files = {"a.jpg": "a", "b.jpg": "b", "c.jpg": "c"}
    scan(db, tmp_path, usb=files, nas=files)
    save_script(plan(db, "usb:"), script.file)
    script.set_trash(NO_TRASH)
    write_files(tmp_path / "programs", {"cmp": f'#!/bin/sh\necho x >>{shlex.quote(str(tmp_path))}/compared\n/usr/bin/cmp "$@"\n'})
    (tmp_path / "programs/cmp").chmod(0o755)
    return files


@pytest.mark.parametrize("shell", SHELLS)
def test_disk_without_a_trash_is_noticed_at_the_first_file(db, tmp_path, script, shell):
    """Before, the script compared all files, which takes hours on a network disk, only to leave each of them alone. And after a
    double-click, nobody can add --delete."""
    files = disk_without_trash(db, tmp_path, script)
    for answer in ("y\n", "y\n\n", "y\ny\n", "y\nd\n", "y\nno\n"):  # only a whole "delete" deletes something
        (tmp_path / "compared").unlink(missing_ok=True)
        result = script.run(answer=answer, shell=shell)
        assert result.returncode == 1 and result.stdout.endswith("Nothing was changed.\n") and "FOR GOOD" in result.stdout
        assert "/a.jpg: " in result.stdout and "/b.jpg: " not in result.stdout and "the volume does not have one" in result.stdout
        assert (tmp_path / "compared").read_text() == "x\n"
        assert files_in(tmp_path / "usb") == files_in(tmp_path / "nas") == set(files)


@pytest.mark.parametrize("shell", SHELLS)
def test_disk_without_a_trash_where_the_user_wants_to_delete(db, tmp_path, script, shell):
    files = disk_without_trash(db, tmp_path, script)
    write_files(tmp_path, {"nas/b.jpg": "changed"})
    result = script.run(answer="y\ndelete\n", shell=shell)
    assert (result.returncode, result.stderr) == (0, "") and "2 deleted, 1 left alone." in result.stdout
    assert result.stdout.count("the volume does not have one") == 1  # it isn't tried, nor asked, again
    assert files_in(tmp_path / "usb") == {"b.jpg"} and files_in(tmp_path / "nas") == set(files)


def test_one_file_that_cannot_be_moved_to_the_trash(db, tmp_path, script):
    """E.g. because it is locked. The disk has a Trash, so the others go there, and nothing has to be deleted for good."""
    files = disk_without_trash(db, tmp_path, script)
    works = f'mv "$1" {shlex.quote(str(script.trash))}/'
    script.set_trash(f'case $1 in *a.jpg) exit 1 ;; *) {works} ;; esac')
    result = script.run(answer="y\nskip\n")
    assert result.returncode == 0 and "2 moved to the Trash, 1 left alone." in result.stdout
    assert files_in(tmp_path / "usb") == {"a.jpg"} and script.trashed() == {b"b", b"c"}
    # If it has worked before, there is no question at all.
    write_files(tmp_path / "usb", files)
    for file in script.trash.iterdir():
        file.unlink()
    script.set_trash(f'case $1 in *b.jpg) exit 1 ;; *) {works} ;; esac')
    result = script.run(answer="y\ndelete\n")
    assert "2 moved to the Trash, 1 left alone." in result.stdout and "FOR GOOD" not in result.stdout
    assert files_in(tmp_path / "usb") == {"b.jpg"} and script.trashed() == {b"a", b"c"}


def test_question_comes_again_while_nothing_has_worked(db, tmp_path, script):
    disk_without_trash(db, tmp_path, script)
    result = script.run(answer="y\nskip\ndelete\n")
    assert result.returncode == 0 and "2 deleted, 1 left alone." in result.stdout and files_in(tmp_path / "usb") == {"a.jpg"}


@pytest.mark.parametrize("how", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM])
def test_script_that_is_stopped_while_a_file_is_moved_to_the_trash_asks_nothing(db, tmp_path, script, how):
    """The file is still there then, but that doesn't mean that the disk has no Trash."""
    files = disk_without_trash(db, tmp_path, script)
    script.set_trash(f"kill -{how.value} $PPID")
    result = script.run(answer="y\ndelete\n")
    assert result.returncode == 130 and "FOR GOOD" not in result.stdout and files_in(tmp_path / "usb") == set(files)


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("question", ["Go on? [y/N] ", "or only press Enter: "])
@pytest.mark.parametrize("how", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM])
def test_ctrl_c_ends_the_script_at_once_while_it_asks(db, tmp_path, script, shell, question, how):
    """The sh of a Mac waited for Enter first, as if Ctrl-C did nothing. That isn't what you want to see at such a question."""
    files = disk_without_trash(db, tmp_path, script)
    answers = "y\n" if "Enter" in question else ""
    interrupt_question(script.file, shell, how, question, answers, path=f"{tmp_path}/programs:/usr/bin:/bin")
    assert files_in(tmp_path / "usb") == files_in(tmp_path / "nas") == set(files)


def test_system_without_a_program_for_the_trash(db, tmp_path, script):
    scan(db, tmp_path, usb={"a.jpg": "a"}, nas={"a.jpg": "a"})
    save_script(plan(db, "usb:"), script.file)
    (tmp_path / "few programs").mkdir()
    for name in ("sh", "cmp", "mv", "rm"):
        (tmp_path / "few programs" / name).symlink_to(shutil.which(name))
    result = script.run(path=str(tmp_path / "few programs"))
    assert result.returncode == 1 and "no command for the Trash" in result.stderr and "--delete" in result.stderr
    assert files_in(tmp_path / "usb") == {"a.jpg"}


def test_script_that_was_killed_in_the_middle_of_a_file_puts_it_back(db, tmp_path, script):
    scan(db, tmp_path, usb={"a.jpg": "a", "b.jpg": "b"}, nas={"a.jpg": "a", "b.jpg": "b"})
    save_script(plan(db, "usb:"), script.file)
    (tmp_path / "usb/a.jpg").rename(tmp_path / "usb/a.jpg.hashtrail-delete")
    assert "2 could go" in script.run("--check").stdout and files_in(tmp_path / "usb") == {"a.jpg", "b.jpg"}
    write_files(tmp_path, {"usb/a.jpg.hashtrail-delete": "somebody's own file"})
    assert "1 deleted, 1 left alone" in script.run("--delete").stdout
    assert files_in(tmp_path / "usb") == {"a.jpg", "a.jpg.hashtrail-delete"}


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("during", ["cmp", "mv", "rm"])
@pytest.mark.parametrize("how", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM])
def test_no_file_keeps_its_other_name_if_the_script_is_stopped(db, tmp_path, script, shell, during, how):
    """While a file is compared and deleted, it has another name. If somebody closes the Terminal right then, it gets its name back.

    The system tells that to the script, and also to the program that it has just started.
    """
    files = {"a.jpg": "a", "b.jpg": "b", "c.jpg": "c"}
    scan(db, tmp_path, usb=files, nas=files)
    save_script(plan(db, "usb:"), script.file)
    write_files(tmp_path / "programs", {during: f"#!/bin/sh\n/{'usr/' if during == 'cmp' else ''}bin/{during} \"$@\"\nkill -{how.value} $PPID $$\nsleep 5\n"})
    (tmp_path / "programs" / during).chmod(0o755)
    result = script.run("--delete", shell=shell)
    assert result.returncode == 130 and "Go on?" in result.stdout
    assert files_in(tmp_path / "usb") in (set(files), set(files) - {"a.jpg"})  # whole files, with their own names
    assert files_in(tmp_path / "nas") == set(files)


def test_file_that_somebody_saves_while_the_old_one_is_compared_is_not_replaced(db, tmp_path, script):
    """Comparing a big file takes a while. Meanwhile, it has another name, so a program can save a new one with the old name."""
    scan(db, tmp_path, usb={"a.txt": "old"}, nas={"a.txt": "old"})
    save_script(plan(db, "usb:"), script.file)
    usb, nas = tmp_path / "usb", tmp_path / "nas"
    write_files(tmp_path / "programs", {"cmp": f"#!/bin/sh\necho new >{usb}/a.txt\necho different >{nas}/a.txt\nexit 1\n"})
    (tmp_path / "programs/cmp").chmod(0o755)
    output = script.run("--delete").stdout
    assert "0 deleted, 1 left alone." in output and f"The old file still exists, but is now called:\n    {usb}/a.txt.hashtrail-delete\n" in output
    assert (usb / "a.txt").read_text() == "new\n" and (usb / "a.txt.hashtrail-delete").read_text() == "old"
    (tmp_path / "programs/cmp").unlink()
    (nas / "a.txt").write_text("old")
    assert "LEFT ALONE. It can't be deleted.\nThe old file still exists" in script.run("--delete").stdout  # it doesn't know which one is meant
    assert (usb / "a.txt").read_text() == "new\n" and (usb / "a.txt.hashtrail-delete").read_text() == "old"


@pytest.mark.parametrize("rm", ["exit 0", '/bin/rm "$@"; exit 1'])
def test_script_looks_whether_a_file_is_gone(db, tmp_path, script, rm):
    """What rm says about it doesn't count."""
    scan(db, tmp_path, usb={"a.txt": "a"}, nas={"a.txt": "a"})
    save_script(plan(db, "usb:"), script.file)
    write_files(tmp_path / "programs", {"rm": f"#!/bin/sh\n{rm}\n"})
    (tmp_path / "programs/rm").chmod(0o755)
    output = script.run("--delete").stdout
    gone = not files_in(tmp_path / "usb")
    assert ("1 deleted, 0 left alone." if gone else "0 deleted, 1 left alone.") in output
    assert gone or files_in(tmp_path / "usb") == {"a.txt"}


@pytest.mark.parametrize("how", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM])
def test_ctrl_c_stops_the_script_after_a_file(db, tmp_path, script, how):
    files = {f"{number}.jpg": str(number) for number in range(50)}
    scan(db, tmp_path, usb=files, nas=files)
    save_script(plan(db, "usb:"), script.file)
    script.set_trash(f'mv "$1" {shlex.quote(str(script.trash))}/; [ "$(ls {shlex.quote(str(script.trash))} | wc -l)" -lt 3 ] || kill -{how.value} $PPID')
    result = script.run()
    assert result.returncode == 130 and "3 moved to the Trash" in result.stdout
    assert len(files_in(tmp_path / "usb")) == 47 and files_in(tmp_path / "nas") == set(files)


def test_no_other_file_is_ever_replaced_by_a_script(db, tmp_path, script):
    scan(db, tmp_path, usb={"a.jpg": "a"}, nas={"a.jpg": "a"})
    made = plan(db, "usb:")
    write_files(tmp_path, {"cleanup.sh": "#!/bin/sh\necho my own script\n"})
    with pytest.raises(HashtrailError, match="isn't such a script of hashtrail, so it isn't replaced"):
        save_script(made, script.file)
    assert "my own" in script.file.read_text()
    script.file.unlink()
    save_script(made, script.file)
    save_script(made, script.file)  # its own ones are
    with pytest.raises(HashtrailError, match="can't be saved as .*No such file"):
        save_script(made, tmp_path / "missing/cleanup.sh")
    with pytest.raises(HashtrailError, match="So there is no script to save"):
        save_script(made.without(made.files), tmp_path / "new.sh")
    assert not list(tmp_path.glob("*.unfinished")) and not (tmp_path / "new.sh").exists()


def test_names_that_are_written_in_another_way_on_the_disk(db, tmp_path, script):
    from_finder, typed = two_ways_to_write("Übung.jpg")
    scan(db, tmp_path, usb={from_finder: "x"}, nas={typed: "x"})
    save_script(plan(db, "usb:"), script.file)
    assert "1 moved to the Trash" in script.run().stdout


# --- everything together, at random --------------------------------------------------------


def contents_of(folders: list[Path]) -> set[bytes]:
    return {path.read_bytes() for folder in folders for path in folder.rglob("*") if path.is_file() and not path.is_symlink()}


@pytest.mark.parametrize("seed", range(25))
def test_no_content_ever_gets_lost(db, tmp_path, script, seed):
    """The key promise: whatever is on the disks when the script is run, afterwards every content is still there.

    Also if files were changed, moved, swapped or deleted since it was written, or if there are several scripts.
    """
    rng = random.Random(seed)
    roots = [tmp_path / name for name in ("one", "two")]
    names = ["a", "b", "c d", "é", "x.app/f", ".h", "sub/a", "sub/b", "sub/sub/a", "'q'"]
    texts = [f"content {number}" for number in range(6)]

    def change_something() -> None:
        place = rng.choice(roots) / rng.choice(names)
        files = [path for root in roots for path in root.rglob("*") if path.is_file()]
        action = rng.choice(["write"] * 3 + ["delete", "move", "link", "swap", "same time"])
        place.parent.mkdir(parents=True, exist_ok=True)
        if action == "write" or not files:
            place.write_text(rng.choice(texts))
        elif action == "delete":
            rng.choice(files).unlink()
        elif action == "move":
            rng.choice(files).rename(place)
        elif action == "link" and not place.exists():
            os.link(rng.choice(files), place)
        elif action == "swap":
            one, other = rng.choice(files), rng.choice(files)
            content = one.read_bytes()
            one.write_bytes(other.read_bytes())
            other.write_bytes(content)
        elif action == "same time":  # another content, and nobody can see that from outside
            chosen = rng.choice(files)
            details = chosen.stat()
            chosen.write_text(rng.choice(texts))
            os.utime(chosen, ns=(details.st_mtime_ns, details.st_mtime_ns))

    for _ in range(25):
        change_something()
    for root in roots:
        root.mkdir(exist_ok=True)
        scan_tree(db, root, root.name)
    scripts = []
    for number in range(3):
        root = rng.choice(roots)
        folder = rng.choice(["", "", "sub"])
        keep = rng.choice([[], [], [(require_root(db, rng.choice(["one", "two"])), rng.choice(["", "sub", "sub/sub"]))]])
        try:
            made = plan_cleanup(db, require_root(db, root.name), folder, keep, also_inside=rng.random() < 0.5)
        except HashtrailError:  # no files there, or the same folder twice
            continue
        to_go, to_stay = {file.file_on_disk for file in made.files}, {file.stays_on_disk for file in made.files}
        assert not to_go & to_stay  # what stays never goes
        assert all(path.is_relative_to((root / folder).resolve()) for path in to_go)
        assert not any(path.is_relative_to(keep_root.path / path_there) and not (keep_root.name == root.name and folder.startswith(path_there))
                       for path in to_go for keep_root, path_there in keep)  # fmt: skip
        for file in made.files:
            assert file.file_on_disk.read_bytes() == file.stays_on_disk.read_bytes()
        if made.files:
            scripts.append(tmp_path / f"{number}.sh")
            save_script(made, scripts[-1])
    for _ in range(rng.choice([0, 0, 3, 10])):  # some time passes
        change_something()
    before = contents_of(roots)
    for file in scripts:
        script.file = file
        works = f'mv "$1" "$(mktemp -d {shlex.quote(str(script.trash))}/XXXXXX)"/'
        script.set_trash(rng.choice([works, works, NO_TRASH, f"case $1 in *[ab]) exit 1 ;; *) {works} ;; esac"]))
        answers = "".join(f"{rng.choice(['delete', 'delete', 'skip', 'skip', ''])}\n" for _ in range(3))
        result = script.run(*rng.choice([[], [], ["--delete"], ["--check"]]), answer=f"y\n{answers}", shell=rng.choice(SHELLS))
        is_stopped = result.stdout.endswith("Nothing was changed.\n") and "FOR GOOD" in result.stdout
        assert result.returncode == is_stopped, result.stdout + result.stderr
        assert contents_of(roots) == before
    assert not list(tmp_path.rglob("*.hashtrail-delete"))


@pytest.mark.parametrize("seed", range(10))
def test_everything_that_could_go_is_found(db, tmp_path, script, seed):
    """Compared with a simple calculation from the files themselves. And after the script, there is nothing left to do."""
    rng = random.Random(seed)
    for root in ("one", "two"):
        write_files(tmp_path / root, {f"{rng.choice(['', 'x/', 'x/y/'])}{number}": f"content {rng.randrange(8)}" for number in range(12)})
        scan_tree(db, tmp_path / root, root)
    here = {path: (tmp_path / "one" / path).read_bytes() for path in files_in(tmp_path / "one")}
    elsewhere = contents_of([tmp_path / "two"])
    assert {file.file.path for file in plan(db, "one:").files} == {path for path, content in here.items() if content in elsewhere}
    in_x = {path for path in here if path.startswith("x/")}
    outside = elsewhere | {content for path, content in here.items() if path not in in_x}
    if in_x:
        assert {file.file.path for file in plan(db, "one:x").files} == {path for path in in_x if here[path] in outside}

    made = plan(db, "one:", also_inside=True)
    only_here = {content for content in here.values() if content not in elsewhere}
    assert len(made.files) == len(here) - len(only_here)
    if made.files:
        save_script(made, script.file)
        assert f"{len(made.files)} deleted, 0 left alone" in script.run("--delete").stdout
    assert len(files_in(tmp_path / "one")) == len(only_here)
    scan_tree(db, tmp_path / "one", "one", allow_mass_removal=True)
    assert find_lost_contents(db) == []
    if only_here:
        assert plan(db, "one:", also_inside=True).files == ()


# --- on the command line -------------------------------------------------------------------


def test_cleanup_command(tmp_path, script):
    def run(*arguments, exit_code=0):
        result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "cat/catalog.db"), *map(str, arguments)])
        assert result.exit_code == exit_code, result.output
        return result

    write_files(tmp_path / "usb", {"old/a.jpg": "a", "old/b.jpg": "b" * 5000, "old/x.jpg": "x", "a copy.jpg": "a"})
    copy_folder(tmp_path / "usb/old", tmp_path / "nas")
    (tmp_path / "nas/x.jpg").unlink()
    for name in ("usb", "nas"):
        run("scan", tmp_path / name)
    assert "hashtrail cleanup FOLDER" in run("dupes").stdout

    text = run("cleanup", "usb:old").stdout
    assert "2 of the 3 files in usb:old could go (5.0 KB)" in text and "hashtrail deletes nothing" in text and "-o cleanup.sh" in text
    rows = json.loads(run("cleanup", tmp_path / "usb/old", "--keep", "nas", "--min-size", "1KB", "-f", "json").stdout)
    assert rows == [{"location": "usb:old/b.jpg", "size": 5000, "stays": "nas:b.jpg"}]
    assert "The first 1 are shown" in run("cleanup", "usb:old", "--limit", "1").stdout
    assert files_in(tmp_path / "usb") == {"old/a.jpg", "old/b.jpg", "old/x.jpg", "a copy.jpg"}  # only the user removes anything

    text = run("cleanup", "usb:old", "-o", script.file).stdout
    assert f"sh {script.file}" in text.replace("\n", "") and "Look through it" in text
    script.run()
    assert files_in(tmp_path / "usb") == {"old/x.jpg", "a copy.jpg"}
    assert "2 removed" in run("scan", "usb").stdout and "Nothing is lost" in run("lost").stdout
    [entry] = [json.loads(line) for line in (tmp_path / "cat/hashtrail.log.jsonl").read_text().splitlines() if "cleanup.script" in line]
    assert (entry["event"], entry["folder"], entry["files"], entry["bytes"]) == ("cleanup.script_saved", "usb:old", 2, 5001)

    assert "There is nothing to clean up in usb:old." in run("cleanup", "usb:old").stdout
    refused = run("cleanup", "usb:old", "-o", tmp_path / "none.sh", exit_code=1)
    assert "no script to save" in str(refused.exception) and not (tmp_path / "none.sh").exists()
