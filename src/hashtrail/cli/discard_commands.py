"""The command discard: remember that something was thrown away on purpose."""

import sqlite3
from typing import Annotated, Optional

import typer

from hashtrail.analysis.discarding import mark_as_discarded, plan_discarding
from hashtrail.catalog.discards import DiscardedContent, contents_of, list_discards, require_discard, take_back
from hashtrail.cli.app import BACKUPS, app, catalog_connection
from hashtrail.cli.options import FormatOption, LimitOption, rows_to_show
from hashtrail.errors import HashtrailError
from hashtrail.output import Column, OutputFormat, print_rows, say, say_answer
from hashtrail.timestamps import format_local
from hashtrail.units import format_count, format_size, plural


@app.command(rich_help_panel=BACKUPS)
def discard(
    ctx: typer.Context,
    what: Annotated[
        Optional[list[str]],
        typer.Argument(
            help="Files or folders (ROOT:PATH or a normal path, also if they are gone), or SHA-256 hashes. Without any, the marks are listed."
        ),
    ] = None,
    note: Annotated[str, typer.Option(help="Why, e.g. 'all blurred'.")] = "",
    also_copies: Annotated[
        bool, typer.Option("--also-copies", help="Also mark contents that exist somewhere else, too. Otherwise, you may still want these copies.")
    ] = False,
    show: Annotated[Optional[int], typer.Option(metavar="NUMBER", help="List what this mark stands for.")] = None,
    undo: Annotated[Optional[int], typer.Option(metavar="NUMBER", help="Take this mark back: its contents matter again.")] = None,
    limit: LimitOption = 100,
    output_format: FormatOption = OutputFormat.table,
) -> None:
    """Say that a file or folder was discarded on purpose, so that nobody misses it.

    `lost` doesn't list its contents anymore, and other checks don't ask for a copy of them. hashtrail recognises them wherever they turn up again,
    under any name. Of a folder, only those are marked that exist nowhere else. hashtrail deletes nothing: files that are still there stay.
    """
    if sum((bool(what), show is not None, undo is not None)) > 1:
        raise HashtrailError("Please do one thing after the other: mark something, --show or --undo.")
    if (note or also_copies) and not what:
        raise HashtrailError("Say what was discarded: a file, a folder or a hash.")
    with catalog_connection(ctx) as db:
        if undo is not None:
            mark = take_back(db, undo)
            say(f"{mark.what} doesn't count as discarded anymore ({plural(mark.contents, 'content')}).")
            return
        if show is not None:
            mark = require_discard(db, show)
            _print_contents(ctx, contents_of(db, show), limit, output_format, title=mark.label)
            return
        if what:
            for text in what:
                _mark(db, text, also_copies, note)
            return
        marks = list_discards(db)
    rows = [
        {
            "number": mark.id,
            "discarded_at": mark.discarded_at,
            "what": mark.what,
            "contents": mark.contents,
            "size": mark.bytes,
            "still_there": mark.still_there,
            "note": mark.note,
        }
        for mark in marks
    ]
    columns = [
        Column("number", "No.", align_right=True),
        Column("discarded_at", "Discarded", format_local),
        Column("what", "What"),
        Column("contents", "Contents", format_count, align_right=True),
        Column("size", "Size", format_size, align_right=True),
        Column("still_there", "Still there", format_count, align_right=True),
        Column("note", "Note" if any(mark.note for mark in marks) else ""),
    ]
    print_rows(rows[: rows_to_show(ctx, limit, output_format)], columns, output_format, if_empty="Nothing was discarded on purpose so far.")
    if output_format is OutputFormat.table and rows:
        say("What a mark stands for: hashtrail discard --show NUMBER. To take it back: hashtrail discard --undo NUMBER", style="dim")


def _mark(db: sqlite3.Connection, what: str, also_copies: bool, note: str) -> None:
    """Mark something as discarded on purpose, and say what that means."""
    plan = plan_discarding(db, what, also_copies)
    remarks = plan.remarks
    if plan.contents:
        mark = mark_as_discarded(db, plan, note)
        say(
            f"{plural(len(plan.contents), 'content')} ({format_size(plan.bytes)}) of {plan.what} "
            f"{'counts' if len(plan.contents) == 1 else 'count'} as discarded on purpose now."
        )
        remarks = [*remarks, f"To take that back: hashtrail discard --undo {mark.id}"]
    else:
        say(plan.verdict, style="yellow")
    for remark in remarks:
        say(f"- {remark}")


def _print_contents(ctx: typer.Context, contents: list[DiscardedContent], limit: int, output_format: OutputFormat, title: str) -> None:
    shown = contents[: rows_to_show(ctx, limit, output_format)]
    rows = [{"place": content.place or "", "size": content.size, "sha256": content.sha256.hex()} for content in shown]
    columns = [Column("place", "Was at"), Column("size", "Size", format_size, align_right=True), Column("sha256", "SHA-256")]
    say_answer(f"Discarded on {title}", [], output_format)
    print_rows(rows, columns, output_format)
    if len(shown) < len(contents) and output_format is OutputFormat.table:
        say(f"The first {len(shown):,} of {len(contents):,} are shown (--limit 0 shows all).")
