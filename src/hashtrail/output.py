"""Printing for the command line: results as a table for people, or as CSV or JSON for programs.

Results go to stdout; errors, progress and log events go to stderr. So `hashtrail dupes
-f csv > dupes.csv` gives a clean file.
"""

import csv
import json
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any

from rich.console import Console
from rich.table import Table
from rich.text import Text

from hashtrail.paths import without_surrogates


class OutputFormat(str, Enum):
    """How a report is printed."""

    table = "table"
    csv = "csv"
    json = "json"


def _as_text(value: Any) -> str:
    return "" if value is None else str(value)


@dataclass(frozen=True)
class Column:
    """What a table shows of its rows, which are dicts. The GUI's tables use it, too."""

    key: str  # key of the value in each row
    title: str = ""  # column heading in tables; a column without one is only in CSV and JSON
    show: Callable[[Any], str] = _as_text  # how a table shows the value; CSV/JSON get it as is
    align_right: bool = False


def print_rows(
    rows: Sequence[dict], columns: Sequence[Column], output_format: OutputFormat, if_empty: str = "Nothing found."
) -> None:
    """Print rows (dicts) with the given columns in the chosen format.

    `if_empty` is printed instead of a table without rows.
    """
    if output_format is OutputFormat.csv:
        writer = csv.writer(sys.stdout)
        writer.writerow(column.key for column in columns)
        writer.writerows([_printable(row.get(column.key)) for column in columns] for row in rows)
    elif output_format is OutputFormat.json:
        selected = [{column.key: _printable(row.get(column.key)) for column in columns} for row in rows]
        json.dump(selected, sys.stdout, indent=2, ensure_ascii=False)
        sys.stdout.write("\n")
    elif not rows:
        say(if_empty)
    else:
        _print_table(rows, [column for column in columns if column.title])


def _print_table(rows: Sequence[dict], columns: Sequence[Column]) -> None:
    table = Table(header_style="bold")
    for column in columns:
        table.add_column(column.title, justify="right" if column.align_right else "left", overflow="fold")
    for row in rows:
        # Text(...) shows values literally: a folder named "[2019]" isn't read as markup.
        table.add_row(*(Text(_printable(column.show(row.get(column.key)))) for column in columns))
    # In a terminal, long paths are broken to fit its width. In a pipe or file, they aren't.
    Console(width=None if sys.stdout.isatty() else 100_000).print(table)


def say(text: str, style: str = "") -> None:
    """Print a sentence for the user (on stdout), e.g. the result of a check."""
    Console().print(Text(_printable(text), style), soft_wrap=True)


def say_doubts(doubts: Sequence[str], output_format: OutputFormat) -> None:
    """Why an answer may be too good (see analysis/blind_spots.py). CSV and JSON have no place for that."""
    say_doubt = say if output_format is OutputFormat.table else say_aside
    for doubt in doubts:
        say_doubt(f"But: {doubt}", style="yellow")


def say_answer(verdict: str, remarks: Iterable[str], output_format: OutputFormat, style: str = "") -> None:
    """The answer in words, and what the user has to know about it. An empty list in CSV or JSON doesn't tell whether that is good news."""
    say_it = say if output_format is OutputFormat.table else say_aside
    say_it(verdict, style=style)
    for remark in remarks:
        say_it(f"- {remark}")


def say_aside(text: str, style: str = "") -> None:
    """Print something that isn't part of the result, e.g. an error: it goes to stderr."""
    Console(stderr=True).print(Text(_printable(text), style), soft_wrap=True)


def _printable(value: Any) -> Any:
    """A path on the disk, or something that was typed, can have bytes in it that aren't valid UTF-8."""
    return without_surrogates(value) if isinstance(value, str) else value
