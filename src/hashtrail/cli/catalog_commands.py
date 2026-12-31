"""Commands that show and manage what the catalog holds: roots, scans, export, excludes, skipped, schedule, rename, forget, backup."""

import shlex
import sqlite3
import sys
from enum import Enum
from pathlib import Path
from typing import Annotated, Optional

import structlog
import typer

from hashtrail.analysis.skipped import look_at_skipped, skipped_by_last_scan
from hashtrail.backups import back_up, back_up_if_due, choose_folder, look_at_backups, switch
from hashtrail.catalog.lock import catalog_lock
from hashtrail.catalog.roots import (
    describe_state,
    forget_root,
    list_roots,
    rename_root,
    require_root,
    root_summaries,
    set_root_backup,
    set_root_excludes,
    set_root_note,
    set_root_schedule,
)
from hashtrail.catalog.scans import list_scans, resolve_scan_reference
from hashtrail.catalog.unreadable import list_unreadable, problems_first
from hashtrail.cli.app import CATALOG, app, catalog_connection
from hashtrail.cli.options import FormatOption, LimitOption, rows_to_show
from hashtrail.errors import HashtrailError
from hashtrail.export import snapshot_files, write_manifest, write_manifest_file
from hashtrail.output import Column, OutputFormat, print_rows, say, say_answer, say_aside
from hashtrail.paths import location
from hashtrail.restoring import find_backup, restore
from hashtrail.scan.excludes import DEFAULT_EXCLUDE_PATTERNS, ExcludeRules
from hashtrail.scan.schedule import SCHEDULES, describe_schedule, is_due
from hashtrail.scan.targets import local_path
from hashtrail.timestamps import format_day, format_local, to_utc_text
from hashtrail.units import format_count, format_size, plural

log = structlog.get_logger(__name__)

RootArgument = Annotated[str, typer.Argument(metavar="ROOT", help="Name of the root (see: hashtrail roots).")]

NOTHING_SCANNED = "The catalog is empty. Scan a folder first, e.g.: hashtrail scan ~/Pictures"

Schedule = Enum("Schedule", {name: name for name in (*SCHEDULES, "off")}, type=str)  # what can be typed


class Backups(str, Enum):
    """What `hashtrail backup` can be told to do."""

    now = "now"
    on = "on"
    off = "off"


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
        Column("last_verify", "Verified", lambda moment: format_day(moment) or "never"),
        Column("schedule", "Schedule", describe_schedule),
        Column("unreadable"),
        Column("damaged"),
        Column("state", "State"),
        Column("note", "Note" if any(row["note"] for row in rows) else "", lambda note: note or ""),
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
def skipped(
    ctx: typer.Context,
    root_name: RootArgument,
    look: Annotated[
        bool,
        typer.Option(
            "--look",
            help="Look at the disk right now, and count the files in the skipped folders. That can take some minutes on a network disk.",
        ),
    ] = False,
    places: Annotated[bool, typer.Option("--places", help="List every single file and folder that is skipped. (Also looks at the disk.)")] = False,
    limit: LimitOption = 100,
    output_format: FormatOption = OutputFormat.table,
) -> None:
    """Show what scans of a root skip, and how much that is, e.g. if your NAS counts more files than hashtrail.

    Without options, it is what the last scan has counted. To change what is skipped: hashtrail excludes.
    """
    with catalog_connection(ctx) as db:
        root = require_root(db, root_name)
        report = look_at_skipped(db, root) if look or places else skipped_by_last_scan(db, root)
    if places:
        rows = [{"location": place, "name": name.name} for name in report.names for place in name.places]
        columns = [Column("location", "Skipped"), Column("name", "Because of")]
    else:
        rows = [vars(name) for name in report.names]
        columns = [
            Column("name", "Skipped"),
            Column("folders", "Folders", format_count, align_right=True),
            Column("files", "Files", format_count, align_right=True),
        ]
        if look:
            columns += [
                Column("files_inside", "Files in these folders", format_count, align_right=True),
                Column("bytes", "Size", format_size, align_right=True),
            ]
    most = rows_to_show(ctx, limit, output_format)
    if rows or output_format is not OutputFormat.table:
        print_rows(rows[:most], columns, output_format)
    if most is not None and len(rows) > most and output_format is OutputFormat.table:
        say(f"... and {len(rows) - most:,} more (--limit 0 shows all of them)", style="dim")
    say_answer(report.verdict, report.remarks, output_format)
    if not (look or places) and report.names:
        say_aside(f"To count the files in these folders, too: hashtrail skipped {shlex.quote(root.name)} --look", style="dim")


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
def note(
    ctx: typer.Context,
    root_name: RootArgument,
    text: Annotated[
        Optional[str], typer.Argument(metavar="TEXT", help="E.g. 'the blue one, in the drawer'. '' removes the note. Without it, the note is shown.")
    ] = None,
) -> None:
    """Write a note about a root, e.g. where its disk is. It is shown whenever that disk is needed, but isn't connected."""
    with catalog_connection(ctx) as db:
        root = require_root(db, root_name)
        if text is None:
            say(root.note or f"There is no note about {root.name}.")
            return
        with catalog_lock(db):
            root = set_root_note(db, root, text)
    say(f"The note about {root.name}: {root.note}" if root.note else f"There is no note about {root.name} anymore.")


class OnOrOff(str, Enum):
    """What can be written after a command that switches something."""

    on = "on"
    off = "off"


@app.command(rich_help_panel=CATALOG)
def wanted(
    ctx: typer.Context,
    root_name: RootArgument,
    is_backup: Annotated[Optional[OnOrOff], typer.Argument(metavar="[on|off]", help="on: this root is a backup.")] = None,
) -> None:
    """Say that a root is a backup, so that its copies are wanted.

    Then `dupes` and `dirs` only show what is really too much, and `cleanup` doesn't remove a file just because the backup has a
    copy. It doesn't change what `covered` and the other checks say.
    """
    with catalog_connection(ctx) as db:
        root = require_root(db, root_name)
        if is_backup is not None:
            with catalog_lock(db):
                root = set_root_backup(db, root, is_backup is OnOrOff.on)
    say(f"{root.name} is a backup: copies there are wanted." if root.is_backup else f"{root.name} is no backup: copies there count as duplicates.")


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


@app.command(rich_help_panel=CATALOG)
def backup(
    ctx: typer.Context,
    what: Annotated[
        Optional[Backups],
        typer.Argument(metavar="[now|on|off]", help="Make a backup now, or switch the automatic ones on or off. Else, list them."),
    ] = None,
    folder: Annotated[
        Optional[str], typer.Option(help="Keep the backups in this folder from now on, best on another disk. It gets a subfolder.")
    ] = None,
    restore_name: Annotated[
        Optional[str],
        typer.Option(
            "--restore",
            help="Go back to this backup: the name of its folder, or its path, or: last. What is in the catalog now is saved before.",
        ),
    ] = None,
    output_format: FormatOption = OutputFormat.table,
) -> None:
    """List the backups of the catalog and the log, make one, go back to one, or choose where they are.

    hashtrail makes one by itself once a day, after a scan or an import. To look at one of them:
    hashtrail --catalog BACKUP/catalog.db scans
    """
    if folder is not None and what is Backups.off:
        raise HashtrailError("Either choose a folder for the backups, or switch them off.")
    if restore_name is not None:
        if folder is not None or what is not None:
            raise HashtrailError("Going back to a backup can't be combined with anything else.")
        catalog = ctx.obj.catalog_path
        restored = restore(catalog, find_backup(catalog, restore_name))
        say(f"The catalog is as it was on {restored.backup.made_at:%Y-%m-%d %H:%M}. Scan again, so that it knows how your files are now.")
        if restored.saved_as is not None:
            say(f"What was in it before is saved as {restored.saved_as}.")
        return
    with catalog_connection(ctx) as db:
        if folder is not None or what is Backups.now:
            made = back_up(db) if folder is None else choose_folder(db, local_path(folder))
            say(f"The catalog and the log are saved in {made.folder} ({format_size(made.size)}).")
            return
        if what is not None:
            switch(ctx.obj.catalog_path, is_on=what is Backups.on)
            back_up_if_due(db)  # a problem is shown below
        overview = look_at_backups(db)
    rows = [{"made_at": to_utc_text(saved.made_at), "size": saved.size, "folder": str(saved.folder)} for saved in overview.backups]
    columns = [
        Column("made_at", "Backup of", format_local),
        Column("size", "Size", format_size, align_right=True),
        Column("folder", "Folder"),
    ]
    if rows or output_format is not OutputFormat.table:
        print_rows(rows, columns, output_format)
    if output_format is OutputFormat.table:
        say(f"{overview.when} {overview.what}")
        if overview.problem:
            say(f"- {overview.problem}", style="yellow")
        if overview.is_on_same_disk:
            say(
                "- They are on the same disk as the catalog, so they don't help if it breaks. To keep them on another one: "
                "hashtrail backup --folder FOLDER"
            )
