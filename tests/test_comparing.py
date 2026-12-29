"""Tests of comparing two folders."""

import json
import os
import random

import pytest
from typer.testing import CliRunner

from hashtrail.analysis.comparing import (
    DIFFERENT,
    KINDS,
    MOVED,
    ONLY_IN_A,
    ONLY_IN_B,
    Comparison,
    compare_folders,
    some_of_each_kind,
)
from hashtrail.catalog.roots import require_root
from hashtrail.cli import app
from hashtrail.errors import HashtrailError
from hashtrail.importing.manifest import import_manifests
from hashtrail.scan.results import ScanCancelled
from hashtrail.scan.targets import resolve_location

from helpers import copy_folder, scan_tree, sha256, unplug, write_files


def scan(db, tmp_path, **roots: dict[str, str]) -> None:
    for name, files in roots.items():
        write_files(tmp_path / name, files)
        scan_tree(db, tmp_path / name, name)


def compare(db, a: str, b: str, **options) -> Comparison:
    return compare_folders(db, *resolve_location(db, a), *resolve_location(db, b), **options)


def listed(comparison: Comparison) -> list[tuple]:
    return [(it.kind, it.path_a, it.path_b) for it in comparison.differences]


def test_file_that_is_listed_in_both_folders_but_is_only_there_once(db, tmp_path):
    write_files(tmp_path / "usb", {"a/1.jpg": "one", "a/2.jpg": "two", "x": "x"})
    scan_tree(db, tmp_path / "usb", "usb")
    (tmp_path / "usb/a").rename(tmp_path / "usb/b")
    scan_tree(db, tmp_path / "usb", "usb")
    db.execute("UPDATE file_version SET removed_in_scan_id = NULL")  # as version 1.0.0 left it if the scan was stopped
    usb = require_root(db, "usb")
    [doubt] = compare_folders(db, usb, "a", usb, "b").doubts
    assert doubt.startswith("2 files in A are the same ones on the disk as in B, not copies.") and doubt.endswith("Scan usb again.")
    db.execute("UPDATE file_version SET links = 2")  # these are hard links: both names are there
    assert compare_folders(db, usb, "a", usb, "b").doubts == []


def test_every_kind_of_difference(db, tmp_path):
    scan(
        db,
        tmp_path,
        nas={"P/same": "s", "P/x/old name": "moved", "P/edited": "before", "P/mine": "a" * 10, "outside": "no matter"},
        usb={"same": "s", "new name": "moved", "edited": "after!", "yours": "b"},
    )
    result = compare(db, "nas:P", "usb:")
    assert listed(result) == [
        (ONLY_IN_A, "mine", None),
        (ONLY_IN_B, None, "yours"),
        (DIFFERENT, "edited", "edited"),
        (MOVED, "x/old name", "new name"),
    ]
    assert result.verdict == "Both have something that the other one doesn't have: A 2 contents, B 2 contents."
    assert result.describe() == (
        "Files: 1 the same, 1 only in A (10 B), 1 only in B (1 B), 1 different, 1 in another place. Of those that are different, "
        "1 in A and 1 in B have a content that the other folder has nowhere, so they are listed as “only in …”, too."
    )


def test_different_files_with_the_same_name_are_also_only_in_one_folder(db, tmp_path):
    # Cameras give the same names again and again. Before, the list "only in A" was empty, as if A had nothing of its own.
    scan(
        db,
        tmp_path,
        a={"IMG_1": "a1", "IMG_2": "a2", "IMG_3": "b4", "empty": ""},
        b={"IMG_1": "b1", "IMG_2": "b2", "IMG_3": "b3", "IMG_4": "b4", "empty": "full"},
    )
    result = compare(db, "a:", "b:")
    assert {it.kind for it in result.differences if it.path_a} == {DIFFERENT, MOVED}
    assert result.contents_only_in_a == 2 and result.contents_only_in_b == 4

    def in_list(kind: str) -> list[str]:
        return [it.path for it in result.differences if it.belongs_to(kind)]

    assert in_list(ONLY_IN_A) == ["IMG_1", "IMG_2"]  # B has the photo of IMG_3 as IMG_4, and nobody misses an empty file
    assert in_list(ONLY_IN_B) == ["IMG_1", "IMG_2", "IMG_3", "empty"]
    assert in_list(DIFFERENT) == ["IMG_1", "IMG_2", "IMG_3", "empty"]
    assert "2 in A and 4 in B have a content that the other folder has nowhere" in result.describe()


def test_no_kind_disappears_if_there_are_too_many_differences(db, tmp_path):
    # Before, only the first ones were listed: all of them files that are only in A.
    a = {f"a{number:02}": f"a{number}" for number in range(40)} | {"x/moved": "m", "same name": "one"}
    scan(db, tmp_path, a=a, b={"b1": "b1", "b2": "b2", "moved": "m", "same name": "other"})
    differences = compare(db, "a:", "b:").differences
    some = some_of_each_kind(differences, 10)
    assert [it.kind for it in some] == [ONLY_IN_A] * 6 + [ONLY_IN_B] * 2 + [DIFFERENT, MOVED]
    assert some_of_each_kind(differences, 1000) == differences and some_of_each_kind([], 5) == []
    for limit in range(len(differences) + 2):
        some = some_of_each_kind(differences, limit)
        assert len(some) == min(limit, len(differences)) and some == [it for it in differences if it in some]
        assert limit < len(KINDS) or {it.kind for it in some} == set(KINDS)


def test_verdicts(db, tmp_path):
    scan(db, tmp_path, a={"x": "x", "y": "y"}, b={"x": "x", "y": "y"}, c={"x": "x", "sub/y": "y"}, d={"x": "x"}, e={"x": "x", "y": "y", "empty": ""})
    assert compare(db, "a:", "b:").verdict == "A and B are the same: 2 files, all in the same places." and compare(db, "a:", "b:").are_same
    assert "the same contents, but not everything is in the same place" in compare(db, "a:", "c:").verdict
    assert compare(db, "d:", "a:").verdict == "All of A is also in B. B has 1 content more."
    assert compare(db, "a:", "d:").verdict == "All of B is also in A. A has 1 content more."
    with_empty = compare(db, "a:", "e:")
    assert listed(with_empty) == [(ONLY_IN_B, None, "empty")] and not with_empty.are_same and not with_empty.contents_only_in_b


def test_several_copies_of_one_content(db, tmp_path):
    scan(db, tmp_path, a={"1": "x", "2": "x", "3": "x"}, b={"3": "x", "4": "x"})
    assert listed(compare(db, "a:", "b:")) == [(MOVED, "1", "4"), (MOVED, "2", "3")]  # nothing is missing
    assert listed(compare(db, "b:", "a:")) == [(MOVED, "3", "2"), (MOVED, "4", "1")]


def reach_in_another_way(db, name: str, other_name: str) -> None:
    """Let the files of a root have the inode numbers of the same files in another one, as if a share was mounted twice."""
    inodes = {
        content: inode
        for content, inode in db.execute(
            "SELECT v.content_id, v.inode FROM file_version v JOIN folder f ON f.id = v.folder_id JOIN root r ON r.id = f.root_id"
            " WHERE r.name = ?", (other_name,),
        )
    }  # fmt: skip
    for content, inode in inodes.items():
        db.execute(
            "UPDATE file_version SET inode = ? WHERE content_id = ? AND folder_id IN"
            " (SELECT f.id FROM folder f JOIN root r ON r.id = f.root_id WHERE r.name = ?)", (inode, content, name),
        )  # fmt: skip
    db.commit()


def test_one_folder_reached_in_two_ways(db, tmp_path):
    """Whoever deletes one of two folders that are "the same" must not lose both."""
    files = {f"P/{number}": f"content {number}" for number in range(10)}
    scan(db, tmp_path, nas=files)
    copy_folder(tmp_path / "nas", tmp_path / "share")
    scan_tree(db, tmp_path / "share", "share")
    assert not compare(db, "nas:", "share:").doubts  # real copies
    reach_in_another_way(db, "share", "nas")
    result = compare(db, "nas:", "share:")
    assert result.are_same and "one and the same folder" in result.doubts[0]
    # Also if the roots have much else in them, so that they don't look alike as a whole.
    scan(db, tmp_path, nas=files | {f"mine {number}": f"mine {number}" for number in range(50)})
    scan(db, tmp_path, share=files | {f"yours {number}": f"yours {number}" for number in range(50)})
    reach_in_another_way(db, "share", "nas")
    assert "one and the same folder" in compare(db, "nas:P", "share:P").doubts[0]


def test_folder_that_is_only_in_an_imported_list(db, tmp_path):
    scan(db, tmp_path, usb={"a": "a", "b": "b"})
    (tmp_path / "list").write_text("".join(f"{sha256(name).hex()}  /old/{name}\n" for name in "ab"))
    import_manifests(db, "old", [tmp_path / "list"], "/old")
    result = compare(db, "usb:", "old:")
    assert result.are_same and result.doubts[0].startswith("2 files in B are only known from an imported list")


def test_folders_that_cannot_be_compared(db, tmp_path):
    scan(db, tmp_path, a={"x/y/1": "1", "z/1": "1"})
    for one, other in (("a:", "a:x"), ("a:x/y", "a:x"), ("a:x", "a:x")):
        with pytest.raises(HashtrailError, match="one of them is in the other one"):
            compare(db, one, other)
    with pytest.raises(HashtrailError, match="has no files in a:missing"):
        compare(db, "a:x", "a:missing")
    assert compare(db, "a:x/y", "a:z").are_same
    with pytest.raises(ScanCancelled):
        compare(db, "a:x", "a:z", should_stop=lambda: True)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_names_that_scans_skip_can_be_what_is_different(db, tmp_path):
    """The answer was "A and B are the same", in green, although a photo was only in A, and scans of A skip it."""
    write_files(tmp_path, {"a/x/1.jpg": "1", "a/x/1.raw": "only here", "b/x/1.jpg": "1"})
    scan_tree(db, tmp_path / "a", "a", also_exclude=["*.raw"])
    scan_tree(db, tmp_path / "b", "b")
    made = compare_folders(db, require_root(db, "a"), "x", require_root(db, "b"), "x")
    assert made.are_same and made.doubts == ["Scans of a skip *.raw, so nobody knows whether there are such files in a:x."]


def test_disks_that_are_not_connected_and_files_that_are_not_readable(db, tmp_path):
    scan(db, tmp_path, a={"1": "1"})
    write_files(tmp_path / "disks/usb", {"1": "1", "secret": "s"})
    (tmp_path / "disks/usb/secret").chmod(0)
    scan_tree(db, tmp_path / "disks/usb", "usb")
    unplug(tmp_path / "disks/usb")
    result = compare(db, "a:", "usb:")
    assert result.are_same and "secret" in result.doubts[0]


@pytest.mark.parametrize("seed", range(25))
def test_against_the_files_themselves(db, tmp_path, seed):
    """Whatever is in two folders: each file is mentioned exactly as it is."""
    rng = random.Random(seed)
    for root in ("a", "b"):
        scan(db, tmp_path, **{root: {f"{rng.choice(['', 'x/', 'x/y/'])}{rng.randrange(9)}": f"content {rng.randrange(8)}" for _ in range(12)}})
    files = {root: {p.relative_to(tmp_path / root).as_posix(): p.read_text() for p in (tmp_path / root).rglob("*") if p.is_file()} for root in "ab"}
    result = compare(db, "a:", "b:")
    mentioned = {"a": set(), "b": set()}
    for it in result.differences:
        for root, path in (("a", it.path_a), ("b", it.path_b)):
            mentioned[root] |= {path} - {None}
        if it.kind == ONLY_IN_A:
            assert it.path_b is None and files["a"][it.path_a] not in files["b"].values()
        elif it.kind == ONLY_IN_B:
            assert it.path_a is None and files["b"][it.path_b] not in files["a"].values()
        elif it.kind == DIFFERENT:
            assert it.path_a == it.path_b and files["a"][it.path_a] != files["b"][it.path_b]
            assert it.belongs_to(ONLY_IN_A) == (files["a"][it.path_a] not in files["b"].values())
            assert it.belongs_to(ONLY_IN_B) == (files["b"][it.path_b] not in files["a"].values())
        else:
            assert it.path_a != it.path_b and files["a"][it.path_a] == files["b"][it.path_b]
    same = {path for path in files["a"].keys() & files["b"].keys() if files["a"][path] == files["b"][path]}
    assert result.same_count == len(same)
    for root in "ab":  # nothing is left out
        assert mentioned[root] | same == files[root].keys()
    assert result.contents_only_in_a == len(set(files["a"].values()) - set(files["b"].values()))
    assert result.contents_only_in_b == len(set(files["b"].values()) - set(files["a"].values()))
    # The lists show exactly what the answer counts.
    assert {files["a"][it.path_a] for it in result.differences if it.belongs_to(ONLY_IN_A)} == set(files["a"].values()) - set(files["b"].values())
    assert {files["b"][it.path_b] for it in result.differences if it.belongs_to(ONLY_IN_B)} == set(files["b"].values()) - set(files["a"].values())


def test_command(tmp_path):
    def run(*arguments, exit_code=0):
        result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), *arguments])
        assert result.exit_code == exit_code, result.output
        return result.stdout

    for name, files in {"a": {"x": "x", "y": "y", "z": "1"}, "b": {"x": "x", "sub/y": "y", "z": "2"}, "c": {"x": "x"}, "d": {"x": "x"}}.items():
        write_files(tmp_path / name, files)
        run("scan", str(tmp_path / name))
    assert "A and B are the same" in run("compare", "c", str(tmp_path / "d"))
    answer = run("compare", "a", "b", exit_code=1)
    assert "A is a:/" in answer and "sub/y" in answer and "1 different" in answer
    assert "sub/y" not in run("compare", "a", "b", "--only", "different", exit_code=1)
    assert json.loads(run("compare", "a", "b", "-f", "json", "--only", "moved", exit_code=1)) == [
        {"kind": "in another place", "path_a": "y", "path_b": "sub/y", "size_a": 1, "size_b": 1}
    ]
    assert "1 of 2 are shown, some of each kind (--limit 0 shows all)" in run("compare", "a", "b", "--limit", "1", exit_code=1)
    for only in "ab":  # z is different, and nowhere in the other folder
        assert [row["path_a"] for row in json.loads(run("compare", "a", "b", "-f", "json", "--only", only, exit_code=1))] == ["z"]
    # "compare a b && rm -r b" would delete the only copy if both are one folder, reached in two ways.
    write_files(tmp_path / "a", {"y2": "y2", "z2": "z2"})  # enough files to see that
    run("scan", str(tmp_path / "a"))
    (tmp_path / "a").rename(tmp_path / "a again")
    run("scan", str(tmp_path / "a again"), "--root", "e")
    assert "both are gone!" in run("compare", "a", "e", exit_code=3)
