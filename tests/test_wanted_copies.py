"""Tests of roots that are marked as backups: their copies are wanted, so they are no waste. But that never decides what can be deleted."""

import json
import sqlite3

import pytest
from typer.testing import CliRunner

from hashtrail.analysis.backup_checks import files_without_copy_in_other_roots
from hashtrail.analysis.cleanup import plan_cleanup
from hashtrail.analysis.coverage import check_coverage
from hashtrail.analysis.disk_risks import what_if_disks_die
from hashtrail.catalog.database import open_catalog
from hashtrail.catalog.roots import names_without_backups, require_root, set_root_backup
from hashtrail.cli import app

from helpers import scan_tree, write_files

PHOTOS = {"P/1.jpg": "photo 1", "P/2.jpg": "photo 2"}


@pytest.fixture
def backed_up(db, tmp_path):
    """Photos with a copy in a backup. One of them is there twice, by mistake."""
    write_files(tmp_path / "nas", PHOTOS | {"twice.jpg": "photo 1"})
    write_files(tmp_path / "usb", PHOTOS | {"twice.jpg": "photo 1"})
    for name in ("nas", "usb"):
        scan_tree(db, tmp_path / name, name)
    set_root_backup(db, require_root(db, "usb"), True)


def test_where_to_look_for_waste(db, backed_up):
    assert names_without_backups(db) == ["nas"] and require_root(db, "usb").is_backup
    set_root_backup(db, require_root(db, "nas"), True)
    assert names_without_backups(db) == []  # all are backups: then all of them
    for name in ("nas", "usb"):
        set_root_backup(db, require_root(db, name), False)
    assert names_without_backups(db) == []


def test_mark_never_changes_what_can_be_deleted(db, backed_up):
    def answers():
        nas, usb = require_root(db, "nas"), require_root(db, "usb")
        return [check_coverage(db, root, folder) for root in (nas, usb) for folder in ("", "P")], files_without_copy_in_other_roots(db, nas), what_if_disks_die(db)

    marked = answers()
    set_root_backup(db, require_root(db, "usb"), False)
    assert answers() == marked and marked[0][0].is_covered


def test_original_is_not_cleaned_up_because_of_its_backup(db, backed_up):
    nas, usb = require_root(db, "nas"), require_root(db, "usb")
    plan = plan_cleanup(db, nas, "")
    assert not plan.files and any("Copies in usb don't count" in remark for remark in plan.remarks)
    assert [file.file.path for file in plan_cleanup(db, nas, "P").files] == ["P/1.jpg"]  # because of twice.jpg, on the same root
    assert len(plan_cleanup(db, nas, "", keep=[(usb, "")]).files) == 3  # if the user says so
    plan = plan_cleanup(db, usb, "")
    assert len(plan.files) == 3 and any("usb is a backup, so these copies are wanted" in remark for remark in plan.remarks)
    set_root_backup(db, usb, False)
    assert len(plan_cleanup(db, nas, "").files) == 3


def test_catalog_of_an_older_version(db, tmp_path, backed_up):
    db.commit()
    with sqlite3.connect(tmp_path / "catalog.db") as older:
        older.executescript("DROP TABLE discarded_content; DROP TABLE discard; ALTER TABLE root DROP COLUMN is_backup; PRAGMA user_version = 6;")
    older.close()
    upgraded = open_catalog(tmp_path / "catalog.db")
    assert not require_root(upgraded, "usb").is_backup and set_root_backup(upgraded, require_root(upgraded, "usb"), True).is_backup
    upgraded.close()


def test_commands(tmp_path):
    def run(*arguments):
        result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), *arguments], env={"COLUMNS": "250"})
        assert result.exit_code == 0, result.output
        return result

    for name in ("nas", "usb"):
        write_files(tmp_path / name, PHOTOS | {"twice.jpg": "photo 1"})
        run("scan", str(tmp_path / name))
    assert "usb is no backup" in run("wanted", "usb").stdout and "usb is a backup" in run("wanted", "usb", "on").stdout
    assert "backup" in next(row for row in json.loads(run("roots", "-f", "json").stdout) if row["name"] == "usb")["state"]
    result = run("dupes", "-f", "json")
    assert {row["location"] for row in json.loads(result.stdout)} == {"nas:P/1.jpg", "nas:twice.jpg"} and "Copies in usb are wanted" in result.stderr
    assert len(json.loads(run("dupes", "-f", "json", "--with-backups").stdout)) == 6
    assert {row["location"] for row in json.loads(run("dupes", "-f", "json", "--root", "usb").stdout)} == {"usb:P/1.jpg", "usb:twice.jpg"}
    assert "No similar folders found." in run("dirs").stdout and "same contents" in run("dirs", "--with-backups").stdout
