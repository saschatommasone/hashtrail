"""Tests for the safety checks: covered, unique and lost."""

import os
import shutil
import sys
import unicodedata
from contextlib import closing
from pathlib import Path

import pytest

from hashtrail.analysis import coverage
from hashtrail.analysis.backup_checks import (
    CHANGED,
    DAMAGED,
    DELETED,
    describe_losses,
    files_without_copy_in_other_roots,
    find_lost_contents,
)
from hashtrail.analysis.blind_spots import doubts_about_backups, doubts_about_losses
from hashtrail.analysis.cleanup import plan_cleanup
from hashtrail.analysis.coverage import check_coverage, check_outside_folder
from hashtrail.analysis.file_history import IN_BIN, THERE, sightings_of_content
from hashtrail.analysis.outside import read_outside_folder
from hashtrail.backups import back_up
from hashtrail.catalog.database import open_catalog
from hashtrail.catalog.roots import forget_root, require_root, set_root_excludes
from hashtrail.catalog.scans import list_scans

from hashtrail.errors import HashtrailError
from hashtrail.importing.manifest import import_manifests
from hashtrail.scan.excludes import FOLDERS_THAT_DO_NOT_LAST, ExcludeRules

from helpers import (
    FIXED_MTIME,
    copy_folder,
    let_days_pass,
    move_to_cloud,
    scan_tree,
    set_mtime,
    sha256,
    simulate_cloud,
    simulate_inodes,
    unplug,
    write_files,
)


def scan(db, tmp_path, root_name: str, files: dict[str, str]):
    folder = tmp_path / root_name
    write_files(folder, files)
    return scan_tree(db, folder.resolve(), root_name)


def labels(files) -> list[str]:
    return [file.location.label for file in files]


def test_folder_is_covered_when_every_file_exists_elsewhere(db, tmp_path):
    scan(db, tmp_path, "pool", {"old/a.txt": "a", "old/sub/b.txt": "b", "new/a.txt": "a", "new/b.txt": "b"})
    report = check_coverage(db, require_root(db, "pool"), "old")
    assert (report.file_count, report.covered_count, report.is_covered) == (2, 2, True)


def test_folder_with_the_catalog_itself_is_not_covered(tmp_path):
    """E.g. the home folder: hashtrail's own files are in there. Whoever deletes it also deletes the history, and its backups."""
    (tmp_path / "home/.hashtrail").mkdir(parents=True)
    with closing(open_catalog(tmp_path / "home/.hashtrail/catalog.db")) as db:
        scan(db, tmp_path, "home", {"a": "a", "Photos/b": "b"})
        scan(db, tmp_path, "nas", {"a": "a", "b": "b"})
        back_up(db)
        home = require_root(db, "home")
        for look_at_disks in (True, False):
            report = check_coverage(db, home, "", look_at_disks=look_at_disks)
            assert not report.is_covered and not report.uncovered and report.tone == "bad"
            assert report.verdict == "Don't delete home:/: the catalog of hashtrail is in it."
            assert any("the whole history is gone" in remark for remark in report.remarks)
        assert check_coverage(db, home, "Photos").is_covered
        assert check_coverage(db, require_root(db, "nas"), "").is_covered


def test_files_without_copy_outside_the_folder_are_reported(db, tmp_path):
    scan(db, tmp_path, "pool", {"old/a.txt": "a", "old/b.txt": "b", "old/c.txt": "c", "old/sub/c.txt": "c", "new/a.txt": "a"})
    scan(db, tmp_path, "nas", {"b.txt": "b"})
    pool = require_root(db, "pool")

    # c has a second copy, but only inside the folder itself: that doesn't help.
    assert labels(check_coverage(db, pool, "old").uncovered) == ["pool:old/c.txt", "pool:old/sub/c.txt"]
    # Counting only copies on "nas", a's copy in pool:new doesn't count either.
    assert labels(check_coverage(db, pool, "old", copy_roots=["nas"]).uncovered) == [
        "pool:old/a.txt",
        "pool:old/c.txt",
        "pool:old/sub/c.txt",
    ]


def test_whole_root_needs_copies_in_other_roots(db, tmp_path):
    scan(db, tmp_path, "laptop", {"a.txt": "a", "b.txt": "b"})
    scan(db, tmp_path, "nas", {"backup/a.txt": "a"})
    assert labels(check_coverage(db, require_root(db, "laptop"), "").uncovered) == ["laptop:b.txt"]


def import_list(db, tmp_path, root_name: str, files: dict[str, str]) -> None:
    """Import a manifest, as if the files had been on a disk that is gone now."""
    manifest = tmp_path / f"{root_name}.sha256"
    manifest.write_text("".join(f"{sha256(text).hex()}  /share/{path}\n" for path, text in files.items()))
    import_manifests(db, root_name, [manifest], "/share")


def test_imported_manifests_are_no_proof_of_a_copy(db, tmp_path):
    scan(db, tmp_path, "laptop", {"a.txt": "a"})
    import_list(db, tmp_path, "old-nas", {"a.txt": "a"})
    laptop = require_root(db, "laptop")

    [file] = check_coverage(db, laptop, "").uncovered
    assert file.note == "only listed in an imported manifest: old-nas:a.txt"
    assert labels(files_without_copy_in_other_roots(db, laptop)) == ["laptop:a.txt"]
    # They only count if the user asks for them.
    assert check_coverage(db, laptop, "", copy_roots=["old-nas"]).tone == "neutral"
    assert files_without_copy_in_other_roots(db, laptop, ["old-nas"]) == []

    # A file that is gone from the disks is lost, even if an old manifest still lists it.
    (tmp_path / "laptop/a.txt").unlink()
    scan_tree(db, tmp_path / "laptop", "laptop", allow_mass_removal=True)
    assert [lost.last_location.label for lost in find_lost_contents(db)] == ["laptop:a.txt"]


def test_same_folder_reached_in_another_way_is_no_backup(db, tmp_path):
    files = {f"{number}.jpg": str(number) for number in range(1, 10)}
    scan(db, tmp_path, "nas", files)
    # The same folder once more, as if it was mounted in another place.
    db.execute("UPDATE root SET path = '/Volumes/nas'")
    db.commit()
    scan_tree(db, tmp_path / "nas", "nas-by-another-way")

    report = check_coverage(db, require_root(db, "nas"), "")
    assert len(report.uncovered) == 9 and "probably the same file, not a copy" in report.uncovered[0].note
    assert len(files_without_copy_in_other_roots(db, require_root(db, "nas"))) == 9


def test_naming_a_root_does_not_hide_that_its_files_are_probably_no_copies(db, tmp_path):
    """In the window, that is a filter like any other: "with copies in usb-old". Whoever uses it only wants to know whether all is there."""
    files = {f"{number}.jpg": str(number) for number in range(1, 10)}
    scan(db, tmp_path, "disk", files)
    db.execute("UPDATE root SET path = '/Volumes/Backup', name = 'usb-old'")  # the disk has another name now, and was scanned again
    db.commit()
    write_files(tmp_path / "disk", {"new.jpg": "new"})
    scan_tree(db, tmp_path / "disk", "usb-new")
    scan(db, tmp_path, "nas", files | {"new.jpg": "new"})
    usb = require_root(db, "usb-new")

    report = check_coverage(db, usb, "", ["usb-old", "nas"])
    assert (report.tone, report.only_because_named) == ("good", [])  # there are real copies, too
    (tmp_path / "disk/new.jpg").unlink()
    scan_tree(db, tmp_path / "disk", "usb-new")
    report = check_coverage(db, usb, "", ["usb-old"])
    assert (report.is_covered, report.tone) == (True, "neutral")
    assert report.verdict == "Everything in usb-new:/ (9 files, 9 B) is also in usb-old, but these are probably no real copies!"
    assert report.remarks[0].startswith("usb-old looks like the same folder as usb-new, reached in another way.") and "both are gone!" in report.remarks[0]
    assert files_without_copy_in_other_roots(db, usb, ["usb-old"]) == [] and len(files_without_copy_in_other_roots(db, usb, ["usb-old"], only_real_copies=True)) == 9
    [doubt] = doubts_about_backups(db, usb, ["usb-old"])
    assert doubt.startswith("9 files of usb-new only count as backed up because you have named usb-old.")
    assert doubts_about_backups(db, usb, ["nas"]) == doubts_about_backups(db, usb) == []


def test_doubts_about_a_named_root_count_also_if_everything_was_seen_just_now(db, tmp_path):
    scan(db, tmp_path, "one", {f"{number}.jpg": str(number) for number in range(1, 10)})
    (tmp_path / "two").mkdir()
    for number in range(1, 10):  # all have the same inode numbers, as in a share that is reached in two ways
        os.link(tmp_path / f"one/{number}.jpg", tmp_path / f"two/{number}.jpg")
    scan_tree(db, tmp_path / "two", "two")
    report = check_coverage(db, require_root(db, "one"), "", ["two"])
    assert report.checked_now and all(place.checked_now for place in report.copy_places)
    assert (report.is_covered, report.tone) == (True, "neutral")


def test_single_files_in_a_named_root_that_are_probably_no_copies(db, tmp_path):
    scan(db, tmp_path, "laptop", {"a.txt": "a", "b.txt": "b", "c.txt": "c"})
    import_list(db, tmp_path, "old-nas", {"a.txt": "a"})
    scan(db, tmp_path, "nas", {"b.txt": "b", "c.txt": "c"})
    laptop = require_root(db, "laptop")
    report = check_coverage(db, laptop, "", ["old-nas", "nas"])
    assert report.tone == "neutral"
    assert report.verdict == "Everything in laptop:/ (3 files, 3 B) is also in nas, old-nas, but 1 of these files is probably no real copy!"
    assert report.remarks == [
        "1 file in old-nas is only known from an imported list. Nobody knows whether that is still true. That only counts because you have named old-nas.",
        "2 files with a copy in nas (seen on the disk just now).",
        report.remarks[2],
    ]
    [doubt] = doubts_about_backups(db, laptop, ["old-nas", "nas"])
    assert doubt.startswith("1 file of laptop only counts as backed up because you have named old-nas, nas.")
    # The same inode number in another root: moved there, or a share that is reached in two ways.
    (tmp_path / "laptop/a.txt").rename(tmp_path / "nas/a.txt")
    scan_tree(db, tmp_path / "nas", "nas")
    report = check_coverage(db, laptop, "", ["nas"], look_at_disks=False)
    assert report.remarks[0].startswith("1 file in nas is probably the same one, reached in another way, and no copy.") and report.tone == "neutral"


def test_two_folders_that_only_have_each_other(db, tmp_path):
    """Both answers are good, and both are right. But whoever deletes both folders after that has lost everything."""
    scan(db, tmp_path, "usb", {"A/1": "1", "A/2": "2", "A/sub/3": "3", "B/x/1": "1", "B/x/2": "2", "B/x/3": "3"})
    usb = require_root(db, "usb")
    a, b = check_coverage(db, usb, "A"), check_coverage(db, usb, "B")
    assert a.tone == b.tone == "good"
    assert a.remarks == [
        "3 files with a copy in usb:B/x (seen on the disk just now).",
        "These copies have to stay. So delete only one folder, and check the next one after that.",
    ]
    assert b.facts == ["3 files with a copy in usb:A (seen on the disk just now)."]
    # In the window, hashtrail remembers what it has said.
    b = check_coverage(db, usb, "B", could_go=[a.folder])
    assert (b.tone, b.is_covered, b.either_or) == ("neutral", True, ["usb:A"])
    assert b.verdict == "Either usb:B can go or usb:A, but not both: 3 files would be gone!"
    assert check_coverage(db, usb, "A", could_go=[a.folder]).tone == "good"  # the same one, once more
    assert check_coverage(db, usb, "A/sub", could_go=[a.folder]).tone == "good"  # it goes together with A
    assert check_coverage(db, usb, "B", could_go=[check_coverage(db, usb, "A/sub").folder]).verdict.endswith("usb:A/sub, but not both: 1 file would be gone!")
    card = tmp_path / "card"
    write_files(card, {"1": "1"})
    report = check_outside_folder(db, read_outside_folder(db, card.resolve()), could_go=[a.folder, b.folder])
    assert report.tone == "neutral" and report.verdict == f"Delete only one of these: {report.folder.label}, usb:A, usb:B. Otherwise, 1 file can be gone!"

    # A third copy is preferred, also if nobody can look at it right now.
    scan(db, tmp_path / "disks", "nas", {"1": "1", "2": "2"})
    assert check_coverage(db, usb, "B", could_go=[a.folder]).verdict.endswith("usb:A, but not both: 1 file would be gone!")
    scan(db, tmp_path / "disks", "nas", {"3": "3"})
    report = check_coverage(db, usb, "B", could_go=[a.folder])
    assert (report.tone, report.either_or) == ("good", []) and "in nas" in report.facts[0]
    unplug(tmp_path / "disks/nas")
    assert check_coverage(db, usb, "B").tone == "good"
    report = check_coverage(db, usb, "B", could_go=[a.folder])
    assert (report.tone, report.either_or) == ("neutral", []) and "can't be looked at right now" in report.doubts[0]


def test_skipped_folders_that_are_not_only_clutter(db, tmp_path):
    """Scans skip them, and nobody was told: the history of a former computer was gone, although "everything" existed somewhere else."""
    files = {"a.jpg": "a", "home/b.jpg": "b"}
    scan(db, tmp_path, "nas", files)
    clutter = {".DS_Store": "x", "@eaDir/a.jpg": "thumbnail", ".Trashes/501/c.jpg": "deleted"}
    scan(db, tmp_path, "usb", files | clutter)
    (tmp_path / "usb/lost+found").mkdir()  # there is one on every disk of Linux
    usb = require_root(db, "usb")
    assert check_coverage(db, usb, "").tone == "good"
    write_files(tmp_path / "usb", {"home/.hashtrail/catalog.db": "of another computer"})
    report = check_coverage(db, usb, "")
    assert report.tone == "bad" and [problem.path for problem in report.unreadable] == ["home/.hashtrail"]
    assert any("home/.hashtrail (it belongs to another hashtrail, e.g. of a former computer, and has its whole history." in remark for remark in report.remarks)
    write_files(tmp_path / "usb", {"lost+found/#1234": "found after a crash"})
    assert [problem.path for problem in check_coverage(db, usb, "").unreadable] == ["lost+found", "home/.hashtrail"]
    outside = read_outside_folder(db, (tmp_path / "usb/home").resolve())
    assert [problem.path for problem in outside.unreadable] == [".hashtrail"]
    assert scan_tree(db, tmp_path / "usb", "usb").unreadable == ()  # for a scan, they are clutter as before


def test_copies_are_looked_up_on_the_disk(db, tmp_path):
    scan(db, tmp_path, "pool", {"old/a.txt": "a", "old/b.txt": "b", "old/c.txt": "c", "new/a.txt": "a", "new/b.txt": "b", "new/c.txt": "c"})
    (tmp_path / "pool/new/b.txt").unlink()
    (tmp_path / "pool/new/c.txt").write_text("changed")

    report = check_coverage(db, require_root(db, "pool"), "old")
    assert labels(report.uncovered) == ["pool:old/b.txt", "pool:old/c.txt"]
    assert report.uncovered[0].note == "the copy is gone or has changed since the last scan: pool:new/b.txt"
    [place] = report.copy_places
    assert (place.root_name, place.file_count, place.checked_now) == ("pool", 1, True)
    # The catalog alone doesn't know that yet.
    assert check_coverage(db, require_root(db, "pool"), "old", look_at_disks=False).is_covered


def test_new_and_changed_files_in_the_folder_are_noticed(db, tmp_path):
    scan(db, tmp_path, "pool", {"old/a.txt": "a", "old/b.txt": "b", "new/a.txt": "a", "new/b.txt": "b"})
    write_files(tmp_path / "pool", {"old/sub/just-added.txt": "x"})
    (tmp_path / "pool/old/b.txt").write_text("just edited")

    report = check_coverage(db, require_root(db, "pool"), "old")
    assert (report.uncovered, report.is_covered) == ([], False)
    assert report.changed_since_scan == ["old/b.txt", "old/sub/just-added.txt"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_unreadable_files_are_not_covered(db, tmp_path):
    write_files(tmp_path / "pool", {"old/a.txt": "a", "old/secret.txt": "s", "new/a.txt": "a"})
    (tmp_path / "pool/old/secret.txt").chmod(0)
    scan_tree(db, tmp_path / "pool", "pool")
    for look_at_disks in (True, False):
        report = check_coverage(db, require_root(db, "pool"), "old", look_at_disks=look_at_disks)
        assert [problem.path for problem in report.unreadable] == ["old/secret.txt"]
        assert not report.is_covered


def test_files_that_scans_skip_because_of_own_patterns_are_not_covered(db, tmp_path):
    scan(db, tmp_path, "pool", {"old/a.jpg": "a", "new/a.jpg": "a", "old/a.raw": "raw", "old/Thumbs.db": "t"})
    pool = set_root_excludes(db, require_root(db, "pool"), ExcludeRules(["*.raw"]).to_text())
    scan_tree(db, tmp_path / "pool", "pool")

    report = check_coverage(db, pool, "old")
    assert (report.skipped, report.is_covered) == (["old/a.raw"], False)
    # Without looking at the disk, such files can't be found: the report says what to look for.
    report = check_coverage(db, pool, "old", look_at_disks=False)
    assert (report.skipped, report.skipped_patterns) == ([], ("*.raw",))


def test_empty_files_have_nothing_to_lose(db, tmp_path):
    scan(db, tmp_path, "pool", {"old/a.txt": "a", "old/.localized": "", "new/a.txt": "a", "empty/x": "", "empty/y": ""})
    pool = require_root(db, "pool")
    assert check_coverage(db, pool, "old").is_covered
    report = check_coverage(db, pool, "empty")
    assert (report.tone, report.verdict) == ("good", "There are only empty files in pool:empty (2 files, 0 B).")
    assert check_coverage(db, pool, "empty", look_at_disks=False).verdict == "According to the last scans, there are only empty files in pool:empty (2 files, 0 B)."


@pytest.mark.skipif(sys.platform != "darwin", reason="only a Mac has resource forks")
def test_old_files_of_a_mac_that_only_seem_to_be_empty(db, tmp_path):
    """Fonts of Mac OS 9, for example. "Everything in fonts (2 files, 1 B) also exists somewhere else" would have been the end of them."""
    write_files(tmp_path, {"pool/fonts/Helvetica": "", "pool/fonts/Icon\r": "", "pool/fonts/a.txt": "a", "nas/a.txt": "a", "card/Times": ""})
    for name in ("pool/fonts/Helvetica", "pool/fonts/Icon\r", "card/Times"):
        (tmp_path / f"{name}/..namedfork/rsrc").write_bytes(b"FONT" * 100)
    for name in ("pool", "nas"):
        scan_tree(db, tmp_path / name, name)
    report = check_coverage(db, require_root(db, "pool"), "fonts")
    assert (report.tone, report.verdict) == ("bad", "Don't delete pool:fonts yet: some of its files can't be read.")
    assert [(problem.path, "resource fork" in problem.reason) for problem in report.unreadable] == [("fonts/Helvetica", True)]
    card = check_outside_folder(db, read_outside_folder(db, (tmp_path / "card").resolve()))
    assert card.tone == "bad" and [problem.path for problem in card.unreadable] == ["Times"]
    assert check_coverage(db, require_root(db, "nas"), "").tone == "good"


def test_unknown_or_deleted_folders_are_errors(db, tmp_path):
    scan(db, tmp_path, "pool", {"old/a.txt": "a"})
    with pytest.raises(HashtrailError, match="no files in pool:oldd"):  # probably a typo
        check_coverage(db, require_root(db, "pool"), "oldd")
    (tmp_path / "pool/old/a.txt").unlink()
    (tmp_path / "pool/old").rmdir()
    with pytest.raises(HashtrailError, match="doesn't exist anymore"):
        check_coverage(db, require_root(db, "pool"), "old")


def test_files_without_backup_in_another_root(db, tmp_path):
    scan(db, tmp_path, "laptop", {"a.txt": "a", "big.bin": "B" * 100, "small.txt": "s", "empty.txt": ""})
    scan(db, tmp_path, "nas", {"a.txt": "a"})
    files = files_without_copy_in_other_roots(db, require_root(db, "laptop"))
    assert labels(files) == ["laptop:big.bin", "laptop:small.txt"]  # biggest first, empty file skipped


def test_lost_contents_are_deleted_files_without_copy_anywhere(db, tmp_path):
    scan(db, tmp_path, "pool", {"only-here.txt": "x", "has-copy.txt": "y", "copy/y.txt": "y", "edited.txt": "v1"})
    folder = tmp_path / "pool"
    (folder / "only-here.txt").unlink()
    (folder / "has-copy.txt").unlink()  # its content still exists in copy/
    (folder / "edited.txt").write_text("v2")
    set_mtime(folder / "edited.txt", FIXED_MTIME + 1)
    second = scan_tree(db, folder.resolve(), "pool")

    [lost] = find_lost_contents(db)
    assert (lost.last_location.label, lost.sha256, lost.how) == ("pool:only-here.txt", sha256("x"), DELETED)
    second_scan = next(scan for scan in list_scans(db) if scan["id"] == second.scan_id)
    assert lost.gone_since == second_scan["started_at"]

    # The old content of the edited file is gone too, but it was changed on purpose.
    everything = find_lost_contents(db, include_changed=True)
    assert {lost.last_location.label: lost.how for lost in everything} == {"pool:only-here.txt": DELETED, "pool:edited.txt": CHANGED}
    assert describe_losses(everything, include_changed=True)[1:] == ("2 contents exist nowhere anymore.", [])
    shown, verdict, remarks = describe_losses(everything, include_changed=False)
    assert (len(shown), verdict) == (1, "1 content exists nowhere anymore.") and remarks == ["Not listed: 1 old content of files that were changed since."]
    assert find_lost_contents(db, root_names=["other"]) == []


def damage(file: Path, content: str) -> None:
    """As a failing disk does: the size and the date stay the same."""
    details = file.stat()
    with open(file, "r+b") as stream:
        stream.write(content.encode())
    os.utime(file, ns=(details.st_atime_ns, details.st_mtime_ns))


def test_what_a_damaged_file_contained_is_lost(db, tmp_path):
    """It was only "changed", and those aren't listed. So the answer was: "Nothing is lost: everything the catalog ever saw still exists"."""
    scan(db, tmp_path, "usb", {"a.jpg": "good", "b.jpg": "fine", "c.txt": "text"})
    scan(db, tmp_path, "nas", {"b.jpg": "fine"})
    usb = tmp_path / "usb"
    for content in ("bad1", "bad2"):  # what it contained in between is no loss
        damage(usb / "a.jpg", content)
        damage(usb / "b.jpg", content)
        scan_tree(db, usb, "usb", verify=True)
    [lost] = find_lost_contents(db)
    assert (lost.last_location.label, lost.sha256, lost.how) == ("usb:a.jpg", sha256("good"), DAMAGED)
    assert describe_losses([lost], include_changed=False)[1] == "1 content exists nowhere anymore, 1 of them because of a damaged file."

    write_files(tmp_path / "nas", {"b.jpg": "edited"})  # the last one with the content that belongs into the damaged file
    set_mtime(tmp_path / "nas/b.jpg", FIXED_MTIME + 5)
    scan_tree(db, tmp_path / "nas", "nas")
    assert {lost.last_location.label: lost.how for lost in find_lost_contents(db)} == {"usb:a.jpg": DAMAGED, "usb:b.jpg": DAMAGED}
    write_files(usb, {"a.jpg": "good", "b.jpg": "fine"})  # both were found again
    scan_tree(db, usb, "usb", verify=True)
    assert find_lost_contents(db) == []


def test_what_is_only_left_in_a_recycle_bin_is_nearly_lost(db, tmp_path):
    scan(db, tmp_path, "home", {"a.jpg": "a", "b.jpg": "b", ".cache/x": "only ever there"})
    assert doubts_about_losses(db) == []
    (tmp_path / "home/.local/share/Trash/files").mkdir(parents=True)
    for name in ("a.jpg", "b.jpg"):
        (tmp_path / "home" / name).rename(tmp_path / "home/.local/share/Trash/files" / name)
    scan_tree(db, tmp_path / "home", "home", allow_mass_removal=True)
    assert find_lost_contents(db) == []
    [doubt] = doubts_about_losses(db)
    assert doubt.startswith("2 contents are only left in a recycle bin") and doubt.endswith("e.g. home:a.jpg.")
    scan(db, tmp_path, "nas", {"a.jpg": "a", "b.jpg": "b"})
    assert doubts_about_losses(db) == [] == doubts_about_losses(db, ["nas"])
    # A file that is still there, but can't be read anymore, is no better. Nor is a root that nobody has scanned for a long time.
    db.execute("INSERT INTO unreadable SELECT id, 'a.jpg', 'Input/output error' FROM root WHERE name = 'nas'")
    [doubt] = doubts_about_losses(db)
    assert doubt.startswith("1 content is only left in a recycle bin")
    db.execute("DELETE FROM unreadable")
    scan(db, tmp_path, "usb", {"c.jpg": "c", ".cache/c.jpg": "c"})
    assert doubts_about_losses(db) == []
    db.execute("INSERT INTO unreadable SELECT id, 'c.jpg', 'Input/output error' FROM root WHERE name = 'usb'")
    [doubt] = doubts_about_losses(db)
    assert doubt.startswith("1 content is only left in a recycle bin") and doubt.endswith("e.g. usb:c.jpg.")
    db.commit()
    forget_root(db, require_root(db, "usb"))
    let_days_pass(db, 200)
    scan_tree(db, tmp_path / "home", "home")
    [doubt] = doubts_about_losses(db)
    assert doubt.startswith("2 contents are only left where no scan has looked for a long time") and "nas (last scan" in doubt


def test_nothing_is_lost_apart_from_what_was_changed(db, tmp_path):
    scan(db, tmp_path, "pool", {"a.txt": "a", "b.txt": "b"})
    assert describe_losses(find_lost_contents(db, include_changed=True), False) == ([], "Nothing is lost: everything that a scan has ever found still exists.", [])
    scan(db, tmp_path, "pool", {"a.txt": "edited"})
    shown, verdict, remarks = describe_losses(find_lost_contents(db, include_changed=True), False)
    assert (shown, verdict) == ([], "Nothing is lost, apart from what somebody has changed.") and len(remarks) == 1


def test_symbolic_link_into_the_folder_is_no_copy(db, tmp_path):
    scan(db, tmp_path, "a", {"old/x.txt": "x"})
    scan(db, tmp_path, "b", {"sub/x.txt": "x"})
    assert check_coverage(db, require_root(db, "a"), "old").is_covered

    copy = tmp_path / "b/sub/x.txt"
    copy.unlink()
    copy.symlink_to(tmp_path / "a/old/x.txt")
    assert not check_coverage(db, require_root(db, "a"), "old").is_covered

    copy.unlink()
    copy.parent.rmdir()
    copy.parent.symlink_to(tmp_path / "a/old")  # the whole folder is a link now
    assert not check_coverage(db, require_root(db, "a"), "old").is_covered


def test_moved_file_that_is_listed_in_both_places_is_not_its_own_copy(db, tmp_path):
    scan(db, tmp_path, "pool", {"old/x.txt": "x"})
    folder = tmp_path / "pool"
    (folder / "old").rename(folder / "new")
    scan_tree(db, folder, "pool", allow_mass_removal=True)
    db.execute("UPDATE file_version SET removed_in_scan_id = NULL")  # as version 1.0.0 left it if the scan was stopped
    report = check_coverage(db, require_root(db, "pool"), "new", look_at_disks=False)
    assert [file.note for file in report.uncovered] == ["the same file under another name, not a copy: pool:old/x.txt"]


def test_hard_link_outside_the_folder_keeps_the_content(db, tmp_path):
    write_files(tmp_path / "pool", {"old/x.txt": "x", "new/y.txt": "y"})
    os.link(tmp_path / "pool/old/x.txt", tmp_path / "pool/new/x.txt")
    scan_tree(db, tmp_path / "pool", "pool")
    assert check_coverage(db, require_root(db, "pool"), "old").is_covered


def test_deleted_file_is_lost_even_if_another_file_with_its_content_was_changed(db, tmp_path):
    scan(db, tmp_path, "pool", {"a.txt": "same", "b.txt": "same"})
    (tmp_path / "pool/b.txt").unlink()
    scan(db, tmp_path, "pool", {"a.txt": "other content"})
    assert [lost.last_location.path for lost in find_lost_contents(db)] == ["b.txt"]


# --- what looks like a copy, but isn't one -----------------------------------------------------


@pytest.mark.parametrize("is_noticed_at_once", [True, False])
def test_root_that_was_moved_into_the_folder_and_replaced_with_a_link_holds_no_copies(db, tmp_path, monkeypatch, is_noticed_at_once):
    # Photos were moved to another disk, with a symbolic link in their old place. The link leads to
    # the same files, so they must not count as copies of themselves.
    scan(db, tmp_path, "photos", {"a.jpg": "a", "2019/b.jpg": "b"})
    copy_folder(tmp_path / "photos", tmp_path / "pool/Photos")
    shutil.rmtree(tmp_path / "photos")
    (tmp_path / "photos").symlink_to(tmp_path / "pool/Photos")
    scan_tree(db, tmp_path / "pool", "pool")
    if not is_noticed_at_once:  # that one root lies in the other one now: then it is noticed for each file
        monkeypatch.setattr(coverage, "find_lookalike_roots", lambda db, root: [])
    reason = "(photos looks like the same folder): photos:" if is_noticed_at_once else "the same file, reached in another way, not a copy: photos:"
    for folder in ("", "Photos", "Photos/2019"):
        report = check_coverage(db, require_root(db, "pool"), folder)
        assert not report.is_covered and reason in report.uncovered[0].note


def test_folder_that_was_replaced_with_a_link_to_its_copy(db, tmp_path):
    scan(db, tmp_path, "pool", {"old/a.jpg": "a", "new/a.jpg": "a"})
    shutil.rmtree(tmp_path / "pool/old")
    (tmp_path / "pool/old").symlink_to(tmp_path / "pool/new")
    assert not check_coverage(db, require_root(db, "pool"), "old").is_covered


@pytest.mark.parametrize("has_inode_numbers", [True, False])
def test_folder_that_was_moved_into_the_checked_one_and_replaced_with_a_link(db, tmp_path, monkeypatch, has_inode_numbers):
    """Its files are there under both paths, with the same size and date. But each one is there only once."""
    if not has_inode_numbers:
        simulate_inodes(monkeypatch, lambda number: 0)
    scan(db, tmp_path, "usb", {"old/a.jpg": "a", "b.jpg": "b", "c.jpg": "c"})
    scan(db, tmp_path, "pool", {"photos/b.jpg": "b"})
    (tmp_path / "usb/old").rename(tmp_path / "pool/photos/old")
    (tmp_path / "usb/old").symlink_to(tmp_path / "pool/photos/old")
    scan_tree(db, tmp_path / "pool", "pool")  # and the catalog doesn't know yet that it isn't on the other disk anymore
    pool = require_root(db, "pool")
    report = check_coverage(db, pool, "photos")
    assert (labels(report.uncovered), report.covered_count) == (["pool:photos/old/a.jpg"], 1)
    reason = "probably the same file, reached in another way, not a copy"
    if not has_inode_numbers:
        reason = "the copy is gone or has changed since the last scan"  # the next scan of the other disk will say so, too
    assert report.uncovered[0].note == f"{reason}: usb:old/a.jpg"
    assert [file.file.label for file in plan_cleanup(db, pool, "photos").files] == ["pool:photos/b.jpg"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_copy_that_could_not_be_read_anymore_is_no_copy(db, tmp_path):
    scan(db, tmp_path, "laptop", {"a.jpg": "a", "sub/b.jpg": "b", "c.jpg": "c"})
    copy_folder(tmp_path / "laptop", tmp_path / "backup")
    scan_tree(db, tmp_path / "backup", "backup")
    laptop = require_root(db, "laptop")
    assert check_coverage(db, laptop, "").is_covered

    # The files are still there, with the same size and time. But a verify finds that they are unreadable. (An ordinary scan after
    # that doesn't change anything: see test_scan.py.)
    (tmp_path / "backup/a.jpg").chmod(0)
    (tmp_path / "backup/sub").chmod(0)
    try:
        scan_tree(db, tmp_path / "backup", "backup", verify=True)
        for look_at_disks in (True, False):
            report = check_coverage(db, laptop, "", look_at_disks=look_at_disks)
            assert labels(report.uncovered) == ["laptop:a.jpg", "laptop:sub/b.jpg"]
            assert report.uncovered[0].note == "the last scan could not read the copy: backup:a.jpg"
        assert labels(files_without_copy_in_other_roots(db, laptop)) == ["laptop:a.jpg", "laptop:sub/b.jpg"]
        assert labels(files_without_copy_in_other_roots(db, laptop, ["backup"])) == ["laptop:a.jpg", "laptop:sub/b.jpg"]
    finally:
        (tmp_path / "backup/sub").chmod(0o755)


def test_same_files_reached_in_another_way_are_no_copies_even_if_much_has_changed_since(db, tmp_path):
    # A share was scanned over SSH some time ago, and now as a network disk. In between, a quarter of
    # it was changed, so the two roots don't look alike anymore. Each single file still does.
    scan(db, tmp_path, "share", {f"keep/{n}.jpg": f"k{n}" for n in range(30)} | {f"busy/{n}.txt": f"b{n}" for n in range(10)})
    db.execute("UPDATE root SET path = '/share', host = 'ssh://nas', name = 'over-ssh'")
    db.commit()
    write_files(tmp_path / "share", {f"busy/{n}.txt": f"changed {n}" for n in range(10)})
    assert scan_tree(db, tmp_path / "share", "as-disk").notes == ()  # no warning about it

    as_disk = require_root(db, "as-disk")
    report = check_coverage(db, as_disk, "keep")
    assert len(report.uncovered) == 30
    assert report.uncovered[0].note == "probably the same file, reached in another way, not a copy: over-ssh:keep/0.jpg"
    assert len(files_without_copy_in_other_roots(db, as_disk)) == 40
    assert not check_coverage(db, require_root(db, "over-ssh"), "keep").is_covered  # the other way round, too
    assert check_coverage(db, as_disk, "keep", copy_roots=["over-ssh"]).is_covered  # if the user knows better


def test_hard_links_in_another_root_keep_the_content(db, tmp_path):
    # They have the same inode number, too. But here, it can be seen that these are two names of a file.
    write_files(tmp_path, {"a/x/1.jpg": "1", "b/2.jpg": "2"} | {f"a/{n}.txt": f"a{n}" for n in range(10)})
    os.link(tmp_path / "a/x/1.jpg", tmp_path / "b/1.jpg")
    scan_tree(db, tmp_path / "a", "a")
    scan_tree(db, tmp_path / "b", "b")
    a = require_root(db, "a")
    assert check_coverage(db, a, "x").is_covered
    assert not check_coverage(db, a, "x", look_at_disks=False).is_covered  # without looking, it isn't certain
    # Deleting one name loses nothing. But if the disk fails, both are gone: it is no backup.
    assert "a:x/1.jpg" in labels(files_without_copy_in_other_roots(db, a))


def test_root_that_was_deleted_holds_no_copies(db, tmp_path):
    scan(db, tmp_path, "old-copy", {"a.jpg": "a"})
    copy_folder(tmp_path / "old-copy", tmp_path / "photos")
    scan_tree(db, tmp_path / "photos", "photos")
    photos = require_root(db, "photos")
    assert check_coverage(db, require_root(db, "old-copy"), "").is_covered
    shutil.rmtree(tmp_path / "old-copy")  # as the answer allowed

    [file] = check_coverage(db, photos, "").uncovered
    assert file.note == "the folder of old-copy doesn't exist anymore: old-copy:a.jpg"
    assert labels(files_without_copy_in_other_roots(db, photos)) == ["photos:a.jpg"]
    for doubts in (doubts_about_losses(db), doubts_about_backups(db, photos)):
        assert "The folder of old-copy can't be found anymore" in doubts[0]
    with pytest.raises(HashtrailError, match="doesn't exist anymore"):
        check_coverage(db, require_root(db, "old-copy"), "")


def test_copies_on_a_disk_that_is_not_connected_count_but_only_according_to_the_last_scan(db, tmp_path):
    scan(db, tmp_path, "laptop", {"a.jpg": "a"})
    copy_folder(tmp_path / "laptop", tmp_path / "disks/usb/Photos")
    scan_tree(db, tmp_path / "disks/usb/Photos", "usb")
    laptop = require_root(db, "laptop")
    assert check_coverage(db, laptop, "").tone == "good"
    unplug(tmp_path / "disks/usb")
    report = check_coverage(db, laptop, "")
    assert (report.is_covered, report.was_checked_completely, report.tone) == (True, False, "neutral")
    assert files_without_copy_in_other_roots(db, laptop) == []
    assert doubts_about_losses(db) == doubts_about_backups(db, laptop) == []


def test_files_that_scans_skip_now_may_not_be_lost(db, tmp_path):
    scan(db, tmp_path, "pool", {"a.txt": "a", "b.raw": "raw", "c.txt": "c", "copy of c.raw": "c", "d.txt": "d"})
    (tmp_path / "pool/c.txt").unlink()  # its content may still be in the raw file, which is skipped from now on
    (tmp_path / "pool/d.txt").unlink()
    scan_tree(db, tmp_path / "pool", "pool", also_exclude=["*.raw"])
    lost = {content.last_location.path: content.may_be_skipped for content in find_lost_contents(db)}
    assert lost == {"b.raw": True, "c.txt": True, "d.txt": False}


def test_copies_are_found_however_the_disk_writes_their_names(db, tmp_path, monkeypatch):
    # On Linux, "Ü" as one character and as "U" with dots are different names. The catalog always writes
    # it the first way. (A Mac finds the file either way, so here that has to be switched off.)
    decomposed = unicodedata.normalize("NFD", "Übung/Öl.txt")
    write_files(tmp_path / "pool", {"old/a.txt": "oil", decomposed: "oil"})
    scan_tree(db, tmp_path / "pool", "pool")
    real_lstat, real_lexists = os.lstat, os.path.lexists

    def is_written_like_on_the_disk(path) -> bool:
        return unicodedata.normalize("NFD", str(path)) == str(path)

    def lstat_like_linux(path, **options):
        if not is_written_like_on_the_disk(path):
            raise FileNotFoundError(path)
        return real_lstat(path, **options)

    monkeypatch.setattr(os, "lstat", lstat_like_linux)
    monkeypatch.setattr(os.path, "lexists", lambda path: is_written_like_on_the_disk(path) and real_lexists(path))
    assert check_coverage(db, require_root(db, "pool"), "old").is_covered
    shutil.rmtree(tmp_path / "pool" / Path(decomposed).parent)
    assert not check_coverage(db, require_root(db, "pool"), "old").is_covered


@pytest.mark.skipif(not hasattr(os, "chflags"), reason="only on a Mac")
@pytest.mark.parametrize("bin_name", [*FOLDERS_THAT_DO_NOT_LAST, ".Trash-1000", ".SNAPSHOT/hourly.0", "home/me/.local/share/Trash/files"])
@pytest.mark.parametrize("is_root", [True, False])
def test_copy_in_a_recycle_bin_is_no_copy(db, tmp_path, bin_name, is_root):
    """It is gone as soon as somebody empties the bin. Usually, scans skip the most common ones. But it can be a root itself."""
    write_files(tmp_path, {"old/a.jpg": "photo", f"nas/{bin_name}/501/a.jpg": "photo"})
    scan_tree(db, tmp_path / "old", "old")
    scan_tree(db, tmp_path / "nas" / (bin_name if is_root else ""), "nas", use_default_excludes=False)
    old = require_root(db, "old")
    for copy_roots in ([], ["nas"]):
        report = check_coverage(db, old, "", copy_roots)
        assert not report.is_covered and "it is in a recycle bin, a snapshot or a cache" in report.uncovered[0].note
        assert len(files_without_copy_in_other_roots(db, old, copy_roots)) == 1
    [file] = plan_cleanup(db, old, "").left_alone
    assert "it is in a recycle bin, a snapshot or a cache" in file.note
    states = {it.location.root_name: it.state for it in sightings_of_content(db, sha256("photo"))}
    assert states == {"old": THERE, "nas": IN_BIN}
    nas = require_root(db, "nas")  # the other way round, all is well: the bin can be emptied
    assert check_coverage(db, nas, "").is_covered and files_without_copy_in_other_roots(db, nas) == []


def test_folders_that_only_have_similar_names_last(db, tmp_path):
    places = ["Trash", "Caches", "share/Trash", "Recycle", "my.snapshots", "snapshot", "x.cache", "2026-12-24-120000", "2026-12-24.backup"]
    scan(db, tmp_path, "nas", {f"{place}/a.jpg": place for place in places})
    scan(db, tmp_path, "usb", {f"{number}.jpg": place for number, place in enumerate(places)})
    assert check_coverage(db, require_root(db, "usb"), "").tone == "good"


@pytest.mark.parametrize("place", ["Backups.backupdb/Mac/2019-12-24-120000/Disk", "2026-12-24-120000.backup/Data", "2026-12-24-120000.previous"])
def test_backup_of_time_machine_does_not_last_either(db, tmp_path, place):
    """It deletes the oldest ones by itself. Until then, it is a good backup, but not if the file is deleted from the Mac."""
    scan(db, tmp_path, "mac", {"old/a.jpg": "photo"})
    scan(db, tmp_path, "tm", {f"{place}/old/a.jpg": "photo"})
    mac = require_root(db, "mac")
    [file] = check_coverage(db, mac, "old").uncovered
    assert "it is in a backup of Time Machine, which deletes the oldest ones by itself" in file.note
    report = check_coverage(db, mac, "old", ["tm"])  # if the user knows better: maybe that disk isn't used anymore
    assert (report.tone, report.is_covered) == ("neutral", True) and "gone there some day, too" in report.remarks[0]
    assert plan_cleanup(db, mac, "").files == ()
    assert files_without_copy_in_other_roots(db, mac) == []  # if the disk of the Mac breaks, it is there


@pytest.mark.skipif(not hasattr(os, "chflags"), reason="only on a Mac")
def test_copy_that_is_only_in_the_cloud_is_no_copy(db, tmp_path, monkeypatch):
    # A Mac can remove the content of a file from its disk, and leave it in iCloud. The file still looks the same.
    simulate_cloud(monkeypatch)
    scan(db, tmp_path, "pool", {"old/a.jpg": "a", "new/a.jpg": "a"})
    pool = require_root(db, "pool")
    assert check_coverage(db, pool, "old").is_covered
    move_to_cloud(tmp_path / "pool/new/a.jpg")
    [file] = check_coverage(db, pool, "old").uncovered
    assert file.note == "the copy is only in the cloud, not on this Mac: pool:new/a.jpg"


def test_file_that_was_replaced_since_the_last_scan_is_noticed(db, tmp_path):
    # By a program that keeps the time, and here the size is the same, too. The catalog knows the content before.
    scan(db, tmp_path, "pool", {"old/a.jpg": "a", "old/b.jpg": "b", "new/a.jpg": "a", "new/b.jpg": "b"})
    pool = require_root(db, "pool")
    write_files(tmp_path / "pool", {"tmp1": "A", "tmp2": "B"})
    (tmp_path / "pool/tmp1").rename(tmp_path / "pool/old/a.jpg")
    report = check_coverage(db, pool, "old")
    assert (report.changed_since_scan, report.is_covered) == (["old/a.jpg"], False)
    (tmp_path / "pool/tmp2").rename(tmp_path / "pool/new/b.jpg")
    [file] = check_coverage(db, pool, "old").uncovered
    assert file.note == "the copy is gone or has changed since the last scan: pool:new/b.jpg"


def test_disk_that_gives_other_numbers_each_time_it_is_mounted(db, tmp_path, monkeypatch):
    """Some network disks do that. Then a new inode number is no sign that a file was replaced."""
    offset = [0]
    simulate_inodes(monkeypatch, lambda inode: inode + offset[0])
    folder = tmp_path / "nas"
    files = {f"{number}.jpg": f"photo {number}" for number in range(9)}
    write_files(folder / "old", files)
    write_files(folder / "new", files)
    write_files(tmp_path / "usb", {"1.jpg": "photo 1"})
    scan_tree(db, folder, "nas")
    nas = require_root(db, "nas")
    assert check_coverage(db, nas, "old").tone == "good"
    offset[0] = 1000
    report = check_coverage(db, nas, "old")
    assert report.tone == "good" and report.changed_since_scan == []

    # On a disk that keeps its numbers, a single file with another number has been replaced.
    offset[0] = 0
    for place in ("old/1.jpg", "new/2.jpg"):
        write_files(folder, {"another": "PHOTO 1"})
        (folder / "another").rename(folder / place)
    report = check_coverage(db, nas, "old")
    assert report.changed_since_scan == ["old/1.jpg"] and labels(report.uncovered) == ["nas:old/2.jpg"]

    # With only a few files, that can't be told. Then it's better to be careful.
    scan_tree(db, tmp_path / "usb", "usb")
    assert check_coverage(db, require_root(db, "usb"), "").is_covered
    offset[0] = 1000
    assert check_coverage(db, require_root(db, "usb"), "").changed_since_scan == ["1.jpg"]
