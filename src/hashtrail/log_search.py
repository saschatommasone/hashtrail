"""Searching the log file, the newest entries first.

logging_setup.py writes the log: one JSON object per line, always at the end of the file. The file can get
big, so it is read from its end, and only until enough entries are found.
"""

import json
import os
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from hashtrail.catalog.unreadable import is_only_in_cloud
from hashtrail.paths import comparable
from hashtrail.steps import StopCheck
from hashtrail.timestamps import format_local

BLOCK_SIZE = 256 * 1024  # how many bytes are read at once

# Events that are about a problem. They are logged as "info", like most things: the commands report these
# problems themselves, and a warning in the log would show up in the terminal, too.
PROBLEM_EVENTS = frozenset(
    {
        "path.unreadable",
        "file.silent_change",
        "scan.aborted",
        "scan.failed",
        "import.failed",
        "command.failed",
        "catalog.failed",
        "background.failed",
        "background.folder_not_readable",
        "background.status_not_written",
        "backup.failed",
        "finder.macos_not_told",
        "gui.request_not_understood",
        "notification.failed",
        "notifications.not_remembered",
    }
)
BROKEN_LINE = "broken line"  # the event of a line that can't be understood, e.g. after a power failure

# These words find every problem, whatever it is called. E.g. a file that could not be read is an error for people,
# but its entry doesn't say that word.
WORDS_FOR_PROBLEMS = "errors problems"

_FIELDS_WITH_A_COLUMN = {"timestamp", "event", "root", "scan_id"}


@dataclass(frozen=True)
class LogEntry:
    """One line of the log: an event, and what is known about it."""

    position: int  # where the line begins in the file: no two entries have the same
    line: str  # as it is in the file
    fields: dict[str, Any]

    @classmethod
    def from_line(cls, position: int, line: bytes) -> "LogEntry":
        text = line.decode("utf-8", "replace")
        try:
            fields = json.loads(text)
        except ValueError:
            fields = None
        if not isinstance(fields, dict):
            fields = {"event": BROKEN_LINE, "text": text}  # better shown than hidden
        return cls(position, text, fields)

    @property
    def event(self) -> str:
        """The name of the event, e.g. "scan.finished"."""
        return str(self.fields.get("event", ""))

    @property
    def timestamp(self) -> str:
        """When it happened, as ISO text in UTC (see `local_time`)."""
        return str(self.fields.get("timestamp", ""))

    @property
    def root(self) -> str | None:
        """The name of the root that it is about, if it is about one."""
        root = self.fields.get("root")
        return root if isinstance(root, str) else None

    @property
    def scan_id(self) -> int | None:
        """The scan during which it happened, if there was one."""
        scan_id = self.fields.get("scan_id")
        return scan_id if isinstance(scan_id, int) else None

    @property
    def is_problem(self) -> bool:
        """True if something went wrong. (A file that is only in the cloud is no problem.)"""
        if self.fields.get("level", "info") not in ("info", "debug") or self.event == BROKEN_LINE:
            return True
        return self.event in PROBLEM_EVENTS and not is_only_in_cloud(str(self.fields.get("reason", "")))

    @property
    def unreadable_count(self) -> int:
        """If the entry sums up a scan: how many files and folders could not be read. Each has an entry of its own."""
        count = self.fields.get("unreadable", self.fields.get("errors"))  # older versions called it `errors`
        return count if isinstance(count, int) else 0

    @property
    def counts_cloud_files(self) -> bool:
        """True if `unreadable_count` includes files that are only in the cloud, as in older versions."""
        return "only_in_cloud" not in self.fields

    @property
    def details(self) -> str:
        """In one line, what the entry says apart from time, event, root and scan: "path=a.jpg reason=…"."""
        is_usual_level = self.fields.get("level") == "info"
        return " ".join(
            f"{name}={' '.join(line.strip() for line in text.splitlines())}"
            for name, text in self._telling_fields().items()
            if name not in _FIELDS_WITH_A_COLUMN and not (name == "level" and is_usual_level)
        )

    @property
    def all_fields(self) -> str:
        """Everything the entry says, with one field per line."""
        width = max(map(len, self.fields), default=0) + 2
        next_line = "\n" + " " * width  # for values with several lines, such as the details of an error
        return "\n".join(
            f"{name:<{width}}{next_line.join(_as_text(value).splitlines())}" for name, value in self.fields.items()
        )

    def _telling_fields(self) -> dict[str, str]:
        """The fields as text, without counters that are 0 and the like. (`all_fields` has them, too.)

        In a list, they would hide the others. And who searches for "error" doesn't mean "errors=0".
        """
        return {name: _as_text(value) for name, value in self.fields.items() if value not in (0, "", None)}

    def mentions(self, words: Sequence[str]) -> bool:
        """True if every word occurs in the entry: in its (local) time, or in the name or the value of a field.

        A word can also be about one field: "path=2019" finds "Photos/2019/a.jpg". If its value is a number, it
        has to be the same: "scan_id=7" doesn't find scan 71. For the words, see `comparable`.
        "error" also finds everything that went wrong (see WORDS_FOR_PROBLEMS).
        """
        if not words:
            return True  # no need to put the text together
        fields = self._telling_fields()
        fields.pop("timestamp", None)  # it is in UTC, which would only confuse
        named_values = " ".join(f"{name}={text}" for name, text in fields.items())
        about_problems = WORDS_FOR_PROBLEMS if self.is_problem else ""
        text = comparable(f"{local_time(self.timestamp)} {named_values} {about_problems}")
        return all(self._mentions(word, text) for word in words)

    def _mentions(self, word: str, text: str) -> bool:
        name, equals_sign, wanted = word.partition("=")
        if not equals_sign or name not in self.fields:  # "a=b.jpg" can also be the name of a file
            return word in text
        value = self.fields[name]
        if isinstance(value, (int, float)):
            return wanted in ("", _as_text(value))
        return wanted in comparable(_as_text(value))


# What a search can be narrowed to, apart from words and a root.
KINDS: dict[str, Callable[[LogEntry], bool]] = {
    "Problems": lambda entry: entry.is_problem,
    "Scans": lambda entry: entry.event.startswith(("scan.", "import.")),
    "Files": lambda entry: entry.event.startswith(("file.", "path.", "folder.")),
    "Roots": lambda entry: entry.event.startswith("root."),
}


@dataclass(frozen=True)
class LogQuery:
    """What to look for in the log. What is left empty doesn't matter."""

    text: str = ""  # words that must all occur, in any order (see LogEntry.mentions)
    kind: str = ""  # one of KINDS
    root: str = ""  # the name of a root


def query_for_unreadable(scan_id: int, counts_cloud_files: bool = False) -> LogQuery:
    """Finds the files that a scan could not read.

    Files that are only in the cloud are left out: there can be thousands of them, and the others would not be
    among the newest entries. But if the number of the scan includes them (`counts_cloud_files`), they belong to it.
    """
    return LogQuery(f"event=path.unreadable scan_id={scan_id}", kind="" if counts_cloud_files else "Problems")


def search_log(
    log_file: Path, query: LogQuery, limit: int, should_stop: StopCheck = lambda: False
) -> list[LogEntry]:
    """The entries that match the query, the newest first, and at most `limit` of them.

    Nothing if there is no log file (yet). If `should_stop` returns True, only what was found until then.
    """
    words = comparable(query.text).split()
    is_wanted_kind = KINDS[query.kind] if query.kind else lambda entry: True
    found: list[LogEntry] = []
    try:
        file = open(log_file, "rb")
    except FileNotFoundError:
        return found
    with file:
        for position, line in _lines_from_the_end(file):
            if len(found) == limit or should_stop():
                break
            line = line.strip(b"\0\r ")  # a power failure can leave zeros behind
            if not line:
                continue
            entry = LogEntry.from_line(position, line)
            is_wanted_root = not query.root or entry.root == query.root
            if is_wanted_root and is_wanted_kind(entry) and entry.mentions(words):
                found.append(entry)
    return found


def local_time(timestamp: str) -> str:
    """The time of an entry for people, e.g. "2026-12-26 15:13:53"."""
    try:
        return format_local(timestamp, with_seconds=True)
    except ValueError:  # hashtrail didn't write that
        return timestamp


def _as_text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _lines_from_the_end(file: BinaryIO) -> Iterator[tuple[int, bytes]]:
    """(position, line) for every line of a file, the last one first.

    What comes after the last line break is left out: that line is being written right now.
    """
    block_start = file.seek(0, os.SEEK_END)
    rest = b""  # the end of a line that begins further up
    is_complete = False
    while block_start > 0:
        block_size = min(BLOCK_SIZE, block_start)
        block_start -= block_size
        file.seek(block_start)
        content = file.read(block_size) + rest
        rest, *lines = content.split(b"\n")
        position = block_start + len(content)
        for line in reversed(lines):
            position -= len(line)
            if is_complete:
                yield position, line
            is_complete = True  # all others end with a line break
            position -= 1
    if is_complete and rest:
        yield 0, rest
