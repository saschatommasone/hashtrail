"""Tests for what changed in a root between two scans."""

from hashtrail.analysis.changes import changes_between
from hashtrail.catalog.roots import require_root

from helpers import FIXED_MTIME, scan_tree, set_mtime, write_files


def kinds_and_paths(changes) -> list[tuple]:
    return [(change.kind, change.path, change.old_path) for change in changes]


def test_added_removed_modified_and_moved_files(db, tmp_path):
    folder = tmp_path / "tree"
    write_files(folder, {"keep.txt": "same", "edit.txt": "v1", "gone.txt": "bye", "move-me.txt": "moving"})
    first = scan_tree(db, folder.resolve())

    (folder / "edit.txt").write_text("v2")
    set_mtime(folder / "edit.txt", FIXED_MTIME + 5)
    (folder / "gone.txt").unlink()
    (folder / "sub").mkdir()
    (folder / "move-me.txt").rename(folder / "sub/moved.txt")
    write_files(folder, {"new.txt": "hello"})
    second = scan_tree(db, folder.resolve())

    changes = changes_between(db, require_root(db, "test").id, first.scan_id, second.scan_id)
    assert kinds_and_paths(changes) == [
        ("modified", "edit.txt", None),
        ("removed", "gone.txt", None),
        ("added", "new.txt", None),
        ("moved", "sub/moved.txt", "move-me.txt"),
    ]


def test_before_the_first_scan_everything_is_added(db, tmp_path):
    write_files(tmp_path / "tree", {"a.txt": "a", "b/c.txt": "c"})
    first = scan_tree(db, (tmp_path / "tree").resolve())
    changes = changes_between(db, require_root(db, "test").id, 0, first.scan_id)
    assert kinds_and_paths(changes) == [("added", "a.txt", None), ("added", "b/c.txt", None)]


def test_file_put_back_unchanged_is_no_change(db, tmp_path):
    folder = tmp_path / "tree"
    write_files(folder, {"a.txt": "a"})
    first = scan_tree(db, folder.resolve())
    (folder / "a.txt").unlink()
    scan_tree(db, folder.resolve(), allow_mass_removal=True)
    write_files(folder, {"a.txt": "a"})
    third = scan_tree(db, folder.resolve())

    root_id = require_root(db, "test").id
    assert changes_between(db, root_id, first.scan_id, third.scan_id) == []
    assert kinds_and_paths(changes_between(db, root_id, first.scan_id, first.scan_id + 1)) == [
        ("removed", "a.txt", None)
    ]
