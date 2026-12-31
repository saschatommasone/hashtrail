"""Tests for recognising that two roots are the same folder, reached in two ways."""

import os
import random
import subprocess
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from hashtrail import mounted_disks
from hashtrail.analysis import coverage, disk_check
from hashtrail.analysis.backup_checks import files_without_copy_in_other_roots
from hashtrail.analysis.comparing import compare_folders
from hashtrail.analysis.coverage import check_coverage
from hashtrail.catalog import lookalikes
from hashtrail.catalog.database import open_catalog
from hashtrail.catalog.files import add_file_version, get_or_create_content_id, get_or_create_folder_id
from hashtrail.catalog.lookalikes import find_lookalike_pairs, find_lookalike_roots, is_same_place
from hashtrail.catalog.roots import create_root, list_roots, require_root
from hashtrail.catalog.scans import start_scan
from hashtrail.cli import app
from hashtrail.mounted_disks import are_different_disks, is_on_network_disk, is_on_system_disk
from hashtrail.remote.helper import InodeNumbers
from hashtrail.scan import scanner
from hashtrail.scan.excludes import ExcludeRules
from hashtrail.scan.walker import walk_folders

from helpers import OddStat, copy_folder, scan_tree, sha256, simulate_inodes, unplug, write_files


@pytest.fixture
def share(db, tmp_path):
    """A share that was scanned over SSH before, and has other inode numbers here, as many NAS do."""
    write_files(tmp_path / "share", {f"Photos/{number}.jpg": f"photo {number}" for number in range(9)} | {"empty": ""})
    scan_tree(db, tmp_path / "share", "over-ssh")
    db.execute("UPDATE root SET host = 'ssh://nas', path = '/share'")
    db.execute("UPDATE file_version SET inode = inode + 1000000, mtime_ns = mtime_ns + 1000000000")  # and other times
    db.commit()
    return tmp_path / "share"


def test_share_is_recognised_by_the_places_of_its_files(db, share, monkeypatch):
    monkeypatch.setattr(lookalikes, "is_on_network_disk", lambda folder: True)
    result = scan_tree(db, share, "as-disk")
    assert "looks like the same folder as root 'over-ssh'" in result.notes[0]
    as_disk, over_ssh = require_root(db, "as-disk"), require_root(db, "over-ssh")
    assert (find_lookalike_roots(db, as_disk), find_lookalike_roots(db, over_ssh)) == (["over-ssh"], ["as-disk"])
    assert find_lookalike_pairs(db) == [("as-disk", "over-ssh")]
    assert len(check_coverage(db, as_disk, "Photos").uncovered) == 9
    assert len(files_without_copy_in_other_roots(db, as_disk)) == 9
    assert check_coverage(db, as_disk, "Photos", copy_roots=["over-ssh"]).is_covered  # if the user knows better


def test_files_of_a_share_are_recognised_one_by_one_too(db, share, monkeypatch):
    # Much has changed since the scan over SSH, and only a part of the share is a root here.
    monkeypatch.setattr(lookalikes, "is_on_network_disk", lambda folder: True)
    write_files(share, {f"Photos/new {number}.jpg": f"new {number}" for number in range(30)})
    scan_tree(db, share / "Photos", "photos")
    db.execute("DELETE FROM file_version WHERE name IN ('0.jpg', '1.jpg') AND folder_id IN (SELECT id FROM folder WHERE root_id = 2)")
    db.execute("UPDATE file_version SET mtime_ns = mtime_ns + 5000000000 WHERE name = '2.jpg' AND added_in_scan_id = 1")
    photos = require_root(db, "photos")
    notes = {file.location.path: file.note for file in check_coverage(db, photos, "", look_at_disks=False).uncovered}
    assert notes["3.jpg"] == "probably the same file, reached in another way, not a copy: over-ssh:Photos/3.jpg"
    assert "2.jpg" not in notes  # saved at another time, so it is another file


def test_backup_on_another_machine_counts(db, share):
    # The same places, content and times: that's what a backup looks like. But this folder is on a disk of
    # this computer, so it can't be the one on the other machine.
    assert scan_tree(db, share, "laptop").notes == ()
    report = check_coverage(db, require_root(db, "laptop"), "")
    assert (report.is_covered, report.tone, report.maybe_same_disk) == (True, "neutral", [])
    assert files_without_copy_in_other_roots(db, require_root(db, "laptop")) == []


def test_disk_that_may_only_have_another_name_is_mentioned(db, tmp_path, monkeypatch):
    monkeypatch.setattr(coverage, "is_on_system_disk", lambda folder: False)
    write_files(tmp_path / "disks/usb", {"a.jpg": "a", "sub/b.jpg": "b"})
    scan_tree(db, tmp_path / "disks/usb", "usb")
    copy_folder(tmp_path / "disks/usb", tmp_path / "usb 1")  # a copy, or the same disk with other inode numbers?
    unplug(tmp_path / "disks/usb")
    scan_tree(db, tmp_path / "usb 1", "usb 1")
    report = check_coverage(db, require_root(db, "usb 1"), "")
    assert (report.is_covered, report.tone, report.maybe_same_disk) == (True, "neutral", ["usb"])
    assert any("If that is the same disk or folder under another name, these are no copies!" in remark for remark in report.remarks)
    # A folder on the computer's own disk can't be the unplugged disk.
    monkeypatch.setattr(coverage, "is_on_system_disk", lambda folder: True)
    assert check_coverage(db, require_root(db, "usb 1"), "").maybe_same_disk == []


@pytest.mark.parametrize("has_numbers", [True, False])
def test_link_that_leads_into_another_root(db, tmp_path, monkeypatch, has_numbers):
    """A folder was moved into another root, and a link was left in its old place. Nothing in there is a copy, also if the disk has no
    inode numbers that could tell it."""
    if not has_numbers:
        simulate_inodes(monkeypatch, lambda number: 0)
    write_files(tmp_path, {"photos/a.jpg": "a", "photos/b.jpg": "b", "nas/x": "x", "nas/y": "y", "nas/z": "z"})
    scan_tree(db, tmp_path / "photos", "photos")
    (tmp_path / "photos").rename(tmp_path / "nas/photos")
    (tmp_path / "photos").symlink_to(tmp_path / "nas/photos")
    scan_tree(db, tmp_path / "nas", "nas")
    nas, photos = require_root(db, "nas"), require_root(db, "photos")
    assert (find_lookalike_roots(db, nas), find_lookalike_roots(db, photos)) == (["photos"], ["nas"])
    assert find_lookalike_pairs(db) == [("nas", "photos")]
    comparison = compare_folders(db, photos, "", nas, "photos")
    assert comparison.are_same and "one and the same folder" in comparison.doubts[0]
    assert not check_coverage(db, nas, "photos").is_covered and not check_coverage(db, photos, "").is_covered


def test_many_names_of_one_file_do_not_make_two_roots_the_same_folder(db, tmp_path):
    """The bigger root seemed to be the same folder as the smaller one, but not the other way round. So its files had no backup."""
    write_files(tmp_path / "nas", {f"{number}.jpg": str(number) for number in range(4)} | {"new.jpg": "new"})
    write_files(tmp_path / "usb", {"new.jpg": "new"})
    for number in range(9):
        os.link(tmp_path / "nas/0.jpg", tmp_path / f"usb/{number}.jpg")
    for name in ("nas", "usb"):
        scan_tree(db, tmp_path / name, name)
    nas, usb = require_root(db, "nas"), require_root(db, "usb")
    assert find_lookalike_roots(db, usb) == find_lookalike_roots(db, nas) == [] == find_lookalike_pairs(db)
    assert "usb:new.jpg" not in {file.location.label for file in files_without_copy_in_other_roots(db, usb)}


def test_empty_files_do_not_matter(db, tmp_path):
    # exFAT disks have no fixed inode numbers for empty files.
    write_files(tmp_path / "usb", {"a.jpg": "a", "b.jpg": "b", "empty 1": "", "empty 2": "", "empty 3": ""})
    scan_tree(db, tmp_path / "usb", "usb")
    db.execute("UPDATE root SET path = '/Volumes/usb'")
    db.execute("UPDATE file_version SET inode = inode + 1000000 WHERE name LIKE 'empty%'")
    db.commit()
    assert "looks like the same folder as root 'usb'" in scan_tree(db, tmp_path / "usb", "usb 1").notes[0]


def test_same_folder_under_two_names_is_mentioned_wherever_there_seem_to_be_copies(tmp_path):
    """Somebody could delete one of the two "copies", and then both are gone."""
    def call(*arguments, expects=0):
        result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), *map(str, arguments)])
        assert result.exit_code == expects, result.output
        return result.output

    write_files(tmp_path / "share", {f"{number}.jpg": f"photo {number}" for number in range(3)})
    call("scan", tmp_path / "share", "--root", "nas")
    with closing(open_catalog(tmp_path / "catalog.db")) as db:
        db.execute("UPDATE root SET path = '/Volumes/nas'")
        db.commit()
    call("scan", tmp_path / "share", "--root", "nas 1")
    warning = "But: nas and nas 1 look like the same folder, reached in two ways."
    for command in (["dupes"], ["dupes", "--by-folder"], ["dirs"], ["dupes", "-f", "json"]):
        assert warning in call(*command)
        assert warning not in call(*command, "--root", "nas 1")
    assert warning not in call("dirs", "--within-roots")
    call("forget", "nas", "--yes")
    assert "look like" not in call("dupes")


@pytest.mark.parametrize("seed", range(20))
def test_pairs_are_the_same_as_if_every_root_was_asked(db, seed):
    rng = random.Random(seed)
    files = list(range(60))
    for name in "abcd":
        chosen = rng.sample(files, rng.choice([5, 30, 55, 60]))
        root = create_root(db, name, Path("/", name), "mac")
        folder, scan = get_or_create_folder_id(db, root.id, ""), start_scan(db, root.id, "", "scan", "/", "2026-01-01T00:00:00+00:00")
        for number in chosen + [1000 + ord(name) * 100 + extra for extra in range(rng.choice([0, 1, 5, 40]))]:
            content = get_or_create_content_id(db, sha256(str(number)), 5 if number % 9 else 0)  # some are empty
            add_file_version(db, folder, str(number), content, number, number + 1 if number % 9 else rng.randrange(10**6), 1, scan)
    asked = {tuple(sorted((root.name, other))) for root in list_roots(db) for other in find_lookalike_roots(db, root)}
    assert find_lookalike_pairs(db) == sorted(asked)
    assert find_lookalike_pairs(db, ["a", "b"]) == sorted(asked & {("a", "b")})


def test_same_place():
    assert is_same_place("Photos/a.jpg", "Photos/a.jpg")
    assert is_same_place("share/Photos/a.jpg", "Photos/a.jpg") and is_same_place("a.jpg", "Photos/a.jpg")
    assert not is_same_place("Photos/a.jpg", "Pictures/a.jpg") and not is_same_place("xa.jpg", "a.jpg")


MAC = """/dev/disk3s1s1 on / (apfs, sealed, local, read-only, journaled)
map auto_home on /System/Volumes/Data/home (autofs, automounted, nobrowse)
//me@nas._smb._tcp.local/My%20Share on /Volumes/My Share (1) (smbfs, nodev, nosuid, mounted by me)
/dev/disk4s1 on /Volumes/My Share (1)/usb (exfat, local, nodev)
nas:/export on /Volumes/nfs (nfs)
"""
LINUX = """/dev/sda1 / ext4 rw,relatime 0 0
//nas/share /mnt/My\\040Share\\040(1) cifs rw,vers=3.1.1 0 0
/dev/sdb1 /mnt/My\\040Share\\040(1)/usb ext4 rw 0 0
nas:/export /mnt/nfs nfs4 rw 0 0
"""


@pytest.mark.parametrize(("system", "top"), [("mac", "/Volumes"), ("linux", "/mnt")])
def test_kinds_of_disks(monkeypatch, tmp_path, system, top):
    list_of_disks = tmp_path / "mounts"
    if system == "linux":
        list_of_disks.write_text(LINUX)
    monkeypatch.setattr(mounted_disks, "_LINUX_LIST", list_of_disks)
    monkeypatch.setattr(mounted_disks, "SECONDS_TO_REMEMBER", 0)
    monkeypatch.setattr(subprocess, "run", lambda command, **options: subprocess.CompletedProcess(command, 0, stdout=MAC))
    monkeypatch.setattr(os.path, "realpath", str)
    assert is_on_network_disk(Path(top, "My Share (1)/Photos")) and is_on_network_disk(Path(top, "nfs"))
    assert not is_on_network_disk(Path(top, "My Share (1)/usb/Photos"))  # another disk, mounted inside the share
    assert not is_on_network_disk(Path(top, "My Share (1) else")) and not is_on_network_disk(Path("/home/me"))
    assert is_on_system_disk(Path("/home/me")) and not is_on_system_disk(Path(top, "nfs/x"))


def test_system_is_not_asked_for_every_file(monkeypatch):
    """That takes some milliseconds. The check of a cloned disk with 100,000 files took 20 minutes only because of that."""
    asked = []
    monkeypatch.setattr(mounted_disks, "_ask_for_disks", lambda: asked.append(1) or [("/dev/disk1", "/", "apfs")])
    monkeypatch.setattr(mounted_disks, "_remembered", (float("-inf"), []))
    monkeypatch.setattr(mounted_disks, "SECONDS_TO_REMEMBER", 60)
    assert all(is_on_system_disk(Path(f"/home/me/{number}.jpg")) for number in range(50)) and len(asked) == 1
    monkeypatch.setattr(mounted_disks, "SECONDS_TO_REMEMBER", 0)  # some time later: there can be other disks now
    assert is_on_system_disk(Path("/home/me/a.jpg")) and len(asked) == 2


def test_kind_of_disk_can_be_unknown(monkeypatch):
    monkeypatch.setattr(mounted_disks, "_mounted_disks", lambda: [])
    assert not is_on_network_disk(Path("/x")) and not is_on_system_disk(Path("/x"))


# --- on the same disk, or on two of them? ------------------------------------------------------


@pytest.mark.parametrize("are_different", [True, False])
def test_clone_of_a_disk_holds_copies_if_both_disks_are_seen(db, tmp_path, monkeypatch, are_different):
    write_files(tmp_path / "disk", {f"{number}.jpg": f"photo {number}" for number in range(9)})
    copy_folder(tmp_path / "disk", tmp_path / "clone")
    scan_tree(db, tmp_path / "disk", "disk")
    for module in (lookalikes, disk_check):
        monkeypatch.setattr(module, "are_different_disks", lambda one, other: are_different)
    # On a disk that was cloned block by block, every file has the same inode number.
    numbers = {path.name: path.stat().st_ino for path in (tmp_path / "disk").iterdir()}
    [listing] = walk_folders((tmp_path / "clone").resolve(), "", ExcludeRules())
    listing.files = [replace(file, inode=numbers[file.name]) for file in listing.files]
    monkeypatch.setattr(scanner, "walk_folders", lambda *arguments, **options: [listing])

    def details(place):
        return OddStat(os.lstat(place), st_ino=numbers[place.name], st_dev=place.parent.name)

    monkeypatch.setattr(disk_check, "details_of", details)
    monkeypatch.setattr(InodeNumbers, "unique", lambda self, info, folder: info.st_ino)

    notes = scan_tree(db, tmp_path / "clone", "clone").notes
    disk = require_root(db, "disk")
    assert (notes == ()) == are_different
    assert check_coverage(db, disk, "").is_covered == are_different
    assert (files_without_copy_in_other_roots(db, disk) == []) == are_different


@pytest.mark.parametrize("are_different", [True, False])
def test_share_that_is_mounted_twice_inside_a_root_holds_no_copies(db, tmp_path, monkeypatch, are_different):
    # E.g. the root is /Volumes, and the same share is there as "pool" and as "pool-1".
    write_files(tmp_path / "Volumes", {"pool/a.jpg": "a", "pool-1/a.jpg": "a"})

    def details(place):
        return OddStat(os.lstat(place), st_dev=place.parent.name, st_ino=7)

    monkeypatch.setattr(disk_check, "details_of", details)
    monkeypatch.setattr(InodeNumbers, "unique", lambda self, info, folder: len(folder))  # another one for each disk
    scan_tree(db, tmp_path / "Volumes", "all")
    monkeypatch.setattr(disk_check, "are_different_disks", lambda one, other: are_different)
    assert check_coverage(db, require_root(db, "all"), "pool").is_covered == are_different  # a clone, or the same share?


def test_only_disks_of_this_computer_are_certainly_different(tmp_path, monkeypatch):
    disks = {"/local1": "apfs", "/local2": "exfat", "/share1": "smbfs", "/share2": "smbfs", "/union": "fuse.mergerfs"}
    monkeypatch.setattr(mounted_disks, "_mounted_disks", lambda: [("/", "apfs"), *disks.items()])
    monkeypatch.setattr(os.path, "realpath", str)
    monkeypatch.setattr(os, "stat", lambda place: SimpleNamespace(st_dev=str(place).split("/")[1]))
    assert are_different_disks(Path("/local1/a"), Path("/local2/a"))
    assert not are_different_disks(Path("/local1/a"), Path("/local1/b"))
    assert not are_different_disks(Path("/share1/a"), Path("/share2/a"))  # maybe the same share, mounted twice
    assert not are_different_disks(Path("/local1/a"), Path("/share1/a"))  # maybe a share of this computer
    assert not are_different_disks(Path("/local1/a"), Path("/union/a"))  # shows the files of other disks once more
    monkeypatch.undo()
    assert not are_different_disks(tmp_path / "missing", tmp_path)


@pytest.mark.parametrize("since_then", ["", "old is unplugged", "all files are deleted", "one file is in both"])
def test_files_that_were_moved_to_another_root_do_not_make_it_the_same_folder(db, tmp_path, since_then):
    """Both roots list nearly the same files with the same inode numbers. But if one looks there, each one is only in one place."""
    files = {f"{number:02}.jpg": f"photo {number}" for number in range(20)}
    old, new = tmp_path / "disks/old", tmp_path / "new"
    write_files(old, files)
    write_files(new, {"note.txt": "a note"})
    scan_tree(db, old, "old")
    for name in files:
        (old / name).rename(new / name)
    if since_then == "one file is in both":
        os.link(new / "07.jpg", old / "07.jpg")
    result = scan_tree(db, new, "new")
    can_be_the_same = since_then == "one file is in both"
    assert bool(result.notes) == can_be_the_same
    if since_then == "old is unplugged":
        unplug(old)
        can_be_the_same = True  # nobody can look there
    elif since_then == "all files are deleted":
        for name in files:
            (new / name).unlink()
        can_be_the_same = True  # that says nothing
    assert find_lookalike_roots(db, require_root(db, "old")) == (["new"] if can_be_the_same else [])
    assert find_lookalike_roots(db, require_root(db, "new")) == (["old"] if can_be_the_same else [])
    assert find_lookalike_pairs(db) == ([("new", "old")] if can_be_the_same else [])
    doubts = compare_folders(db, require_root(db, "old"), "", require_root(db, "new"), "").doubts
    assert doubts[0].startswith("A and B are probably one and the same folder" if can_be_the_same else "20 files of old were probably moved to new")
