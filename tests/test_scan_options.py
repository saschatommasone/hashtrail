"""Tests of scans that are only given so much time: they keep what they have read, and the next one goes on from there."""

import itertools
import time

import pytest
from typer.testing import CliRunner

from hashtrail.catalog.scans import list_scans
from hashtrail.cli import app
from hashtrail.errors import HashtrailError
from hashtrail.scan import recorder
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
