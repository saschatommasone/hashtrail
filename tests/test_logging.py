"""Tests of what gets into the log file, and that it can disappear at any time."""

import json
from pathlib import Path

import pytest
import structlog
from typer.testing import CliRunner

from hashtrail.catalog.roots import require_root, set_root_excludes
from hashtrail.cli import app
from hashtrail.export import write_manifest_file
from hashtrail.logging_setup import configure_logging

from helpers import scan_tree, write_files


@pytest.fixture
def log_file(tmp_path) -> Path:
    return tmp_path / "hashtrail.log.jsonl"


def read_log(log_file: Path) -> list[dict]:
    return [json.loads(line) for line in log_file.read_text().splitlines()]


def events(log_file: Path) -> list[str]:
    return [entry["event"] for entry in read_log(log_file)]


def test_log_file_can_be_deleted_at_any_time(log_file):
    configure_logging(log_file)
    log = structlog.get_logger("test")
    log.info("before")
    log_file.unlink()
    log.info("after")
    assert events(log_file) == ["after"]


def test_nothing_stops_if_the_log_file_disappears_with_its_disk(tmp_path):
    folder = tmp_path / "disk"
    configure_logging(folder / "hashtrail.log.jsonl")
    log = structlog.get_logger("test")
    (folder / "hashtrail.log.jsonl").unlink()
    folder.rmdir()
    log.info("nowhere to go")
    folder.mkdir()  # the disk is back
    log.info("back")
    assert events(folder / "hashtrail.log.jsonl") == ["back"]


def test_changes_of_a_root_are_logged_once_wherever_they_come_from(tmp_path, log_file):
    def run(*arguments):
        result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), *map(str, arguments)])
        assert result.exit_code == 0, result.output

    write_files(tmp_path / "data", {"a.txt": "a"})
    run("scan", tmp_path / "data")
    run("excludes", "data", "--add", "*.tmp")
    run("rename", "data", "laptop")
    run("export", "laptop")
    run("export", "laptop", "-o", tmp_path / "list.sha256")
    run("forget", "laptop", "--yes")
    logged = read_log(log_file)
    assert [entry["event"] for entry in logged] == [
        "root.created",
        "scan.started",
        "scan.finished",
        "backup.finished",
        "root.excludes_changed",
        "root.renamed",
        "export.finished",
        "export.finished",
        "catalog.copied",
        "root.removed",
    ]
    assert (logged[5]["root"], logged[5]["new_name"]) == ("data", "laptop")
    assert logged[6]["output"] == "stdout" and logged[7]["output"].endswith("list.sha256")
    removed = logged[-1]  # says what is gone, and where its history is now
    assert (removed["root"], removed["folder"], removed["files"], removed["scans"]) == ("laptop", str((tmp_path / "data").resolve()), 1, 1)
    assert Path(removed["history"]).is_file()


def test_saving_the_same_skipped_names_again_is_no_change(db, tmp_path, log_file):
    write_files(tmp_path / "data", {"a.txt": "a"})
    scan_tree(db, tmp_path / "data", "data")
    configure_logging(log_file)
    set_root_excludes(db, require_root(db, "data"), None)
    assert events(log_file) == []
    write_manifest_file(db, require_root(db, "data"), tmp_path / "list.sha256")  # as the window does it
    assert events(log_file) == ["export.finished"]
