"""Tests of the notes about roots, e.g. where a disk is: they are shown when it is needed, but isn't connected."""

import json
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hashtrail.analysis.coverage import check_coverage
from hashtrail.analysis.disk_risks import what_if_disks_die
from hashtrail.analysis.file_history import sightings_of_content
from hashtrail.analysis.file_search import FileQuery, find_files
from hashtrail.analysis.rebuilding import plan_rebuilding
from hashtrail.catalog.database import open_catalog
from hashtrail.catalog.roots import rename_root, require_root, root_summaries, set_root_note
from hashtrail.cli import app
from hashtrail.errors import HashtrailError

from helpers import scan_tree, sha256, unplug, write_files

NOTE = "the blue one, in the drawer"


@pytest.fixture
def usb(db, tmp_path) -> Path:
    """A disk with a note. The same files are also in the root "data"."""
    files = {"P/a.jpg": "a", "P/b.jpg": "b"}
    write_files(tmp_path / "data", files)
    write_files(tmp_path / "disks/usb", files)
    scan_tree(db, tmp_path / "data", "data")
    scan_tree(db, tmp_path / "disks/usb", "usb")
    set_root_note(db, require_root(db, "usb"), f"  {NOTE}\n")
    return tmp_path / "disks/usb"


def test_note_is_kept(db, tmp_path, usb):
    assert require_root(db, "usb").note == NOTE and require_root(db, "data").note is None
    assert {summary["name"]: summary["note"] for summary in root_summaries(db)} == {"data": None, "usb": NOTE}
    root = rename_root(db, require_root(db, "usb"), "stick")
    scan_tree(db, usb, "stick")
    assert require_root(db, "stick") == root and root.note == NOTE and root.name_with_note == f"stick ({NOTE})"
    with pytest.raises(HashtrailError, match="can have 200 characters"):
        set_root_note(db, root, "x" * 201)
    assert set_root_note(db, root, " ").note is None and require_root(db, "stick").name_with_note == "stick"


def test_note_is_shown_when_the_disk_is_needed(db, tmp_path, usb):
    def notes() -> tuple[set[str], set[str], str]:
        found = {file.note for file in find_files(db, FileQuery(words="a.jpg"), None).files}
        sightings = {sighting.note for sighting in sightings_of_content(db, sha256("a"))}
        return found, sightings, " ".join(check_coverage(db, require_root(db, "data"), "P").remarks)

    found, sightings, remarks = notes()
    assert found == sightings == {""} and NOTE not in remarks  # it is connected
    unplug(usb)
    found, sightings, remarks = notes()
    assert found == sightings == {"", NOTE} and f"The copies in usb ({NOTE}) can't be looked at right now" in remarks
    assert [risk.state for risk in what_if_disks_die(db) if "usb" in risk.roots] == [f"not connected: {NOTE}"]
    for name in "ab":
        (tmp_path / f"data/P/{name}.jpg").unlink()
    write_files(tmp_path / "data", {"x": "x"})
    scan_tree(db, tmp_path / "data", "data", allow_mass_removal=True)
    (tmp_path / "new").mkdir()
    assert any(f"in usb ({NOTE}), according to its last scan" in remark for remark in plan_rebuilding(db, require_root(db, "data"), "P", tmp_path / "new").remarks)


def test_catalog_of_an_older_version(db, tmp_path, usb):
    db.commit()
    with sqlite3.connect(tmp_path / "catalog.db") as older:
        older.executescript("DROP TABLE discarded_content; DROP TABLE discard;")
        older.executescript("ALTER TABLE root DROP COLUMN note; ALTER TABLE root DROP COLUMN is_backup; PRAGMA user_version = 5;")
    older.close()
    upgraded = open_catalog(tmp_path / "catalog.db")
    assert require_root(upgraded, "usb").note is None and set_root_note(upgraded, require_root(upgraded, "usb"), NOTE).note == NOTE
    upgraded.close()


def test_command(tmp_path):
    def run(*arguments):
        result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), *arguments], env={"COLUMNS": "250"})
        assert result.exit_code == 0, result.output
        return result.stdout

    write_files(tmp_path / "disks/usb", {"a.jpg": "a"})
    run("scan", str(tmp_path / "disks/usb"))
    assert "There is no note about usb." in run("note", "usb") and "Note" not in run("roots")
    assert f"The note about usb: {NOTE}" in run("note", "usb", NOTE)
    assert run("note", "usb").strip() == NOTE and NOTE in run("roots") and NOTE not in run("find", "a.jpg")
    unplug(tmp_path / "disks/usb")
    assert f"not connected: {NOTE}" in run("find", "a.jpg") and f"there at the last scan: {NOTE}" in run("where", "usb:a.jpg")
    [row] = json.loads(run("find", "a.jpg", "-f", "json"))
    assert (row["state"], row["note"]) == ("not connected", NOTE)
    assert "There is no note about usb anymore." in run("note", "usb", "")
