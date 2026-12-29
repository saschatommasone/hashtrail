"""Tests of scans that are only given so much time: they keep what they have read, and the next one goes on from there."""

import itertools
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from hashtrail.catalog.scans import list_scans
from hashtrail.cli import app
from hashtrail.errors import HashtrailError
from hashtrail.scan import hashing, recorder, results
from hashtrail.scan.results import ScanCancelled, TimeIsUp, time_limit
from hashtrail.units import parse_duration

from helpers import catalog_state, disk_state, scan_tree, write_files


def test_time_limit(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    with time_limit(None) as should_stop:
        now[0] += 10**9
        assert not should_stop()
    with pytest.raises(TimeIsUp, match="Stopped after 2 h 0 min, as you wanted. The next scan goes on from there."):
        with time_limit(7200) as should_stop:
            now[0] += 7199
            assert not should_stop()
            now[0] += 1
            assert should_stop()
            raise ScanCancelled("The scan was cancelled.")
    with pytest.raises(TimeIsUp, match="The next verify begins from the start"):
        with time_limit(7200, verify=True) as should_stop:
            now[0] += 7200
            assert should_stop()
            raise ScanCancelled("The scan was cancelled.")
    with pytest.raises(ScanCancelled) as caught:
        with time_limit(7200, should_stop=lambda: True) as should_stop:  # the user was faster
            assert should_stop()
            raise ScanCancelled("The scan was cancelled.")
    assert not isinstance(caught.value, TimeIsUp)


def test_big_disk_is_read_in_several_nights(db, tmp_path, monkeypatch):
    write_files(tmp_path / "nas", {f"{number}": f"content {number}" * (number + 1) for number in range(12)})
    clock = itertools.count()
    nights = 0
    monkeypatch.setattr(recorder, "COMMIT_EVERY_SECONDS", 0)
    while True:
        nights += 1
        steps = iter(range(20))
        try:
            with time_limit(None, lambda: next(steps, None) is None) as should_stop:
                scan_tree(db, tmp_path / "nas", "nas", should_stop=should_stop, jobs=1)
            break
        except ScanCancelled:
            assert next(clock) < 20, "it doesn't get on"
    assert 1 < nights and catalog_state(db, "nas") == disk_state(tmp_path / "nas")
    assert [scan["status"] for scan in list_scans(db)] == ["aborted"] * (nights - 1) + ["complete"]


def stop_after_reading(monkeypatch, name: str) -> None:
    """The time is up right after this file was read."""
    read = hashing.read_and_hash

    def read_and_let_time_pass(path, *arguments):
        outcome = read(path, *arguments)
        if path.name == name:
            monkeypatch.setattr(results, "time", SimpleNamespace(monotonic=lambda: float("inf")))
        return outcome

    monkeypatch.setattr(hashing, "read_and_hash", read_and_let_time_pass)


def damage(file: Path) -> None:
    """With the same size and date, as a failing disk does."""
    details = file.stat()
    with open(file, "r+b") as stream:
        stream.write(b"BAD")
    os.utime(file, ns=(details.st_atime_ns, details.st_mtime_ns))


def test_verify_that_is_stopped_says_what_it_has_found(tmp_path, monkeypatch):
    """It has no result. And the next one doesn't report that again: the damaged content is in the catalog then."""

    def run(*arguments):
        return CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), *arguments], env={"COLUMNS": "250"})

    write_files(tmp_path / "nas", {"a": "good one", "b": "b", "c": "c"})
    run("scan", str(tmp_path / "nas"))
    damage(tmp_path / "nas/a")
    with monkeypatch.context() as patch:
        stop_after_reading(patch, "a")
        result = run("scan", "nas", "--verify", "--jobs", "1", "--stop-after", "6h")
    assert result.exit_code == 1 and "1 file changed without being saved" in result.stdout and "│ a " in result.stdout
    assert "The time is up, so not all files were verified. The next verify begins from the start." in result.stderr
    result = run("scan", "nas", "--verify")
    assert result.exit_code == 0 and "changed without being saved" not in result.stdout
    with monkeypatch.context() as patch:
        stop_after_reading(patch, "a")
        result = run("scan", "nas", "--verify", "--jobs", "1", "--stop-after", "6h")
    assert result.exit_code == 1 and "changed without being saved" not in result.stdout  # nothing new, but it wasn't done either


def test_durations():
    assert [parse_duration(text) for text in ("2h", "90m", "1h30m", "1.5 h", "45 min", "2 hours")] == [7200, 5400, 5400, 5400, 2700, 7200]
    for text in ("", "2", "h", "0h", "2 days", "-1h"):
        with pytest.raises(HashtrailError):
            parse_duration(text)


def test_command(tmp_path, monkeypatch):
    def run(*arguments, exit_code=0):
        result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), *arguments])
        assert result.exit_code == exit_code, result.output
        return result

    for name in ("a", "b"):
        write_files(tmp_path / name, {"1": "1"})
        run("scan", str(tmp_path / name))
        write_files(tmp_path / name, {"2": "22"})
    assert "1 new" in run("scan", "a", "--stop-after", "2h").stdout
    result = run("scan", "--all", "--stop-after", "0.0001m")  # for all of them together
    assert "The time is up" in result.stderr and "1 new" not in result.stdout
