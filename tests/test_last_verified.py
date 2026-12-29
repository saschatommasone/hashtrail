"""Tests of showing when the files of a root were last read again: only that finds damage."""

import json

from typer.testing import CliRunner

from hashtrail.analysis.coverage import check_coverage
from hashtrail.analysis.damage import find_damaged_files
from hashtrail.catalog.roots import require_root, root_summaries
from hashtrail.cli import app
from hashtrail.timestamps import format_day, utc_now

from helpers import let_days_pass, scan_tree, write_files


def last_verify(db, name: str) -> str | None:
    return next(summary["last_verify"] for summary in root_summaries(db) if summary["name"] == name)


def test_only_a_complete_verify_of_all_counts(db, tmp_path):
    write_files(tmp_path / "nas", {"P/a": "a", "b": "b"})
    write_files(tmp_path / "usb", {"P/a": "a", "b": "b"})
    for name in ("nas", "usb"):
        scan_tree(db, tmp_path / name, name)
    nas = require_root(db, "nas")
    assert last_verify(db, "usb") is None and find_damaged_files(db).remark.endswith("Never verified: nas, usb.")
    assert check_coverage(db, nas, "").facts == ["2 files with a copy in usb (seen on the disk just now)."]

    scan_tree(db, tmp_path / "usb/P", "usb", verify=True)  # only a part
    today = format_day(utc_now())
    assert last_verify(db, "usb") is None
    assert check_coverage(db, nas, "").copy_places[0].last_verified is None
    assert check_coverage(db, nas, "P").facts == [f"1 file with a copy in usb:P (seen on the disk just now, last verified {today})."]

    scan_tree(db, tmp_path / "usb", "usb", verify=True)
    scan_tree(db, tmp_path / "usb", "usb")
    assert last_verify(db, "usb") is not None and check_coverage(db, nas, "").copy_places[0].last_verified == last_verify(db, "usb")
    assert find_damaged_files(db).remark == f"Only a verify finds damage, because it reads every file again. Last ones: usb {today}. Never verified: nas."
    assert find_damaged_files(db, ["usb"]).remark.endswith(f"Last ones: usb {today}.")
    db.execute("UPDATE scan SET status = 'aborted' WHERE kind = 'verify'")
    assert last_verify(db, "usb") is None and check_coverage(db, nas, "").copy_places[0].last_verified is None


def test_copies_that_were_read_only_once_and_long_ago(db, tmp_path):
    """They are still there, with the same size and date. But nobody knows whether the disk can still read them."""
    for name in ("nas", "usb"):
        write_files(tmp_path / name, {"P/a": "a", "b": "b"})
        scan_tree(db, tmp_path / name, name)
    nas = require_root(db, "nas")
    let_days_pass(db, 500)
    day = format_day(db.execute("SELECT MAX(started_at) FROM scan").fetchone()[0])
    scan_tree(db, tmp_path / "usb", "usb")  # it only looks at the names
    [fact] = check_coverage(db, nas, "").facts
    assert fact == f"2 files with a copy in usb (seen on the disk just now, not read again since {day})."
    scan_tree(db, tmp_path / "usb/P", "usb", verify=True)
    assert "last verified" in check_coverage(db, nas, "P").facts[0] and day in check_coverage(db, nas, "").facts[0]
    scan_tree(db, tmp_path / "usb", "usb", verify=True)
    assert "last verified" in check_coverage(db, nas, "").facts[0]


def test_root_can_be_verified_one_folder_after_the_other(db, tmp_path):
    """A verify that is stopped begins from the start the next time. So a big root is done in parts, on several days."""
    write_files(tmp_path / "nas", {"P/a": "a", "P/2024/b": "b", "Q/c": "c", "empty": ""})
    scan_tree(db, tmp_path / "nas", "nas")
    scan_tree(db, tmp_path / "nas/P", "nas", verify=True)
    assert last_verify(db, "nas") is None
    let_days_pass(db, 3)
    first = db.execute("SELECT started_at FROM scan WHERE kind = 'verify'").fetchone()[0]
    scan_tree(db, tmp_path / "nas/Q", "nas", verify=True)
    assert last_verify(db, "nas") == first  # since then, all of it was read
    scan_tree(db, tmp_path / "nas/P/2024", "nas", verify=True)
    assert last_verify(db, "nas") == first
    scan_tree(db, tmp_path / "nas/P", "nas", verify=True)
    assert last_verify(db, "nas") > first
    write_files(tmp_path / "nas", {"R/d": "d"})
    scan_tree(db, tmp_path / "nas", "nas")
    assert last_verify(db, "nas") is None  # nobody has verified this folder
    scan_tree(db, tmp_path / "nas", "nas", verify=True)
    assert last_verify(db, "nas") > first


def test_commands(tmp_path):
    def run(*arguments):
        result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), *arguments], env={"COLUMNS": "250"})
        assert result.exit_code == 0, result.output
        return result.stdout

    write_files(tmp_path / "usb", {"a": "a"})
    run("scan", str(tmp_path / "usb"))
    assert "never" in run("roots") and json.loads(run("roots", "-f", "json"))[0]["last_verify"] is None and "Never verified: usb." in run("damaged")
    run("scan", "usb", "--verify")
    assert "never" not in run("roots") and "Last ones: usb" in run("damaged")
