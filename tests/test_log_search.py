"""Tests of searching the log file. (The page "Logs" is tested in test_logs_page.py.)"""

import json
import os
import random
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest
import structlog

import hashtrail
from hashtrail import log_search
from hashtrail.log_search import (
    BROKEN_LINE,
    KINDS,
    PROBLEM_EVENTS,
    LogEntry,
    LogQuery,
    local_time,
    query_for_unreadable,
    search_log,
)
from hashtrail.logging_setup import configure_logging

from helpers import scan_tree, two_ways_to_write, write_files


@pytest.fixture
def log_file(tmp_path) -> Path:
    return tmp_path / "hashtrail.log.jsonl"


def write_log(log_file: Path, *entries: dict) -> None:
    """Add entries as hashtrail does it, with a time for each, if it has none."""
    with open(log_file, "a", encoding="utf-8") as file:
        for entry in entries:
            file.write(json.dumps({"level": "info", "timestamp": "2026-12-26T14:13:53.5Z", **entry}) + "\n")


def events(log_file: Path, text: str = "", kind: str = "", root: str = "", limit: int = 100) -> list[str]:
    return [entry.event for entry in search_log(log_file, LogQuery(text, kind, root), limit)]


def test_newest_entries_come_first(log_file):
    assert events(log_file) == []  # there is no log yet
    write_log(log_file, {"event": "one"}, {"event": "two"}, {"event": "three"})
    assert events(log_file) == ["three", "two", "one"]
    assert events(log_file, limit=2) == ["three", "two"]


def test_all_words_must_occur_somewhere(log_file):
    decomposed, composed = two_ways_to_write("Bücher")
    write_log(
        log_file,
        {"event": "path.unreadable", "path": f"{decomposed}/Straße 1.pdf", "reason": "Permission denied", "scan_id": 7},
        {"event": "path.unreadable", "path": "a=b.jpg", "reason": "Input/output error", "scan_id": 71},
    )
    found = {
        "straße": 1,
        "DENIED permission": 1,  # in any order, in big or small letters
        composed: 1,  # as it is typed
        "unreadable": 2,
        "permission output": 0,  # they are in different entries
        "event=path": 2,
        "path=bü": 1,
        "path=1.pdf": 1,
        "reason=error": 1,
        "reason=bücher": 0,
        "scan_id=7": 1,  # not 71
        "scan_id=": 2,  # while it is being typed
        "a=b": 1,  # a file name can look like a field
    }
    assert {text: len(events(log_file, text)) for text in found} == found


def test_entries_are_found_by_the_time_that_is_shown(log_file):
    write_log(log_file, {"event": "late", "timestamp": "2026-12-26T23:30:00Z"}, {"event": "early", "timestamp": "2026-06-01T02:00:00Z"})
    shown = datetime(2026, 12, 26, 23, 30, tzinfo=timezone.utc).astimezone()  # can be another day than in the file
    assert local_time("2026-12-26T23:30:00Z") == shown.strftime("%Y-%m-%d %H:%M:%S")
    assert events(log_file, shown.strftime("%Y-%m-%d %H:%M")) == ["late"]


def test_counters_that_are_zero_are_neither_shown_nor_found_by_accident(log_file):
    write_log(log_file, {"event": "scan.finished", "added": 5, "errors": 0}, {"event": "command.failed", "error": "Oh no"})
    [failed, finished] = search_log(log_file, LogQuery(), 10)
    assert (failed.details, finished.details) == ("error=Oh no", "added=5")
    assert events(log_file, "error") == ["command.failed"]
    assert events(log_file, "errors=0") == ["scan.finished"]  # if somebody really wants to know
    assert "errors     0" in finished.all_fields


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_files_that_a_scan_could_not_read_are_found_by_the_number_that_it_logs(db, tmp_path, log_file):
    # Before, the end of the scan said "errors=3", but no entry of these files had the word "error" in it.
    write_files(tmp_path / "data", {**{f"{number}.txt": str(number) for number in range(4)}, "locked/x.txt": "x"})
    for name in ("0.txt", "1.txt", "locked"):
        (tmp_path / "data" / name).chmod(0)
    configure_logging(log_file)
    try:
        scan_id = scan_tree(db, tmp_path / "data", "data").scan_id
    finally:
        (tmp_path / "data/locked").chmod(0o700)
    [finished] = search_log(log_file, LogQuery("event=scan.finished"), 10)
    assert finished.fields["unreadable"] == finished.unreadable_count == 3  # called like the entries, and like in the window
    for words in ("unreadable", "error", "errors", "ERROR", "problem", f"scan_id={scan_id} error"):
        assert events(log_file, words).count("path.unreadable") == 3, words
    assert events(log_file, "error 0.txt") == ["path.unreadable"]


def test_who_searches_for_errors_finds_only_what_went_wrong(log_file):
    write_log(
        log_file,
        {"event": "path.unreadable", "reason": "Permission denied"},
        {"event": "path.unreadable", "reason": "only in the cloud, not on this Mac"},  # no problem
        {"event": "scan.finished", "unreadable": 1},
        {"event": "scan.aborted", "reason": "The scan was cancelled."},
        {"event": "gui.job_failed", "level": "error"},
        {"event": "root.created"},
    )
    assert events(log_file, "error") == ["gui.job_failed", "scan.aborted", "path.unreadable"]
    assert events(log_file, "reason=error") == []  # a field is searched for what is really in it


def test_problems_are_not_hidden_behind_thousands_of_files_in_the_cloud(log_file):
    in_cloud = [{"event": "path.unreadable", "scan_id": 7, "reason": "only in the cloud, not on this Mac"}] * 50
    write_log(log_file, {"event": "path.unreadable", "scan_id": 7, "reason": "Input/output error"}, *in_cloud)
    write_log(log_file, {"event": "path.unreadable", "scan_id": 71, "reason": "Input/output error"})
    [found] = search_log(log_file, query_for_unreadable(7), limit=20)
    assert (found.scan_id, found.fields["reason"]) == (7, "Input/output error")


def test_unreadable_files_of_older_versions(log_file):
    """They said "errors", and counted files that are only in the cloud, too. Then these belong to the number."""
    in_cloud = {"event": "path.unreadable", "scan_id": 7, "reason": "only in iCloud, not on this Mac"}
    write_log(log_file, in_cloud, in_cloud, {"event": "scan.finished", "scan_id": 7, "errors": 2})
    [finished] = search_log(log_file, LogQuery("event=scan.finished"), 10)
    assert finished.unreadable_count == 2 and finished.counts_cloud_files
    assert len(search_log(log_file, query_for_unreadable(7, finished.counts_cloud_files), 10)) == 2
    for fields in ({}, {"errors": 0}, {"unreadable": "many"}, {"unreadable": None}):  # the last two: not from hashtrail
        assert LogEntry(0, "", {"event": "scan.finished", **fields}).unreadable_count == 0


def test_kinds_of_events(log_file):
    write_log(
        log_file,
        {"event": "path.unreadable", "reason": "Permission denied"},
        {"event": "path.unreadable", "reason": "only in the cloud, not on this Mac"},  # no problem
        {"event": "path.unreadable", "reason": "only in iCloud, not on this Mac"},  # an older version wrote that
        {"event": "scan.finished"},
        {"event": "scan.aborted"},
        {"event": "root.created"},
        {"event": "gui.job_failed", "level": "error"},
        {"event": "file.added", "level": "debug"},
    )
    assert events(log_file, kind="Problems") == ["gui.job_failed", "scan.aborted", "path.unreadable"]
    assert events(log_file, kind="Scans") == ["scan.aborted", "scan.finished"]
    assert events(log_file, kind="Files") == ["file.added"] + ["path.unreadable"] * 3
    assert events(log_file, kind="Roots") == ["root.created"]
    assert list(KINDS)[0] == "Problems"


def test_problem_events_are_spelled_as_in_the_code():
    source = "\n".join(path.read_text() for path in Path(hashtrail.__file__).parent.rglob("*.py") if path.name != "log_search.py")
    assert {event for event in PROBLEM_EVENTS if f'("{event}"' not in source} == set()
    # And none is missing. (What is logged as a warning or an error is a problem anyway.)
    logged_as_info = set(re.findall(r'log\.info\(\s*"([\w.]+)"', source))
    sounds_like_a_problem = re.compile("failed|aborted|unreadable|not_|change$")
    assert {event for event in logged_as_info if sounds_like_a_problem.search(event)} == PROBLEM_EVENTS


def test_entries_of_one_root(log_file):
    write_log(log_file, {"event": "a", "root": "nas"}, {"event": "b", "root": "nas-2"}, {"event": "c"})
    assert events(log_file, root="nas") == ["a"]


def test_broken_lines_are_shown(log_file):
    # E.g. after a power failure: half a line, zeros instead of text, and a line that is being written right now.
    write_log(log_file, {"event": "first"})
    with open(log_file, "ab") as file:
        file.write(b'{"event": "ha\n\n17\n\xff\xfe\n\0\0\0{"event": "after zeros"}\n{"event": "unfin')
    assert events(log_file) == ["after zeros", BROKEN_LINE, BROKEN_LINE, BROKEN_LINE, "first"]
    assert events(log_file, kind="Problems") == [BROKEN_LINE] * 3
    assert events(log_file, '"ha') == [BROKEN_LINE]


def test_reading_from_the_end_finds_every_line(log_file, monkeypatch):
    numbers = random.Random(5)
    lines = [json.dumps({"event": "ü" * numbers.randrange(9) + str(number)}, ensure_ascii=False) for number in range(300)]
    log_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    content = log_file.read_bytes()
    for block_size in (1, 7, 64, 1000, 100_000):  # in the middle of lines and of umlauts
        monkeypatch.setattr(log_search, "BLOCK_SIZE", block_size)
        entries = search_log(log_file, LogQuery(), 1000)
        assert [entry.line for entry in entries] == lines[::-1]
        assert all(content[entry.position :].startswith(entry.line.encode()) for entry in entries)


def test_search_can_be_stopped(log_file):
    write_log(log_file, *({"event": str(number)} for number in range(50)))
    answers = iter([False] * 10 + [True])
    assert len(search_log(log_file, LogQuery(), 100, should_stop=lambda: next(answers))) == 10


def test_errors_are_readable_in_the_list_and_in_detail(log_file):
    configure_logging(log_file)
    try:
        raise ValueError("something odd")
    except ValueError:
        structlog.get_logger("test").exception("gui.job_failed")
    [entry] = search_log(log_file, LogQuery(kind="Problems"), 10)
    assert "\n" not in entry.details
    assert entry.details.startswith("level=error exception=Traceback") and entry.details.endswith(": something odd")
    assert entry.all_fields.count("\n") > 5
    assert LogEntry.from_line(0, b"{}").all_fields == ""
