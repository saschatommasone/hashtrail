"""Tests for finding duplicate files in the catalog."""

import os

import pytest

from hashtrail.analysis.duplicates import find_duplicates, summarize_duplicates
from hashtrail.analysis.wasted_space import measure_waste
from hashtrail.catalog import roots

from helpers import scan_tree, write_files


def test_duplicates_are_grouped_and_ranked_by_wasted_space(db, tmp_path):
    folder = tmp_path / "a"
    write_files(
        folder,
        {
            "x.bin": "1" * 100,
            "sub/y.bin": "1" * 100,
            "z1.bin": "2" * 10,
            "z2.bin": "2" * 10,
            "z3.bin": "2" * 10,
            "single.bin": "3",
            "empty1": "",
            "empty2": "",
        },
    )
    scan_tree(db, folder.resolve(), "a")

    groups = find_duplicates(db)
    # Empty files are skipped by default (min_size=1).
    assert [(group.size, group.copies, group.wasted_bytes) for group in groups] == [(100, 2, 100), (10, 3, 20)]
    # Sorted by root, folder and name: the top folder ("") comes first.
    assert [location.label for location in groups[0].locations] == ["a:x.bin", "a:sub/y.bin"]
    assert groups[0].locations[1].disk_path == folder.resolve() / "sub/y.bin"

    assert summarize_duplicates(db).groups == 2
    assert summarize_duplicates(db).wasted_bytes == 120
    assert len(find_duplicates(db, limit=1)) == 1


def test_empty_files_that_are_left_out_are_counted(db, tmp_path):
    """Else, a folder and its copy have 15 files each, but only 14 contents exist more than once, and nobody knows why."""

    def empty_files(**filters) -> int:
        count = summarize_duplicates(db, **filters).empty_files
        left_out = len(find_duplicates(db, **{**filters, "min_size": 0})) - len(find_duplicates(db, **filters))
        assert (count > 0) == (left_out > 0)
        return count

    write_files(tmp_path, {"a/x.txt": "x", "a/.localized": "", "b/x.txt": "x", "b/.localized": "", "b/empty": "", "c/x.txt": "x", "c/empty": ""})
    scan_tree(db, tmp_path / "a", "a")
    assert empty_files() == 0  # one alone has no duplicate
    for name in ("b", "c"):
        scan_tree(db, tmp_path / name, name)
    assert empty_files() == empty_files(across_roots=True) == 4
    assert empty_files(root_names=["b"]) == 2 and empty_files(root_names=["b"], across_roots=True) == 0
    assert empty_files(root_names=["a", "c"]) == 2 and empty_files(root_names=["a"]) == 0
    assert summarize_duplicates(db, min_size=0).empty_files == 0  # they are in the list
    assert summarize_duplicates(db, min_size=1000).empty_files == 0  # nobody expects them there
    (tmp_path / "b/empty").unlink()
    (tmp_path / "c/empty").write_text("not anymore")
    for name in ("b", "c"):
        scan_tree(db, tmp_path / name, name)
    assert empty_files() == 2


def test_hardlinks_are_no_wasted_space(db, tmp_path):
    folder = tmp_path / "a"
    write_files(folder, {"x.bin": "data"})
    os.link(folder / "x.bin", folder / "hardlink.bin")
    scan_tree(db, folder.resolve(), "a")
    assert find_duplicates(db) == []


def test_one_file_that_is_listed_twice_is_no_duplicate(db, tmp_path):
    """Network disks don't tell that a file has several names. And version 1.0.0 listed a moved file twice if its scan was stopped."""
    folder = tmp_path / "a"
    write_files(folder, {"x.bin": "data"})
    os.link(folder / "x.bin", folder / "same file.bin")
    scan_tree(db, folder, "a")
    db.execute("UPDATE file_version SET links = 1")
    assert find_duplicates(db) == [] and summarize_duplicates(db).groups == 0
    assert [folder.wasted_files for folder in measure_waste(db)] == [0]
    write_files(folder, {"copy.bin": "data"})
    scan_tree(db, folder, "a")
    assert [group.copies for group in find_duplicates(db)] == [2] and [folder.wasted_files for folder in measure_waste(db)] == [1]


@pytest.mark.parametrize("where", ["same disk", "cloned disk", "another machine"])
def test_file_that_was_moved_to_another_root_is_no_duplicate(db, tmp_path, monkeypatch, where):
    """If only the new root is scanned after that, the file is listed in both. Elsewhere, the same inode number says nothing."""
    write_files(tmp_path, {"downloads/a.jpg": "pixels", "pictures/b.jpg": "b"})
    for name in ("downloads", "pictures"):
        scan_tree(db, tmp_path / name, name)
    (tmp_path / "downloads/a.jpg").rename(tmp_path / "pictures/a.jpg")
    scan_tree(db, tmp_path / "pictures", "pictures")
    if where == "cloned disk":
        monkeypatch.setattr(roots, "number_of_disk", lambda folder: folder)
    elif where == "another machine":  # its folder has a path that also exists here
        db.execute("UPDATE root SET host = 'ssh://nas' WHERE name = 'downloads'")
    copies = [] if where == "same disk" else [2]
    assert [group.copies for group in find_duplicates(db)] == [group.copies for group in find_duplicates(db, across_roots=True)] == copies
    assert summarize_duplicates(db).groups == len(copies)
    assert sum(folder.wasted_files for folder in measure_waste(db)) == 2 * len(copies)


def test_filters_by_size_and_root(db, tmp_path):
    write_files(tmp_path / "a", {"big.bin": "B" * 2000, "small.txt": "s"})
    write_files(tmp_path / "b", {"big-copy.bin": "B" * 2000, "small-copy.txt": "s", "q1": "q", "q2": "q"})
    scan_tree(db, (tmp_path / "a").resolve(), "a")
    scan_tree(db, (tmp_path / "b").resolve(), "b")

    assert [group.size for group in find_duplicates(db, min_size=1000)] == [2000]

    across = find_duplicates(db, across_roots=True)
    assert sorted(group.size for group in across) == [1, 2000]  # not the q pair, it's only in b
    assert all(group.root_count == 2 for group in across)

    only_b = find_duplicates(db, root_names=["b"])
    assert [sorted(location.path for location in group.locations) for group in only_b] == [["q1", "q2"]]
