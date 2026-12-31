"""Tests of the list of folders that waste the most space. (Compared with a simple calculation in test_against_brute_force.py.)"""

import json
import os

import pytest
from typer.testing import CliRunner

from hashtrail.analysis.duplicates import find_duplicates
from hashtrail.analysis.wasted_space import find_wasteful_folders
from hashtrail.cli import app
from hashtrail.importing.manifest import import_manifests
from hashtrail.scan.results import ScanCancelled

from helpers import scan_tree, sha256, write_files


def scan(db, tmp_path, **roots: dict[str, str]) -> None:
    for name, files in roots.items():
        write_files(tmp_path / name, files)
        scan_tree(db, tmp_path / name, name)


def found(db, **options) -> dict[str, tuple[int, int]]:
    """{folder: (files, bytes) that could go}"""
    return {folder.location.label: (folder.wasted_files, folder.wasted_bytes) for folder in find_wasteful_folders(db, **options)}


def test_folders_that_say_the_most(db, tmp_path):
    photos = {f"{year}/{month}/{number}": f"{year} {month} {number}" for year in (2020, 2021) for month in (1, 2) for number in range(5)}
    scan(
        db,
        tmp_path,
        nas={**{f"Photos/{path}": content for path, content in photos.items()}, **{f"Films/{n}": "f" * 50 * n for n in range(1, 9)}},
        usb={**{f"disk/old backup/{path}": content for path, content in photos.items()}, "disk/mine": "m" * 500, "x/a": "a", "x/b": "a"},
    )
    listed = found(db)
    # All of it could go: then the folder itself is listed, not each month. And not "usb" or "usb:disk", where it lies.
    assert list(listed) == ["nas:Photos", "usb:disk/old backup"] and set(listed.values()) == {(20, 20 * len("2020 1 1"))}
    assert found(db, root_names=["usb"]) == {"usb:x": (1, 1)}  # the only ones that are twice in there
    assert found(db, across_roots=True).keys() == {"nas:Photos", "usb:disk/old backup"}
    assert list(found(db, limit=1)) == ["nas:Photos"] and found(db, min_size=1000) == {}


def test_waste_that_is_all_over_a_folder(db, tmp_path):
    scan(db, tmp_path, nas={f"{number}/copy": "same content" for number in range(12)} | {"big": "b" * 5000})
    assert found(db) == {"nas:/": (11, 11 * len("same content"))}  # one of them stays


def test_hard_links_and_lists_waste_nothing(db, tmp_path):
    scan(db, tmp_path, nas={"a/x": "x", "b/y": "y"})
    (tmp_path / "nas/c").mkdir()
    os.link(tmp_path / "nas/a/x", tmp_path / "nas/c/x")
    scan_tree(db, tmp_path / "nas", "nas")
    (tmp_path / "list").write_text(f"{sha256('y').hex()}  /x/y\n")
    import_manifests(db, "old", [tmp_path / "list"], "/x")
    assert found(db) == {}
    scan(db, tmp_path, usb={"x": "x"})
    assert found(db) == {"usb:/": (1, 1), "nas:/": (1, 1)}  # not nas:a: the other name of this file is outside of it


def test_copies_in_different_roots_if_a_file_has_a_name_in_both(db, tmp_path):
    """As for `find_duplicates`: the content is in both roots, although the first name of each copy is in the same one."""
    scan(db, tmp_path, nas={"a": "x", "b": "x"}, usb={"y": "y"})
    os.link(tmp_path / "nas/a", tmp_path / "usb/a")
    scan_tree(db, tmp_path / "usb", "usb")
    [group] = find_duplicates(db, across_roots=True)
    assert (group.copies, group.root_count) == (2, 2)
    assert {folder.location.label: folder.wasted_files for folder in find_wasteful_folders(db, across_roots=True)} == {"nas:/": 1}


def test_search_can_be_stopped(db, tmp_path):
    scan(db, tmp_path, nas={"a": "x", "b": "x"})
    with pytest.raises(ScanCancelled):
        find_wasteful_folders(db, should_stop=lambda: True)


def test_command(tmp_path):
    def run(*arguments):
        result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), *arguments])
        assert result.exit_code == 0, result.output
        return result.stdout

    for name in ("nas", "usb"):
        write_files(tmp_path / name, {"Photos/a": "a" * 1500, name: name * 1000})
        run("scan", str(tmp_path / name))
    answer = run("dupes", "--by-folder")
    assert "nas:Photos" in answer and "usb:Photos" in answer and "All extra copies take 1.5 KB" in answer
    assert json.loads(run("dupes", "--by-folder", "-f", "json", "--limit", "1")) == [
        {"wasted": 1500, "share": 1.0, "files": 1, "folder": "nas:Photos", "size": 1500}
    ]
    assert "No duplicates found." in run("dupes", "--by-folder", "--min-size", "1MB")
