"""Tests for exporting a root's files as a sha256sum manifest."""

import io
import shutil
import subprocess

import pytest

from hashtrail import export
from hashtrail.catalog.roots import require_root
from hashtrail.export import sha256sum_line, snapshot_files, write_manifest, write_manifest_file
from hashtrail.importing.manifest import import_manifests

from helpers import FIXED_MTIME, catalog_state, scan_tree, set_mtime, sha256, write_files


def manifest_text(files) -> str:
    output = io.StringIO()
    write_manifest(files, output)
    return output.getvalue()


def test_export_of_current_and_earlier_state(db, tmp_path):
    folder = tmp_path / "a"
    write_files(folder, {"x.txt": "one", "sub/y.txt": "two"})
    first = scan_tree(db, folder.resolve(), "a")
    (folder / "x.txt").write_text("one, edited")
    set_mtime(folder / "x.txt", FIXED_MTIME + 10)
    scan_tree(db, folder.resolve(), "a")
    root = require_root(db, "a")

    assert manifest_text(snapshot_files(db, root)) == (
        f"{sha256('one, edited').hex()}  x.txt\n{sha256('two').hex()}  sub/y.txt\n"
    )
    assert manifest_text(snapshot_files(db, root, after_scan=first.scan_id)) == (
        f"{sha256('one').hex()}  x.txt\n{sha256('two').hex()}  sub/y.txt\n"
    )


def test_special_characters_are_escaped_like_sha256sum():
    zeros = bytes(32)
    assert sha256sum_line(zeros, "plain name.txt") == f"{zeros.hex()}  plain name.txt"
    assert sha256sum_line(zeros, "a\\b\nc") == f"\\{zeros.hex()}  a\\\\b\\nc"


@pytest.mark.skipif(not (shutil.which("sha256sum") or shutil.which("shasum")), reason="no checker installed")
def test_exported_manifest_passes_the_system_checker(db, tmp_path):
    folder = tmp_path / "a"
    write_files(folder, {"x.txt": "one", "sub dir/y.txt": "two"})
    scan_tree(db, folder.resolve(), "a")
    manifest = tmp_path / "a.sha256"
    manifest.write_text(manifest_text(snapshot_files(db, require_root(db, "a"))))

    checker = ["sha256sum", "-c"] if shutil.which("sha256sum") else ["shasum", "-a", "256", "-c"]
    result = subprocess.run([*checker, str(manifest)], cwd=folder, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


NAMES = ["plain", "a\nb", "a\rb", "Icon\r", "sub/Icon\r", " lead", "trail ", "back\\slash", "\\n", "*star", "ü", "x\u2028y", "\ufeffz"]


def test_exported_list_can_be_imported_again_whatever_the_names_are(db, tmp_path):
    write_files(tmp_path / "tree", {name: f"content of {name}" for name in NAMES})
    scan_tree(db, tmp_path / "tree", "original")
    write_manifest_file(db, require_root(db, "original"), tmp_path / "list.sha256")
    import_manifests(db, "imported", [tmp_path / "list.sha256"], ".")
    assert len(catalog_state(db, "imported")) == len(NAMES)
    assert catalog_state(db, "imported") == catalog_state(db, "original")


def test_export_that_fails_leaves_no_half_list_and_keeps_the_file_before(db, tmp_path, monkeypatch):
    write_files(tmp_path / "tree", {"a.txt": "a", "b.txt": "b"})
    scan_tree(db, tmp_path / "tree", "a")
    target = tmp_path / "out/list.sha256"
    write_files(tmp_path / "out", {"list.sha256": "an older list"})

    def disk_gets_full(sha256, path):
        if path == "b.txt":
            raise OSError(28, "No space left on device")
        return path

    monkeypatch.setattr(export, "sha256sum_line", disk_gets_full)
    with pytest.raises(OSError, match="No space left"):
        write_manifest_file(db, require_root(db, "a"), target)
    assert [path.name for path in (tmp_path / "out").iterdir()] == ["list.sha256"]
    assert target.read_text() == "an older list"


def test_two_exports_to_the_same_file_do_not_get_mixed_up(db, tmp_path, monkeypatch):
    """E.g. started one after the other in the window. The one that ends last is what counts."""
    for name in ("a", "b"):
        write_files(tmp_path / name, {f"{name}1.txt": "1", f"{name}2.txt": "2"})
        scan_tree(db, tmp_path / name, name)
    target = tmp_path / "list.sha256"
    line, other_export = export.sha256sum_line, iter(["b"])

    def begin_other_export_in_between(sha256, path):
        if path == "a2.txt":
            for name in other_export:
                write_manifest_file(db, require_root(db, name), target)
        return line(sha256, path)

    monkeypatch.setattr(export, "sha256sum_line", begin_other_export_in_between)
    assert write_manifest_file(db, require_root(db, "a"), target) == 2
    assert [text.split("  ")[1] for text in target.read_text().splitlines()] == ["a1.txt", "a2.txt"]
    assert not list(tmp_path.glob("*.unfinished"))
