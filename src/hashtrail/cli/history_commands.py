"""Commands about the past: diff (changes between scans), history (of a file), where (a content is)."""

from collections import Counter
from typing import Annotated, Optional

import typer

from hashtrail.analysis.blind_spots import doubts_about_places
from hashtrail.analysis.changes import ADDED, MODIFIED, MOVED, REMOVED, changes_between
from hashtrail.analysis.file_history import (
    LAST_SEEN,
    describe_sightings,
    resolve_content_hash,
    sightings_of_content,
    versions_of_file,
)
from hashtrail.catalog.roots import require_root
from hashtrail.catalog.scans import latest_scan_id, previous_scan_id, resolve_scan_reference
from hashtrail.cli.app import PAST, app, catalog_connection
from hashtrail.cli.options import FormatOption, LimitOption
from hashtrail.errors import HashtrailError
from hashtrail.output import Column, OutputFormat, print_rows, say, say_doubts
from hashtrail.paths import location
from hashtrail.scan.targets import resolve_location
from hashtrail.timestamps import format_local
from hashtrail.units import format_size


def _until(moment: str | None) -> str:
    """For tables: when something ended, or that it hasn't."""
    return format_local(moment) if moment else "still there"


@app.command(rich_help_panel=PAST)
def diff(
    ctx: typer.Context,
    root_name: Annotated[str, typer.Argument(metavar="ROOT", help="Name of the root (see: hashtrail roots).")],
    from_scan: Annotated[
        Optional[str],
        typer.Option("--from", help="Compare with the state after this scan (id or date). Default: the scan before --to."),
    ] = None,
    to_scan: Annotated[
        Optional[str], typer.Option("--to", help="Up to the state after this scan (id or date). Default: the latest scan.")
    ] = None,
    limit: LimitOption = 200,
    output_format: FormatOption = OutputFormat.table,
) -> None:
    """Show what changed in a root since the scan before: added, removed, changed and moved files."""
    with catalog_connection(ctx) as db:
        root = require_root(db, root_name)
        to_id = resolve_scan_reference(db, root.id, to_scan) if to_scan else latest_scan_id(db, root.id)
        if to_id is None:
            raise HashtrailError(f"Root {root.name!r} has no scans yet.")
        from_id = resolve_scan_reference(db, root.id, from_scan) if from_scan else previous_scan_id(db, root.id, to_id)
        if from_id >= to_id:
            raise HashtrailError(f"--from (scan {from_id}) must be an earlier scan than --to (scan {to_id}).")
        changes = changes_between(db, root.id, from_id, to_id)

    is_table = output_format is OutputFormat.table
    shown = changes[:limit] if limit and is_table else changes  # programs get everything
    rows = [
        {"change": change.kind, "path": change.path, "was_at": change.old_path, "size": change.size}
        for change in shown
    ]
    columns = [
        Column("change", "Change"),
        Column("path", "Path"),
        Column("was_at", "Was at"),
        Column("size", "Size", format_size, align_right=True),
    ]
    since = f"from scan {from_id} to scan {to_id}" if from_id else f"in the first scan ({to_id})"
    print_rows(rows, columns, output_format, if_empty=f"Nothing changed in {root.name} {since}.")
    if is_table and changes:
        kinds = Counter(change.kind for change in changes)
        more = f" The first {len(shown):,} are shown (--limit 0 shows all)." if len(shown) < len(changes) else ""
        say(
            f"{root.name} {since}: {kinds[ADDED]:,} added, {kinds[MODIFIED]:,} modified, "
            f"{kinds[MOVED]:,} moved, {kinds[REMOVED]:,} removed.{more}"
        )


@app.command(rich_help_panel=PAST)
def history(
    ctx: typer.Context,
    file: Annotated[
        str, typer.Argument(metavar="FILE", help="A file in the catalog: ROOT:PATH or a normal path. It may be gone by now.")
    ],
    output_format: FormatOption = OutputFormat.table,
) -> None:
    """Show every version of a file: when it appeared, changed and disappeared."""
    with catalog_connection(ctx) as db:
        root, path = resolve_location(db, file)
        versions = versions_of_file(db, root.id, path)
    if not versions:
        raise HashtrailError(f"The catalog has never seen a file {location(root.name, path)}.")

    rows = [
        {
            "version": number,
            "sha256": version.sha256.hex(),
            "size": version.size,
            "added_in_scan": version.added_in_scan,
            "added_at": version.added_at,
            "removed_in_scan": version.removed_in_scan,
            "removed_at": version.removed_at,
        }
        for number, version in enumerate(versions, start=1)
    ]
    columns = [
        Column("version", "Version", align_right=True),
        Column("sha256", "Content", lambda sha256: f"{sha256[:16]}…"),
        Column("size", "Size", format_size, align_right=True),
        Column("added_at", "From", format_local),
        Column("added_in_scan", "(scan)", align_right=True),
        Column("removed_at", "Until", _until),
        Column("removed_in_scan", "(scan)", align_right=True),
    ]
    print_rows(rows, columns, output_format)


@app.command(rich_help_panel=PAST)
def where(
    ctx: typer.Context,
    what: Annotated[
        str,
        typer.Argument(
            metavar="FILE",
            help="A file on this computer, a file in the catalog (ROOT:PATH, it may be gone by now), or a SHA-256 hash.",
        ),
    ],
    output_format: FormatOption = OutputFormat.table,
) -> None:
    """Show every place where a file's content is now, or was before, under any name.

    Places on connected disks are looked at right now ("there"). The others are only known from the last
    scan ("there at the last scan").
    """
    with catalog_connection(ctx) as db:
        sha256 = resolve_content_hash(db, what)
        sightings = sightings_of_content(db, sha256)
        not_seen_now = {sighting.location.root_name for sighting in sightings if sighting.state == LAST_SEEN}
        doubts = doubts_about_places(db, sorted(not_seen_now)) if not_seen_now else []

    rows = [
        {
            "location": sighting.location.label,
            "state": sighting.state,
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
    ]
    print_rows(rows, columns, output_format, if_empty=describe_sightings(sightings))
    if output_format is OutputFormat.table and sightings:
        say(describe_sightings(sightings))
    say_doubts(doubts, output_format)
