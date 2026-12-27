"""Commands that check whether data is safe: covered, rescue, unique and lost."""

import shlex
from pathlib import Path
from typing import Annotated, Optional

import typer

from hashtrail.analysis.backup_checks import files_without_copy_in_other_roots, find_lost_contents
from hashtrail.analysis.blind_spots import doubts_about_backups, doubts_about_losses
from hashtrail.analysis.copying import plan_copying
from hashtrail.analysis.coverage import CoverageReport, check_coverage
from hashtrail.catalog.roots import known_names, require_root
from hashtrail.catalog.unreadable import hints_for
from hashtrail.cli.app import BACKUPS, app, catalog_connection
from hashtrail.cli.options import FormatOption, LimitOption, MinSizeOption, RootsOption
from hashtrail.errors import HashtrailError
from hashtrail.copy_script import save_script, what_next
from hashtrail.output import Column, OutputFormat, print_rows, say, say_doubts
from hashtrail.scan.targets import local_path, resolve_location
from hashtrail.timestamps import format_local
from hashtrail.units import format_size, parse_size, plural

# `covered` ends with 1 if the folder must not be deleted. With this code, everything seems to be fine, but
# not everything could be looked at. It isn't 0, so that "covered X && rm -r X" doesn't rely on old knowledge.
EXIT_CODE_NOT_SEEN_NOW = 3
VERDICT_COLORS = {"good": "green", "neutral": "yellow", "bad": "red"}


@app.command(rich_help_panel=BACKUPS)
def covered(
    ctx: typer.Context,
    folder_text: Annotated[
        str, typer.Argument(metavar="FOLDER", help="A scanned folder: ROOT:PATH (e.g. pool:old/2015) or a normal path.")
    ],
    copies_in: Annotated[
        Optional[list[str]],
        typer.Option("--in", help="Only count copies in this root. Can be given several times."),
    ] = None,
    catalog_only: Annotated[
        bool, typer.Option("--catalog-only", help="Don't look at the disks, only at what the last scans found.")
    ] = False,
    limit: LimitOption = 100,
    output_format: FormatOption = OutputFormat.table,
) -> None:
    """Could this folder be deleted? Check that all of its files also exist somewhere else.

    Lists the files that can't be found anywhere else. Copies on connected disks are looked up
    on the disk right now.

    Exit code 0: every file has a copy that is there right now. 3: the same, but only according to
    the last scans, e.g. because a disk isn't connected. 1: a file has no copy, or nothing can be
    said about it. (With --catalog-only, 0 also means: according to the last scans.)
    """
    with catalog_connection(ctx) as db:
        root, folder = resolve_location(db, folder_text)
        report = check_coverage(db, root, folder, copies_in or [], look_at_disks=not catalog_only)

    shown = report.uncovered[:limit] if limit else report.uncovered
    rows = [{"location": file.location.label, "size": file.size, "note": file.note} for file in shown]
    columns = [Column("location", "Without a copy"), Column("size", "Size", format_size, align_right=True), Column("note")]
    if output_format is OutputFormat.table:
        _print_coverage(report, rows, columns)
    else:
        print_rows(rows, columns, output_format)
    if not report.is_covered:
        raise typer.Exit(1)
    if not (report.was_checked_completely or catalog_only):
        raise typer.Exit(EXIT_CODE_NOT_SEEN_NOW)


def _print_coverage(report: CoverageReport, rows: list[dict], columns: list[Column]) -> None:
    say(report.verdict, style=VERDICT_COLORS[report.tone])
    if rows:
        if any(row["note"] for row in rows):
            columns = [*columns[:-1], Column("note", "Why")]
        print_rows(rows, columns, OutputFormat.table)
        if len(rows) < len(report.uncovered):
            say(f"The first {len(rows):,} of {len(report.uncovered):,} are shown (--limit 0 shows all).")
    for remark in [*report.remarks, *hints_for(report.unreadable)]:
        say(f"- {remark}")
    if report.uncovered:
        say(f"To copy them first: hashtrail rescue {shlex.quote(report.folder.label)} OTHER_FOLDER", style="dim")


@app.command(rich_help_panel=BACKUPS)
def rescue(
    ctx: typer.Context,
    folder_text: Annotated[
        str, typer.Argument(metavar="FOLDER", help="The folder that you want to delete: ROOT:PATH (e.g. usb:old) or a normal path.")
    ],
    target: Annotated[str, typer.Argument(metavar="OTHER_FOLDER", help="The folder that gets the copies.")],
    copies_in: Annotated[
        Optional[list[str]],
        typer.Option("--in", help="Only files with a copy in this root don't have to be copied. Can be given several times."),
    ] = None,
    output: Annotated[Optional[Path], typer.Option("--output", "-o", help="Write a script that copies the files if you run it.")] = None,
    limit: LimitOption = 100,
    output_format: FormatOption = OutputFormat.table,
) -> None:
    """Find what has to be copied before a folder can be deleted: its files that exist nowhere else.

    hashtrail copies nothing. With -o, it writes a script that you can read, change and run yourself. It never replaces a
    file, and compares each copy with the file, byte by byte.
    """
    with catalog_connection(ctx) as db:
        root, folder = resolve_location(db, folder_text)
        try:
            target_folder = local_path(target)
            if not target_folder.is_dir():  # maybe ROOT:PATH
                target_root, path = resolve_location(db, target)
                target_folder = target_root.path / path
        except HashtrailError:
            pass  # the plan explains what is wrong with it
        plan = plan_copying(db, root, folder, target_folder, copies_in or [])
    if output is not None:
        save_script(plan, output)
    shown = plan.files[:limit] if limit else plan.files
    if output is None or output_format is not OutputFormat.table:
        rows = [{"location": file.file.label, "size": file.size, "copy": str(file.copy_on_disk)} for file in shown]
        columns = [
            Column("location", "Only here"),
            Column("size", "Size", format_size, align_right=True),
            Column("copy", "Place of the copy"),
        ]
        if rows or output_format is not OutputFormat.table:
            print_rows(rows, columns, output_format)
        if output_format is not OutputFormat.table:
            return
    say(plan.verdict, style="" if plan.files else "green")
    for remark in plan.remarks:
        say(f"- {remark}")
    if output is not None:
        say(f"The script is saved as {output}. Look through it, and if you agree, run it yourself: sh {shlex.quote(str(output))}")
        say(what_next(plan))
    elif plan.files:
        if len(shown) < len(plan.files):
            say(f"The first {len(shown):,} are shown (--limit 0 shows all).")
        say("hashtrail copies nothing. To get a script that you can run yourself, add: -o copy.sh", style="dim")


@app.command(rich_help_panel=BACKUPS)
def unique(
    ctx: typer.Context,
    root_name: Annotated[str, typer.Argument(metavar="ROOT", help="Name of the root to check.")],
    others: Annotated[
        Optional[list[str]],
        typer.Option("--other", help="Only count copies in this root as backups. Can be given several times."),
    ] = None,
    min_size: MinSizeOption = "1",
    limit: LimitOption = 100,
    output_format: FormatOption = OutputFormat.table,
) -> None:
    """List the files of a root that exist in no other root: they have no backup."""
    with catalog_connection(ctx) as db:
        root = require_root(db, root_name)
        files = files_without_copy_in_other_roots(db, root, others or [], parse_size(min_size))
        doubts = doubts_about_backups(db, root, others or [])

    shown = files[:limit] if limit else files
    rows = [{"location": file.location.label, "size": file.size} for file in shown]
    columns = [Column("location", "Without backup"), Column("size", "Size", format_size, align_right=True)]
    print_rows(rows, columns, output_format, if_empty=f"All files of {root.name} also exist in another root.")
    if output_format is OutputFormat.table:
        if files:
            total = sum(file.size or 0 for file in files)
            more = f" The {len(shown):,} biggest are shown." if len(shown) < len(files) else ""
            say(f"{plural(len(files), 'file')} of {root.name} ({format_size(total)}) without a copy in another root.{more}")
    say_doubts(doubts, output_format)


@app.command(rich_help_panel=BACKUPS)
def lost(
    ctx: typer.Context,
    root: RootsOption = None,
    include_changed: Annotated[
        bool, typer.Option("--include-changed", help="Also list old contents of files that were changed, not deleted.")
    ] = False,
    min_size: MinSizeOption = "1",
    limit: LimitOption = 100,
    output_format: FormatOption = OutputFormat.table,
) -> None:
    """List files that existed before, but whose content exists nowhere now."""
    with catalog_connection(ctx) as db:
        root_names = known_names(db, root or [])
        all_contents = find_lost_contents(db, root_names, include_changed, parse_size(min_size))
        doubts = doubts_about_losses(db, root_names)

    # Files that scans skip now may still be there: nothing is known about them.
    contents = [content for content in all_contents if not content.may_be_skipped]
    skipped_count = len(all_contents) - len(contents)
    shown = contents[:limit] if limit else contents
    rows = [
        {
            "last_location": content.last_location.label,
            "size": content.size,
            "gone_since": content.gone_since,
            "changed": content.changed,
            "sha256": content.sha256.hex(),
        }
        for content in shown
    ]
    columns = [
        Column("last_location", "Last seen at"),
        Column("size", "Size", format_size, align_right=True),
        Column("gone_since", "Gone since", format_local),
        Column("changed", "How" if include_changed else "", lambda changed: "changed" if changed else "deleted"),
        Column("sha256"),
    ]
    print_rows(rows, columns, output_format, if_empty="Nothing is lost: everything the catalog ever saw still exists.")
    if output_format is OutputFormat.table:
        if contents:
            more = f" The {len(shown):,} most recent are shown." if len(shown) < len(contents) else ""
            say(f"{plural(len(contents), 'content exists', 'contents exist')} nowhere anymore.{more}")
    if skipped_count:
        doubts.append(
            f"{plural(skipped_count, 'content')} of files that scans skip now (because of the names a root skips) "
            f"{'is' if skipped_count == 1 else 'are'} not listed. Whether they still exist is unknown."
        )
    say_doubts(doubts, output_format)
