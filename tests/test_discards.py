"""What was discarded on purpose: nobody has to miss it. But nothing else may disappear from the answers because of that."""

import json
import os
import random
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hashtrail import backups
from hashtrail.analysis import disk_risks
from hashtrail.analysis.backup_checks import describe_losses, files_without_copy_in_other_roots, find_lost_contents
from hashtrail.analysis.blind_spots import doubts_about_backups
from hashtrail.analysis.copying import plan_copying
from hashtrail.analysis.coverage import check_coverage, check_outside_folder
from hashtrail.analysis.discarding import mark_as_discarded, plan_discarding
from hashtrail.analysis.disk_risks import doubts_about_risks, doubts_about_same_disk, files_only_on, what_if_disks_die
from hashtrail.analysis.outside import read_outside_folder
from hashtrail.analysis.retiring import plan_retiring
from hashtrail.catalog.discards import contents_of, describe_mark, list_discards, take_back
from hashtrail.catalog.roots import forget_root, require_root
from hashtrail.cli import app
from hashtrail.errors import HashtrailError
from hashtrail.importing.manifest import import_manifests
from hashtrail.mounted_disks import DiskBehind
from hashtrail.timestamps import format_day, utc_now

from helpers import FIXED_MTIME, let_days_pass, scan_tree, set_mtime, sha256, write_files


def scan(db, tmp_path: Path, **roots: dict[str, str]) -> None:
    for name, files in roots.items():
        write_files(tmp_path / name, files)
        scan_tree(db, tmp_path / name, name, allow_mass_removal=True)


def delete(db, tmp_path: Path, *names: str) -> None:
    """Delete these files, e.g. "usb/old/a", and let a scan notice that."""
    for name in names:
        (tmp_path / name).unlink()
    for root in {name.partition("/")[0] for name in names}:
        scan_tree(db, tmp_path / root, root, allow_mass_removal=True)


def discard(db, what: str, **options):
    return mark_as_discarded(db, plan_discarding(db, what, **options))


def lost(db) -> dict[str, bool]:
    """{where it was: was it discarded on purpose?}"""
    return {content.last_location.label: content.is_discarded for content in find_lost_contents(db, include_changed=True)}


def places(plan) -> list[str]:
    return [content.place for content in plan.contents]


# --- lost files ------------------------------------------------------------------------------


def test_discarded_files_are_not_lost(db, tmp_path):
    scan(db, tmp_path, usb={"old/a": "a", "old/x/b": "b", "c": "c", "d": "d"})
    delete(db, tmp_path, "usb/old/a", "usb/old/x/b", "usb/c")
    plan = plan_discarding(db, "usb:old")
    assert places(plan) == ["usb:old/a", "usb:old/x/b"] and (plan.still_there, plan.remarks) == (0, [])
    assert plan.verdict == "2 contents (2 B) of usb:old will count as discarded on purpose."
    mark = mark_as_discarded(db, plan, "all\nblurred ")
    assert (mark.what, mark.note, mark.contents, mark.bytes) == ("usb:old", "all blurred", 2, 2)
    assert lost(db) == {"usb:old/a": True, "usb:old/x/b": True, "usb:c": False}
    listed, verdict, remarks = describe_losses(find_lost_contents(db, include_changed=True), False)
    assert [content.last_location.path for content in listed] == ["c"] and verdict == "1 content exists nowhere anymore."
    assert remarks == ["Not listed: 2 contents that you have discarded on purpose."]
    discard(db, "usb:c")
    assert describe_losses(find_lost_contents(db), False)[1] == "Nothing is lost, apart from what you have discarded on purpose."
    take_back(db, mark.id)
    assert lost(db) == {"usb:old/a": False, "usb:old/x/b": False, "usb:c": True}
    with pytest.raises(HashtrailError, match="was taken back already"):
        take_back(db, mark.id)


def test_copies_that_are_still_wanted_are_not_marked(db, tmp_path):
    """An old backup is thrown away. Most of its photos are also in the sorted folder. If one of those gets lost later, that is no purpose."""
    scan(db, tmp_path, usb={"backup/1": "1", "backup/2": "2", "backup/bad": "bad"}, nas={"Photos/1": "1", "Photos/2": "2"})
    plan = plan_discarding(db, "usb:backup")
    assert places(plan) == ["usb:backup/bad"] and (plan.elsewhere, plan.still_there) == (2, 1)
    assert plan.remarks[0].startswith("2 contents also exist somewhere else, e.g. usb:backup/1 in nas:Photos/1. They aren’t marked, because you may still want")
    assert plan.remarks[1].startswith("1 of them is still there. hashtrail deletes nothing")
    mark_as_discarded(db, plan)
    delete(db, tmp_path, "usb/backup/1", "usb/backup/2", "usb/backup/bad")
    assert lost(db) == {"usb:backup/bad": True}
    delete(db, tmp_path, "nas/Photos/1")
    assert lost(db) == {"usb:backup/bad": True, "nas:Photos/1": False}
    # Only if somebody says so.
    scan(db, tmp_path, usb={"more/2": "2"})
    assert plan_discarding(db, "usb:more").verdict == "There is nothing to mark: everything in usb:more also exists somewhere else."
    with pytest.raises(HashtrailError, match="nothing to mark"):
        discard(db, "usb:more")
    plan = plan_discarding(db, "usb:more", also_copies=True)
    assert places(plan) == ["usb:more/2"] and "You won't hear of it if the last copy gets lost." in plan.remarks[0]


def test_file_that_was_moved_and_got_lost_elsewhere_does_not_belong_to_the_folder(db, tmp_path):
    scan(db, tmp_path, usb={"old/a": "a", "old/b": "b"}, nas={"x": "x"})
    scan(db, tmp_path, nas={"Photos/a": "a"})
    delete(db, tmp_path, "usb/old/a", "usb/old/b")
    delete(db, tmp_path, "nas/Photos/a")
    assert places(plan_discarding(db, "usb:old")) == ["usb:old/b"]
    discard(db, "usb:old")
    assert lost(db) == {"usb:old/b": True, "nas:Photos/a": False}


def test_old_contents_of_changed_files_go_with_their_folder(db, tmp_path):
    scan(db, tmp_path, usb={"old/a": "first", "b": "first b"})
    scan(db, tmp_path, usb={"old/a": "second", "b": "second b"})
    assert places(plan_discarding(db, "usb:old/a")) == ["usb:old/a"] * 2
    discard(db, "usb:old")
    assert lost(db) == {"usb:old/a": True, "usb:b": False}


# --- hashes, and other ways to say what is meant ------------------------------------------------


def test_hashes(db, tmp_path):
    scan(db, tmp_path, usb={"a": "a", "b": "a", "empty": ""})
    whole = sha256("a").hex()
    plan = plan_discarding(db, whole[:9].upper())
    assert (plan.what, places(plan), plan.still_there) == (whole, ["usb:a"], 1)  # also with copies: a hash isn't about one place
    mark_as_discarded(db, plan)
    assert plan_discarding(db, whole).verdict.endswith("is marked as discarded on purpose already.")
    unknown = sha256("never seen").hex()
    assert contents_of(db, discard(db, unknown).id)[0].place == ""
    scan(db, tmp_path, usb={"new": "never seen"})  # it turns up later
    assert describe_mark(db, sha256("never seen")).startswith(f"You have discarded this content on purpose: {format_day(utc_now())}, {unknown}")
    assert [mark.still_there for mark in list_discards(db)] == [1, 1]
    for text, message in ((sha256("").hex(), "empty file"), ("00000000", "knows no content"), ("usb:nothing", "doesn't know usb:nothing"), ("nowhere:x", "nowhere")):
        with pytest.raises(HashtrailError, match=message):
            plan_discarding(db, text)


def test_hash_that_is_in_a_list_and_on_a_disk(db, tmp_path):
    """The plan only looked at one of the places, and that could be the list. Then it didn't say that the file is still there."""
    (tmp_path / "list").write_text(f"{sha256('a').hex()}  /old/a\n")
    import_manifests(db, "old", [tmp_path / "list"], "/old")
    scan(db, tmp_path, usb={"a": "a"})
    plan = plan_discarding(db, sha256("a").hex())
    assert (places(plan), plan.still_there) == (["usb:a"], 1)


def test_files_and_folders_that_are_not_in_the_catalog(db, tmp_path):
    scan(db, tmp_path, usb={"a": "a"})
    write_files(tmp_path / "downloads", {"x.jpg": "x"})
    plan = plan_discarding(db, str(tmp_path / "downloads/x.jpg"))
    assert [content.sha256 for content in plan.contents] == [sha256("x")] and plan.what.endswith("downloads/x.jpg")
    with pytest.raises(HashtrailError, match="Scan it first"):
        plan_discarding(db, str(tmp_path / "downloads"))
    assert places(plan_discarding(db, str(tmp_path / "usb/a"))) == ["usb:a"]


def test_files_of_an_imported_list(db, tmp_path):
    (tmp_path / "list").write_text("".join(f"{sha256(text).hex()}  /old/x/{text}\n" for text in ("a", "b")))
    import_manifests(db, "old", [tmp_path / "list"], "/old")
    scan(db, tmp_path, usb={"a": "a"})
    plan = plan_discarding(db, "old:x")
    assert places(plan) == ["old:x/b"] and plan.still_there == 0  # a list says nothing about today


# --- other answers ----------------------------------------------------------------------------


def test_folder_with_discarded_files_can_go_but_is_never_green(db, tmp_path):
    scan(db, tmp_path, usb={"old/a": "a", "old/bad": "bad"}, nas={"a": "a"})
    usb = require_root(db, "usb")
    assert check_coverage(db, usb, "old").tone == "bad"
    delete(db, tmp_path, "usb/old/bad")
    discard(db, "usb:old/bad")
    write_files(tmp_path / "card", {"y": "bad"})  # it turns up again
    report = check_outside_folder(db, read_outside_folder(db, (tmp_path / "card").resolve()))
    assert report.tone == "neutral" and report.verdict.endswith("but you have discarded all of it on purpose (1 file, 3 B).")
    write_files(tmp_path / "usb", {"old/another name": "bad"})
    scan_tree(db, tmp_path / "usb", "usb")
    report = check_coverage(db, usb, "old")
    assert (report.tone, report.is_covered, len(report.discarded)) == ("neutral", True, 1)
    assert report.verdict == "Everything in usb:old (2 files, 4 B) also exists somewhere else, apart from 1 file that you have discarded on purpose."
    assert "1 file (3 B) exists nowhere else, but you have discarded it on purpose, e.g. usb:old/another name (" in " ".join(report.remarks)
    assert "usb:old/bad)" in " ".join(report.remarks)
    plan = plan_copying(db, usb, "old", tmp_path / "nas")
    assert plan.files == () and plan.tone == "neutral" and plan.verdict.endswith("you have discarded on purpose (1 file).")
    # Another file that is only there still counts.
    write_files(tmp_path / "usb", {"old/new": "new"})
    scan_tree(db, tmp_path / "usb", "usb")
    assert check_coverage(db, usb, "old").verdict == "Don't delete usb:old: 1 of its 3 files can't be found anywhere else."
    plan = plan_copying(db, usb, "old", tmp_path / "nas")
    assert [file.file.path for file in plan.files] == ["old/new"] and "1 file that you have discarded on purpose isn’t in the list" in plan.remarks[-1]


def test_file_that_was_changed_since_then_was_not_discarded(db, tmp_path):
    """Its size and date are the same, so only its content tells. The user has never said that nobody needs the new one."""
    scan(db, tmp_path, usb={"old/bad": "bad"}, nas={"a": "a"})
    discard(db, "usb:old")
    usb = require_root(db, "usb")
    assert check_coverage(db, usb, "old").tone == "neutral"
    assert check_coverage(db, usb, "old", look_at_disks=False).verdict.startswith("According to the last scans, nothing in usb:old exists anywhere else")
    let_days_pass(db, 1)
    file = tmp_path / "usb/old/bad"
    date = file.stat().st_mtime_ns
    file.write_text("new")
    os.utime(file, ns=(date, date))
    report = check_coverage(db, usb, "old")
    assert (report.tone, report.changed_since_scan) == ("bad", ["old/bad"]) and report.verdict.startswith("Don't delete usb:old yet")
    write_files(tmp_path / "usb", {"old/new": "something else"})  # and neither was one that no scan has seen yet
    assert check_coverage(db, usb, "old").tone == "bad"


def test_lists_of_files_without_backup(db, tmp_path, monkeypatch):
    monkeypatch.setattr(disk_risks, "_disk_behind_root", lambda root: DiskBehind(root.name, root.name))
    scan(db, tmp_path, usb={"a": "a", "bad": "bad"}, nas={"a": "a"})
    usb = require_root(db, "usb")
    assert [file.location.path for file in files_without_copy_in_other_roots(db, usb)] == ["bad"] and doubts_about_backups(db, usb) == []
    discard(db, "usb:bad")
    assert files_without_copy_in_other_roots(db, usb) == []
    assert doubts_about_backups(db, usb) == ["1 file of usb has no backup, but isn’t listed: you have discarded it on purpose."]
    risks = what_if_disks_die(db)
    assert {risk.name: risk.only_here for risk in risks} == {"usb": 0, "nas": 0} and files_only_on(db, "usb") == []
    assert doubts_about_risks(db, risks) == ["1 content that you have discarded on purpose is only on one disk, too, but doesn’t count here."]
    plan = plan_retiring(db, "usb")
    assert (plan.can_go, plan.tone) == (True, "neutral") and "apart from 1 file that you have discarded on purpose" in plan.verdict
    assert "apart from 1 file that you have discarded on purpose" in plan.roots[0].state


def test_doubtful_copy_of_a_discarded_file_is_still_doubtful(db, tmp_path, monkeypatch):
    """It was thrown away, and is there again. It needs no copy, but "every file has a backup" isn't true without a word."""
    scan(db, tmp_path, usb={"a": "a"}, nas={"x": "x"})
    discard(db, "usb:a")
    scan(db, tmp_path, nas={"a": "a"})  # now it has a copy
    usb = require_root(db, "usb")

    def doubts(*others: str) -> list[str]:
        assert files_without_copy_in_other_roots(db, usb, others) == []
        return doubts_about_same_disk(db, usb, others) + doubts_about_backups(db, usb, others)

    monkeypatch.setattr(disk_risks, "_disk_behind_root", lambda root: DiskBehind(root.name, root.name))
    assert doubts() == []
    monkeypatch.setattr(disk_risks, "_disk_behind_root", lambda root: DiskBehind("the only disk", "the only disk"))
    assert doubts()[0].startswith("1 file of usb only has a copy on the same disk, in nas.") and len(doubts()) == 1
    monkeypatch.setattr(disk_risks, "_disk_behind_root", lambda root: DiskBehind(root.name, root.name))
    let_days_pass(db, 400)
    scan_tree(db, tmp_path / "usb", "usb")
    assert any(doubt.startswith("1 file of usb only has a copy where no scan has looked for a long time: nas") for doubt in doubts())
    (tmp_path / "list").write_text(f"{sha256('a').hex()}  /old/a\n")
    import_manifests(db, "old", [tmp_path / "list"], "/old")
    assert any(doubt.startswith("1 file of usb only counts as backed up because you have named old.") for doubt in doubts("old"))


def test_mark_stays_when_the_root_is_removed(db, tmp_path):
    scan(db, tmp_path, usb={"bad": "bad"}, nas={"a": "a"})
    discard(db, "usb:bad")
    forget_root(db, require_root(db, "usb"))
    assert db.execute("SELECT 1 FROM content WHERE sha256 = ?", (sha256("bad"),)).fetchone() is None  # the catalog has forgotten it
    write_files(tmp_path / "card", {"y": "bad"})
    assert len(check_outside_folder(db, read_outside_folder(db, (tmp_path / "card").resolve())).discarded) == 1
    scan(db, tmp_path, other={"a": "a", "bad": "bad"})
    assert len(check_coverage(db, require_root(db, "other"), "").discarded) == 1


# --- the catalog ------------------------------------------------------------------------------


def test_marks_are_never_lost_with_an_old_backup(db, tmp_path):
    scan(db, tmp_path, usb={"a": "a", "b": "b"})
    before = backups.back_up(db)
    mark = discard(db, "usb:a")
    assert backups._describe_content(db) != backups.read_status(tmp_path / "catalog.db").content  # so the next one is due
    after = backups.back_up(db)
    assert backups._has_everything(after, before) and not backups._has_everything(before, after)
    take_back(db, mark.id)
    last = backups.back_up(db)
    assert backups._has_everything(last, after)  # also what was taken back is still in there
    db.execute("DELETE FROM discarded_content")
    db.commit()
    assert not backups._has_everything(backups.back_up(db), last)


def test_backup_that_knows_when_a_mark_was_taken_back_stays(db, tmp_path):
    """After going back to an older backup, the mark counts again. Only the backup from before that still knows that it was taken back once."""
    scan(db, tmp_path, usb={"a": "a"})
    mark = discard(db, "usb:a")
    take_back(db, mark.id)
    before = backups.back_up(db)
    db.execute("UPDATE discard SET taken_back_at = NULL")  # what going back does
    db.commit()
    assert not backups._has_everything(backups.back_up(db), before)


def test_note_that_is_too_long(db, tmp_path):
    scan(db, tmp_path, usb={"a": "a"})
    with pytest.raises(HashtrailError, match="can have 200 characters"):
        mark_as_discarded(db, plan_discarding(db, "usb:a"), "x" * 201)
    assert list_discards(db) == []


# --- at random --------------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(40))
def test_only_what_was_marked_is_missing_in_the_list(db, tmp_path, seed):
    """Whatever is marked and taken back: every content that is gone is either listed or marked, and nothing is marked that still had a copy elsewhere."""
    rng, marks = random.Random(seed), {}  # number of the mark -> its contents
    names, texts = [f"{folder}/{number}" for folder in "abc" for number in range(3)], [f"text {number}" for number in range(8)]
    ever_seen: set[str] = set()
    date = FIXED_MTIME

    def there(root: str, folder: str = "") -> dict[str, str]:
        top = tmp_path / root
        found = {file.relative_to(top).as_posix(): file.read_text() for file in top.rglob("*") if file.is_file()}
        return {name: text for name, text in found.items() if not folder or name.startswith(f"{folder}/")}

    for _ in range(rng.randint(4, 14)):
        root, folder = rng.choice(["usb", "nas"]), rng.choice("abc")
        action = rng.choice(["save", "save", "delete", "delete", "mark", "mark", "mark hash", "take back"])
        if action == "save":
            for name in rng.sample(names, 3):
                write_files(tmp_path / root, {name: rng.choice(texts)})
                date += 1  # else, nobody could notice that it was changed: all texts have the same size
                set_mtime(tmp_path / root / name, date)
            scan_tree(db, tmp_path / root, root, allow_mass_removal=True)
            ever_seen |= set(there(root).values())
        elif action == "delete" and there(root):
            delete(db, tmp_path, *(f"{root}/{name}" for name in rng.sample(sorted(there(root)), rng.randint(1, len(there(root))))))
        elif action == "mark":
            marked = set().union(*marks.values())
            elsewhere = {text for other in ("usb", "nas") for name, text in there(other).items() if (other, name[0]) != (root, folder)}
            try:
                plan = plan_discarding(db, f"{root}:{folder}")
            except HashtrailError:
                continue
            contents = {next(text for text in texts if sha256(text) == content.sha256) for content in plan.contents}
            assert contents.isdisjoint(elsewhere) and contents.isdisjoint(marked)
            assert set(there(root, folder).values()) - elsewhere - marked <= contents
            if contents:
                marks[mark_as_discarded(db, plan).id] = contents
        elif action == "mark hash":
            text = rng.choice(texts)
            if text not in set().union(*marks.values()):
                marks[discard(db, sha256(text).hex()).id] = {text}
        elif action == "take back" and marks:
            number = rng.choice(sorted(marks))
            take_back(db, number)
            del marks[number]
        still_there = {text for name in ("usb", "nas") for text in there(name).values()}
        gone = {sha256(text): text in set().union(*marks.values()) for text in ever_seen - still_there}
        assert {content.sha256: content.is_discarded for content in find_lost_contents(db, include_changed=True)} == gone


# --- the command ------------------------------------------------------------------------------


def test_command(tmp_path):
    def run(*arguments, exit_code=0):
        result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), *map(str, arguments)], env={"COLUMNS": "200"})
        assert result.exit_code == exit_code, result.output
        return result.stdout

    write_files(tmp_path / "usb", {"old/a": "a", "old/b": "b", "c": "c"})
    write_files(tmp_path / "nas", {"a": "a"})
    for name in ("usb", "nas"):
        run("scan", tmp_path / name)
    assert "Nothing was discarded on purpose so far." in run("discard")
    answer = run("discard", "usb:old", sha256("c").hex()[:8], "--note", "blurred")
    assert "1 content (1 B) of usb:old counts as discarded on purpose now." in answer and "hashtrail discard --undo 1" in answer
    assert "1 content also exists somewhere else, e.g. usb:old/a in nas:a. It isn’t marked" in answer
    assert "blurred" in run("discard") and "usb:old" in run("discard")
    assert [(mark["number"], mark["contents"], mark["still_there"]) for mark in json.loads(run("discard", "-f", "json"))] == [(2, 1, 1), (1, 1, 1)]
    assert [content["place"] for content in json.loads(run("discard", "--show", "1", "-f", "json"))] == ["usb:old/b"]
    assert "apart from 1 file that you have discarded on purpose" in run("covered", "usb:old", exit_code=3)
    assert "You have discarded this content on purpose" in run("where", "usb:old/b")
    assert "will count" not in run("discard", "usb:old") and "There is nothing to mark" in run("discard", "usb:old")
    assert "usb:old doesn't count as discarded anymore (1 content)." in run("discard", "--undo", "1")
    run("covered", "usb:old", exit_code=1)
    for wrong in (["--note", "x"], ["usb:c", "--undo", "2"], ["--undo", "7"], ["usb:nothing"]):
        with pytest.raises(HashtrailError):
            CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), "discard", *wrong], catch_exceptions=False)
