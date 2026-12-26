"""Tests for keeping a Mac awake during a scan, with a stand-in for macOS's `caffeinate`."""

import os
import shutil
import sys
import time

from hashtrail.keep_awake import keep_awake


def test_the_helper_runs_exactly_as_long_as_the_block(tmp_path, monkeypatch):
    started, ended = tmp_path / "started", tmp_path / "ended"
    stand_in = tmp_path / "caffeinate"
    stand_in.write_text(
        f"#!/bin/sh\ntrap 'touch {ended}; exit' TERM\necho \"$@\" > {started}.new; mv {started}.new {started}\n"
        "while true; do sleep 0.01; done\n"
    )
    stand_in.chmod(0o755)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(shutil, "which", lambda name: str(stand_in))
    with keep_awake():
        deadline = time.monotonic() + 10
        while not started.exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert not ended.exists()
    assert started.read_text().split() == ["-i", "-w", str(os.getpid())]
    assert ended.exists()


def test_other_systems_are_left_alone(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", lambda name: "/there/is/no/such/program")
    with keep_awake():
        pass
