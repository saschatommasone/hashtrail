"""Commands that find files: find (by name, size, date or hash), and where (every place of one content)."""

from typing import Annotated, Optional

import typer

from hashtrail.analysis.blind_spots import doubts_about_places
from hashtrail.analysis.file_history import describe_sightings, doubts_about_sightings, resolve_content_hash, sightings_of_content
from hashtrail.analysis.file_search import FileQuery, find_files
from hashtrail.catalog.database import one_moment
from hashtrail.catalog.discards import describe_mark
from hashtrail.catalog.roots import known_names
from hashtrail.cli.app import FIND, app, catalog_connection
from hashtrail.cli.options import FormatOption, LimitOption, RootsOption, rows_to_show
from hashtrail.output import Column, OutputFormat, print_rows, say, say_aside, say_doubts
from hashtrail.timestamps import format_local, parse_period
from hashtrail.units import format_size, parse_size, with_note


@app.command(rich_help_panel=FIND)
def find(
    ctx: typer.Context,
    words: Annotated[
        Optional[list[str]],
        typer.Argument(
            help="Parts of the file's name, or of the folders above it, in any order. With * or ?, the whole name, "
            "e.g. '*.jpg' (in quotes). Or its SHA-256: the first 8 digits are enough.",
        ),
    ] = None,
    root: RootsOption = None,
    min_size: Annotated[Optional[str], typer.Option(help="Only files of at least this size, e.g. 1GB.")] = None,
    max_size: Annotated[Optional[str], typer.Option(help="Only files of at most this size.")] = None,
    changed_from: Annotated[
        Optional[str], typer.Option("--from", help="Changed on this day or later, e.g. 2026-01-31, 2026-01 or 2026.")
    ] = None,
    changed_until: Annotated[
        Optional[str], typer.Option("--until", help="Changed on this day or earlier. (The same as --from: only then.)")
    ] = None,
    gone: Annotated[bool, typer.Option("--gone", help="Also files that aren't there anymore.")] = False,
    limit: LimitOption = 100,
    output_format: FormatOption = OutputFormat.table,
) -> None:
    """Find files by name, size, date or hash, also on disks that aren't connected.

    Shows what the last scans have found, those with all words in their own name first, then the newest ones.
    """
    with catalog_connection(ctx) as db, one_moment(db):
        query = FileQuery(
            words=" ".join(words or []),
            root_names=tuple(known_names(db, root or [])),
            min_size=min_size and parse_size(min_size),
            max_size=max_size and parse_size(max_size),
            changed_from=changed_from and parse_period(changed_from)[0],
            changed_until=changed_until and parse_period(changed_until)[1],
            also_gone=gone,
        )
        result = find_files(db, query, rows_to_show(ctx, limit, output_format))
        doubts = doubts_about_places(db, query.root_names)

    rows = [
        {
            "location": file.location.label,
            "size": file.size,
            "changed_at": file.changed_at,
            "state": with_note(file.state, file.note) if output_format is OutputFormat.table else file.state,
            "note": file.note,
            "gone_since": file.gone_since,
            "sha256": file.sha256.hex(),
        }
        for file in result.files
    ]
    columns = [
        Column("location", "File"),
        Column("size", "Size", format_size, align_right=True),
        Column("changed_at", "Changed", format_local),
        Column("state", "State" if any(file.state for file in result.files) else ""),
        Column("gone_since", "Gone since" if gone else "", format_local),
        Column("note"),
        Column("sha256"),
    ]
    print_rows(rows, columns, output_format, if_empty=result.describe())
    if output_format is OutputFormat.table and result.count:
        more = " (--limit 0 shows all)" if result.count > len(result.files) else ""
        say(f"{result.describe()}{more}")
    say_doubts(doubts, output_format)


@app.command(rich_help_panel=FIND)
def where(
    ctx: typer.Context,
    what: Annotated[
        str,
        typer.Argument(
            metavar="FILE",
            help="A file on this computer, a file in the catalog (ROOT:PATH, it may be gone by now), or a SHA-256 hash (the first "
            "digits are enough).",
        ),
    ],
    output_format: FormatOption = OutputFormat.table,
) -> None:
    """Show every place where a file's content is now, or was before, under any name.

    Places on connected disks are looked at right now ("there"). The others are only known from the last
    scan ("there at the last scan"). "The same file" is no copy: it is one of the others, reached in another way.
    """
    with catalog_connection(ctx) as db:
        sha256 = resolve_content_hash(db, what)
        with one_moment(db):
            sightings = sightings_of_content(db, sha256, read_again=True)
            doubts, mark = doubts_about_sightings(db, sightings), describe_mark(db, sha256)

    rows = [
        {
            "location": sighting.location.label,
            "state": with_note(sighting.state, sighting.note) if output_format is OutputFormat.table else sighting.state,
            "note": sighting.note,
            "since": sighting.added_at,
            "until": sighting.removed_at,
        }
        for sighting in sightings
    ]
    columns = [
        Column("location", "Where"),
        Column("state", "State"),
        Column("since", "Since", format_local),
        Column("until", "Until", format_local),
        Column("note"),
    ]
    print_rows(rows, columns, output_format, if_empty=describe_sightings(sightings))
    if output_format is OutputFormat.table and sightings:
        say(describe_sightings(sightings))
    if mark:
        (say if output_format is OutputFormat.table else say_aside)(mark)
    say_doubts(doubts, output_format)
