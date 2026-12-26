"""Commands that show and manage what the catalog holds: roots, scans, export, excludes, schedule, rename, forget."""

import shlex
import sqlite3
import sys
from enum import Enum
from pathlib import Path
from typing import Annotated, Optional

import structlog
import typer

from hashtrail.catalog.lock import catalog_lock
from hashtrail.catalog.roots import (
    describe_state,
    forget_root,
    list_roots,
    rename_root,
    require_root,
    root_summaries,
    set_root_excludes,
    set_root_schedule,
)
from hashtrail.catalog.scans import list_scans, resolve_scan_reference
from hashtrail.catalog.unreadable import list_unreadable, problems_first
from hashtrail.cli.app import CATALOG, app, catalog_connection
from hashtrail.cli.options import FormatOption
from hashtrail.export import snapshot_files, write_manifest, write_manifest_file
from hashtrail.output import Column, OutputFormat, print_rows, say, say_aside
from hashtrail.paths import location
from hashtrail.scan.excludes import DEFAULT_EXCLUDE_PATTERNS, ExcludeRules
from hashtrail.scan.schedule import SCHEDULES, describe_schedule, is_due
from hashtrail.timestamps import format_local
from hashtrail.units import format_count, format_size, plural

log = structlog.get_logger(__name__)

RootArgument = Annotated[str, typer.Argument(metavar="ROOT", help="Name of the root (see: hashtrail roots).")]

NOTHING_SCANNED = "The catalog is empty. Scan a folder first, e.g.: hashtrail scan ~/Pictures"

Schedule = Enum("Schedule", {name: name for name in (*SCHEDULES, "off")}, type=str)  # what can be typed


@app.command(rich_help_panel=CATALOG)
def roots(
    ctx: typer.Context,
    unreadable: Annotated[
        bool, typer.Option("--unreadable", help="List the files and folders the last scans couldn't read.")
    ] = False,
    output_format: FormatOption = OutputFormat.table,
) -> None:
    """List the roots: the folder trees that were scanned, with their current size."""
    with catalog_connection(ctx) as db:
        if unreadable:
            _print_unreadable(db, output_format)
            return
        rows = [{**summary, "state": describe_state(summary)} for summary in root_summaries(db)]
    columns = [
        Column("name", "Root"),
        Column("address", "Folder"),
        Column("path"),
        Column("host"),
        Column("files", "Files", format_count, align_right=True),
        Column("bytes", "Size", format_size, align_right=True),
        Column("only_in_cloud", "Only in cloud", format_count, align_right=True),
        Column("last_scan", "Last scan", format_local),
        Column("schedule", "Schedule", describe_schedule),
        Column("unreadable"),
        Column("state", "State"),
    ]
    print_rows(rows, columns, output_format, if_empty=NOTHING_SCANNED)


def _print_unreadable(db: sqlite3.Connection, output_format: OutputFormat) -> None:
    rows = [
        {"location": location(root.name, problem.path), "reason": problem.reason}
        for root in list_roots(db)
        for problem in problems_first(list_unreadable(db, root.id))
    ]
    columns = [Column("location", "File or folder"), Column("reason", "Reason")]
    print_rows(rows, columns, output_format, if_empty="The last scans could read everything.")


@app.command(rich_help_panel=CATALOG)
def scans(
    ctx: typer.Context,
    root: Annotated[Optional[str], typer.Argument(metavar="ROOT", help="Only list the scans of this root.")] = None,
    output_format: FormatOption = OutputFormat.table,
) -> None:
    """List all scans and imports, oldest first, with what each of them changed."""
    with catalog_connection(ctx) as db:
        root_id = require_root(db, root).id if root else None
        rows = list_scans(db, root_id)
    columns = [
        Column("id", "Scan", align_right=True),
        Column("root", "Root"),
        Column("subtree", "Part", lambda subtree: subtree or "(all)"),
        Column("kind", "Kind"),
        Column("status", "Status"),
        Column("started_at", "Started", format_local),
        Column("added", "Added", format_count, align_right=True),
        Column("modified", "Changed", format_count, align_right=True),
        Column("removed", "Removed", format_count, align_right=True),
        Column("bytes_hashed", "Read", format_size, align_right=True),
        Column("only_in_cloud", "Only in cloud", format_count, align_right=True),
        Column("errors", "Unreadable", format_count, align_right=True),
    ]
    print_rows(rows, columns, output_format, if_empty=NOTHING_SCANNED)


@app.command(rich_help_panel=CATALOG)
def export(
    ctx: typer.Context,
    root_name: RootArgument,
    at: Annotated[
        Optional[str],
        typer.Option(
            help="The state after this scan: a scan id, or a date/time meaning the last scan "
            "until then (e.g. 2026-01-31). Default: the current state."
        ),
    ] = None,
    absolute: Annotated[
        bool, typer.Option("--absolute", help="Write absolute paths (in the root's folder) instead of relative ones.")
    ] = False,
    output: Annotated[
        Optional[Path], typer.Option("--output", "-o", help="Write to this file instead of stdout.")
    ] = None,
) -> None:
    """Write the files of a root, now or after an earlier scan, as a list of hashes (like sha256sum)."""
    with catalog_connection(ctx) as db:
        root = require_root(db, root_name)
        scan_id = resolve_scan_reference(db, root.id, at) if at else None
        path_prefix = f"{root.path}/" if absolute else ""
        if output is None:
            count = write_manifest(snapshot_files(db, root, after_scan=scan_id), sys.stdout, path_prefix)
            log.info("export.finished", root=root.name, after_scan=scan_id, files=count, output="stdout")
        else:
            count = write_manifest_file(db, root, output, after_scan=scan_id, path_prefix=path_prefix)
            say_aside(f"Wrote {plural(count, 'file')} to {output}.")


@app.command(rich_help_panel=CATALOG)
def excludes(
    ctx: typer.Context,
    root_name: RootArgument,
    add: Annotated[
        Optional[list[str]], typer.Option("--add", help="Also skip names like this, e.g. '*.tmp'.")
    ] = None,
    remove: Annotated[
        Optional[list[str]], typer.Option("--remove", help="Don't skip names like this anymore.")
    ] = None,
    defaults: Annotated[
        Optional[bool],
        typer.Option("--defaults/--no-defaults", help="Skip the usual clutter, too (thumbnails, recycle bins, ...)."),
    ] = None,
) -> None:
    """Show or change which names scans of a root skip. Changes take effect with the next scan."""
    with catalog_connection(ctx) as db:
        root = require_root(db, root_name)
        rules = ExcludeRules.from_text(root.excludes)
        if add or remove or defaults is not None:
            with catalog_lock(db):
                kept = [pattern for pattern in rules.own_patterns if pattern not in (remove or [])]
                use_defaults = rules.use_defaults if defaults is None else defaults
                rules = ExcludeRules([*kept, *(add or [])], use_defaults)
                set_root_excludes(db, root, rules.to_text())
    say(f"Scans of {root.name} skip files and folders with these names:")
    say(f"  own patterns: {', '.join(rules.own_patterns) or 'none'}")
    say(f"  the usual clutter: {', '.join(DEFAULT_EXCLUDE_PATTERNS) if rules.use_defaults else 'not skipped'}")


@app.command(rich_help_panel=CATALOG)
def schedule(
    ctx: typer.Context,
    root_name: RootArgument,
    how_often: Annotated[
        Optional[Schedule], typer.Argument(metavar="[day|week|month|off]", help="Scan it every day, week or month, or not.")
    ] = None,
) -> None:
    """Show or change how often a root is scanned automatically.

    The window does that as long as it is open. On a Mac, it can also happen while the window is closed:
    hashtrail background on

    On other systems, run this regularly, e.g. as a cron job: hashtrail scan --due
    """
    with catalog_connection(ctx) as db:
        root = require_root(db, root_name)
        if how_often is not None:
            with catalog_lock(db):
                root = set_root_schedule(db, root, None if how_often.value == "off" else how_often.value)
        due = " A scan is due now." if is_due(db, root) else ""
    say(f"Automatic scans of {root.name}: {describe_schedule(root.schedule)}.{due}")


@app.command(rich_help_panel=CATALOG)
def rename(
    ctx: typer.Context,
    root_name: RootArgument,
    new_name: Annotated[str, typer.Argument(metavar="NEW_NAME", help="Its new name.")],
) -> None:
    """Give a root another name."""
    with catalog_connection(ctx) as db, catalog_lock(db):
        root = require_root(db, root_name)
        rename_root(db, root, new_name)
    say(f"{root_name} is now called {new_name}.")


@app.command(rich_help_panel=CATALOG)
def forget(
    ctx: typer.Context,
    root_name: RootArgument,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation.")] = False,
) -> None:
    """Remove a root from the catalog. Your files are not touched, and its history is kept in a copy of the catalog."""
    with catalog_connection(ctx) as db:
        root = require_root(db, root_name)
        [summary] = [summary for summary in root_summaries(db) if summary["name"] == root.name]
        if not yes:
            typer.confirm(
                f"Remove {root.name} ({root.address}, {plural(summary['files'], 'file')}) from the catalog? The files "
                "on the disk are not touched, and a copy of the catalog with the whole history is saved before.",
                abort=True,
            )
        with catalog_lock(db):
            copy = forget_root(db, root)
    say(f"{root.name} is no longer in the catalog. Its files were not touched.")
    if copy is not None:
        say(f"Its history is in {copy}. To see it: hashtrail --catalog {shlex.quote(str(copy))} scans", style="dim")
