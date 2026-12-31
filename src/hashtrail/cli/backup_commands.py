"""Commands that check whether data is safe: covered, rescue, unique, lost, disks, retire, rebuild and damaged."""

import shlex
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Optional

import typer

from hashtrail import rebuild_script, repair_script
from hashtrail.analysis.backup_checks import DELETED, describe_losses, files_without_copy_in_other_roots, find_lost_contents
from hashtrail.analysis.blind_spots import doubts_about_backups, doubts_about_losses
from hashtrail.analysis.copying import folder_for_copies, plan_copying
from hashtrail.analysis.coverage import CoverageReport, check_coverage, check_outside_folder
from hashtrail.analysis.damage import find_damaged_files
from hashtrail.analysis.disk_risks import (
    describe_risks,
    doubts_about_risks,
    doubts_about_same_disk,
    files_only_on,
    what_if_disks_die,
)
from hashtrail.analysis.locations import FileInfo
from hashtrail.analysis.outside import OutsideFolder, read_outside_folder
from hashtrail.analysis.rebuilding import FolderState, folder_states, fullest, plan_rebuilding
from hashtrail.analysis.retiring import plan_retiring
from hashtrail.catalog.database import one_moment
from hashtrail.catalog.roots import known_names, require_root
from hashtrail.catalog.scans import resolve_scan_reference
from hashtrail.catalog.unreadable import hints_for
from hashtrail.cli.app import BACKUPS, EXIT_CODE_NOT_SURE, app, catalog_connection
from hashtrail.cli.options import FormatOption, LimitOption, MinSizeOption, RootsOption, left_out_as_too_small, rows_to_show
from hashtrail.copy_script import save_script, what_next
from hashtrail.output import Column, OutputFormat, print_rows, say, say_answer, say_aside, say_doubts
from hashtrail.scan.targets import folder_outside, resolve_location
from hashtrail.timestamps import format_day, format_local
from hashtrail.units import format_count, format_size, parse_size, plural

VERDICT_COLORS = {"good": "green", "neutral": "yellow", "bad": "red"}


@app.command(rich_help_panel=BACKUPS)
def covered(
    ctx: typer.Context,
    folder_text: Annotated[
        str,
        typer.Argument(
            metavar="FOLDER",
            help="A scanned folder: ROOT:PATH (e.g. pool:old/2015) or a normal path. "
            "Or any other folder, e.g. a memory card: its files are read then.",
        ),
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
    the last scans, e.g. because a disk isn't connected, or because you have named a root with --in whose
    files are probably no real copies. 1: a file has no copy, or nothing can be said about it. (With
    --catalog-only, 0 also means: according to the last scans.)
    """
    with catalog_connection(ctx) as db:
        outside = _read_if_outside(db, folder_text, copies_in or [])
        if outside is not None:
            report = check_outside_folder(db, outside, copies_in or [])
        else:
            root, folder = resolve_location(db, folder_text)
            report = check_coverage(db, root, folder, copies_in or [], look_at_disks=not catalog_only)

    shown = report.uncovered[: rows_to_show(ctx, limit, output_format)]
    rows = [{"location": file.location.label, "size": file.size, "note": file.note} for file in shown]
    columns = [Column("location", "Without a copy"), Column("size", "Size", format_size, align_right=True), Column("note")]
    remarks = [*report.remarks, *hints_for(report.unreadable)]
    if output_format is OutputFormat.table:
        _print_coverage(report, rows, columns, remarks)
    else:
        print_rows(rows, columns, output_format)
        say_answer(report.verdict, remarks, output_format, style=VERDICT_COLORS[report.tone])
    if not report.is_covered:
        raise typer.Exit(1)
    if report.only_because_named or not (report.was_checked_completely or catalog_only):
        raise typer.Exit(EXIT_CODE_NOT_SURE)


def _read_if_outside(db: sqlite3.Connection, text: str, copies_in: Sequence[str]) -> OutsideFolder | None:
    """What is in a folder that isn't in the catalog, e.g. on a memory card. None for the others."""
    folder = folder_outside(db, text)
    if folder is None:
        return None
    say_aside(f"{folder} isn't in the catalog. Its files are read now, but nothing of that is stored.", style="dim")
    return read_outside_folder(db, folder, copy_roots=copies_in)


def _print_coverage(report: CoverageReport, rows: list[dict], columns: list[Column], remarks: list[str]) -> None:
    say(report.verdict, style=VERDICT_COLORS[report.tone])
    if rows:
        if any(row["note"] for row in rows):
            columns = [*columns[:-1], Column("note", "Why")]
        print_rows(rows, columns, OutputFormat.table)
        if len(rows) < len(report.uncovered):
            say(f"The first {len(rows):,} of {len(report.uncovered):,} are shown (--limit 0 shows all).")
    for remark in remarks:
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
    without: Annotated[
        Optional[list[str]],
        typer.Option("--without", help="Copies in this root don't count, e.g. because it is on the same disk. Can be given several times."),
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
        outside = _read_if_outside(db, folder_text, copies_in or [])
        root, folder = (outside.root, "") if outside is not None else resolve_location(db, folder_text)
        plan = plan_copying(
            db, root, folder, folder_for_copies(db, target), copies_in or [], outside=outside, without_roots=known_names(db, without or [])
        )
    if output is not None:
        save_script(plan, output)
    shown = plan.files[: rows_to_show(ctx, limit, output_format)]
    if output is None or output_format is not OutputFormat.table:
        rows = [{"location": file.file.label, "size": file.size, "copy": str(file.copy_on_disk)} for file in shown]
        columns = [
            Column("location", "Only here"),
            Column("size", "Size", format_size, align_right=True),
            Column("copy", "Place of the copy"),
        ]
        if rows or output_format is not OutputFormat.table:
            print_rows(rows, columns, output_format)
    say_answer(plan.verdict, plan.remarks, output_format, style=VERDICT_COLORS[plan.tone])
    if output_format is not OutputFormat.table:
        return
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
    with catalog_connection(ctx) as db, one_moment(db):
        root = require_root(db, root_name)
        files = files_without_copy_in_other_roots(db, root, others or [], parse_size(min_size))
        doubts = doubts_about_same_disk(db, root, others or []) + doubts_about_backups(db, root, others or [])

    shown = files[: rows_to_show(ctx, limit, output_format)]
    rows = [{"location": file.location.label, "size": file.size} for file in shown]
    columns = [Column("location", "Without backup"), Column("size", "Size", format_size, align_right=True)]
    which = "All files" if parse_size(min_size) <= 1 else f"All files with at least {format_size(parse_size(min_size))}"
    print_rows(rows, columns, output_format, if_empty=f"{which} of {root.name} also exist in {' or '.join(others) if others else 'another root'}.")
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
    with catalog_connection(ctx) as db, one_moment(db):
        root_names = known_names(db, root or [])
        everything = find_lost_contents(db, root_names, include_changed=True, min_size=parse_size(min_size))
        doubts = doubts_about_losses(db, root_names)
    contents, verdict, remarks = describe_losses(everything, include_changed)
    shown = contents[: rows_to_show(ctx, limit, output_format)]
    rows = [
        {
            "last_location": content.last_location.label,
            "size": content.size,
            "gone_since": content.gone_since,
            "changed": content.how != DELETED,
            "how": content.how,
            "sha256": content.sha256.hex(),
        }
        for content in shown
    ]
    columns = [
        Column("last_location", "Last seen at"),
        Column("size", "Size", format_size, align_right=True),
        Column("gone_since", "Gone since", format_local),
        Column("changed"),
        Column("how", "How" if any(content.how != DELETED for content in shown) else ""),
        Column("sha256"),
    ]
    print_rows(rows, columns, output_format, if_empty=verdict)
    if output_format is OutputFormat.table and contents:
        more = f" The {len(shown):,} most recent are shown." if len(shown) < len(contents) else ""
        say(f"{verdict}{more}")
    say_doubts([*doubts, *remarks, *left_out_as_too_small(min_size)], output_format)


@app.command(rich_help_panel=BACKUPS)
def disks(
    ctx: typer.Context,
    disk_name: Annotated[
        Optional[str], typer.Argument(metavar="DISK", help="List the files that exist only on this disk. Without it, all disks are listed.")
    ] = None,
    limit: LimitOption = 100,
    output_format: FormatOption = OutputFormat.table,
) -> None:
    """What if a disk dies? For each disk, and each NAS: how much is on no other one, and would be gone with it?

    All roots on one disk belong together, and so do all folders on another machine.
    """
    is_table = output_format is OutputFormat.table
    with catalog_connection(ctx) as db, one_moment(db):
        risks = what_if_disks_die(db)
        if disk_name is not None:
            files, doubts = files_only_on(db, disk_name), doubts_about_risks(db, risks, disk_name)
            _print_files_only_on(ctx, disk_name, files, limit, output_format)
            say_doubts(doubts, output_format)
            return
        doubts = doubts_about_risks(db, risks)
    rows = [
        {
            "disk": risk.name,
            "roots": list(risk.roots),
            "only_there": risk.only_here,
            "only_there_bytes": risk.only_here_bytes,
            "contents": risk.contents,
            "is_connected": risk.is_connected,
            "last_scan": risk.last_scan,
            "state": risk.state,
        }
        for risk in risks
    ]
    columns = [
        Column("disk", "Disk"),
        Column("roots", "Roots on it", ", ".join),
        Column("only_there", "Only there", format_count, align_right=True),
        Column("only_there_bytes", "Size", format_size, align_right=True),
        Column("contents", "Contents on it", format_count, align_right=True),
        Column("is_connected"),
        Column("last_scan", "Last scan", lambda moment: format_day(moment) or "never"),
        Column("state", "State" if any(risk.state for risk in risks) else ""),
    ]
    if rows or not is_table:
        print_rows(rows, columns, output_format)
    if is_table:
        say(describe_risks(risks), style="red" if any(risk.only_here for risk in risks) else "yellow" if doubts or len(risks) < 2 else "green")
        at_risk = next((risk for risk in risks if risk.only_here), None)
        if at_risk:
            say(f"To list these files: hashtrail disks {shlex.quote(at_risk.name)}", style="dim")
    say_doubts(doubts, output_format)


def _print_files_only_on(ctx: typer.Context, disk_name: str, files: Sequence[FileInfo], limit: int, output_format: OutputFormat) -> None:
    """List what would be gone with this disk."""
    shown = files[: rows_to_show(ctx, limit, output_format)]
    rows = [{"location": file.location.label, "size": file.size} for file in shown]
    columns = [Column("location", f"Only on {disk_name}"), Column("size", "Size", format_size, align_right=True)]
    print_rows(rows, columns, output_format, if_empty=f"Everything that was scanned on {disk_name} also exists on another disk.")
    if output_format is OutputFormat.table and len(shown) < len(files):
        say(f"The first {len(shown):,} of {len(files):,} are shown (--limit 0 shows all).")


@app.command(rich_help_panel=BACKUPS)
def retire(
    ctx: typer.Context,
    disk_name: Annotated[str, typer.Argument(metavar="DISK", help="The disk, as `hashtrail disks` calls it.")],
    output_format: FormatOption = OutputFormat.table,
) -> None:
    """Can this disk go, with all roots on it? Says what is still missing on other disks, and what to do next.

    Exit code 0: everything is also on other disks, seen there right now. 3: the same, but only according to the last scans. 1: not yet.
    """
    with catalog_connection(ctx) as db:
        plan = plan_retiring(db, disk_name)
    rows = [{"root": root.name, "missing": root.missing, "missing_bytes": root.missing_bytes, "state": root.state} for root in plan.roots]
    columns = [
        Column("root", "Root"),
        Column("missing", "Only here", format_count, align_right=True),
        Column("missing_bytes", "Size", format_size, align_right=True),
        Column("state", "State"),
    ]
    print_rows(rows, columns, output_format)
    say_answer(plan.verdict, plan.remarks, output_format, style=VERDICT_COLORS[plan.tone])
    if output_format is OutputFormat.table:
        others = " ".join(f"--without {shlex.quote(root.name)}" for root in plan.roots)
        for root in plan.roots:
            if root.missing:
                name = shlex.quote(f"{root.name}:")
                say(f"To copy what is missing from {root.name}: hashtrail rescue {name} OTHER_FOLDER {others} -o copy.sh", style="dim")
        if plan.can_go:
            commands = " && ".join(f"hashtrail forget {shlex.quote(root.name)}" for root in plan.roots)
            say(f"When you have put it away, let the catalog forget it: {commands}", style="dim")
    if not plan.can_go:
        raise typer.Exit(1)
    if plan.tone != "good":
        raise typer.Exit(EXIT_CODE_NOT_SURE)


@app.command(rich_help_panel=BACKUPS)
def rebuild(
    ctx: typer.Context,
    folder_text: Annotated[
        str, typer.Argument(metavar="FOLDER", help="The folder that you want back: ROOT:PATH (e.g. usb:Photos/2019), or its former path.")
    ],
    target: Annotated[
        Optional[str], typer.Argument(metavar="OTHER_FOLDER", help="The folder that gets the files. Without it, all former states are listed.")
    ] = None,
    at: Annotated[
        Optional[str],
        typer.Option(help="As it was after this scan: a scan id, or a date (e.g. 2026-01-31). Default: when it had the most files."),
    ] = None,
    output: Annotated[Optional[Path], typer.Option("--output", "-o", help="Write a script that rebuilds it if you run it.")] = None,
    limit: LimitOption = 100,
    output_format: FormatOption = OutputFormat.table,
) -> None:
    """Rebuild a folder that is gone, or as it was before, from copies of its files on all disks.

    hashtrail copies nothing. With -o, it writes a script that you can read, change and run yourself. It never replaces a
    file, and checks the hash of each new one.
    """
    is_table = output_format is OutputFormat.table
    with catalog_connection(ctx) as db:
        root, folder = resolve_location(db, folder_text)
        if target is None:
            states = folder_states(db, root, folder)
            _print_states(ctx, states, limit, output_format)
            if is_table:
                scan_id = fullest(states).scan_id
                say(
                    f"To see what can be brought back, e.g. from scan {scan_id}: hashtrail rebuild {shlex.quote(folder_text)} "
                    f"OTHER_FOLDER --at {scan_id}"
                )
            return
        after_scan = resolve_scan_reference(db, root.id, at) if at else None
        plan = plan_rebuilding(db, root, folder, folder_for_copies(db, target), after_scan)
    if output is not None:
        rebuild_script.save_script(plan, output)
    rows = [
        *({"path": file.path, "size": file.size, "copy": None, "problem": file.why} for file in plan.missing),
        *({"path": file.path, "size": file.size, "copy": file.copy.label, "problem": ""} for file in plan.files),
    ]
    shown = rows[: rows_to_show(ctx, limit, output_format)]
    columns = [
        Column("path", "File"),
        Column("size", "Size", format_size, align_right=True),
        Column("copy", "From this copy", lambda copy: copy or "–"),
        Column("problem", "Can't be brought back"),
    ]
    if shown or not is_table:
        print_rows(shown, columns, output_format)
    say_answer(plan.verdict, plan.remarks, output_format, style="yellow" if plan.missing else "green")
    if not is_table:
        return
    if len(shown) < len(rows):
        say(f"The first {len(shown):,} are shown (--limit 0 shows all).")
    if output is not None:
        say(f"The script is saved as {output}. Look through it, and if you agree, run it yourself: sh {shlex.quote(str(output))}")
        say(rebuild_script.what_next(plan))
    elif plan.files:
        say("hashtrail copies nothing. To get a script that you can run yourself, add: -o rebuild.sh", style="dim")


def _print_states(ctx: typer.Context, states: Sequence[FolderState], limit: int, output_format: OutputFormat) -> None:
    """List how a folder was after each scan that has changed something in it."""
    rows = [{"scan": state.scan_id, "date": state.started_at, "files": state.files, "size": state.bytes} for state in states]
    columns = [
        Column("scan", "Scan", align_right=True),
        Column("date", "After the scan of", format_local),
        Column("files", "Files", format_count, align_right=True),
        Column("size", "Size", format_size, align_right=True),
    ]
    print_rows(rows[: rows_to_show(ctx, limit, output_format)], columns, output_format)


@app.command(rich_help_panel=BACKUPS)
def damaged(
    ctx: typer.Context,
    root: RootsOption = None,
    output: Annotated[
        Optional[Path], typer.Option("--output", "-o", help="Write a script that replaces them by intact copies if you run it.")
    ] = None,
    limit: LimitOption = 100,
    output_format: FormatOption = OutputFormat.table,
) -> None:
    """List damaged files, and where there is an intact copy. Only `hashtrail scan --verify` finds out which files are damaged.

    hashtrail repairs nothing. With -o, it writes a script that you can read, change and run yourself. It keeps the damaged
    files under another name, and checks the hash of each file and of its copy before.
    """
    with catalog_connection(ctx) as db:
        report = find_damaged_files(db, known_names(db, root or []))
    if output is not None:
        repair_script.save_script(report, output)
    shown = report.files[: rows_to_show(ctx, limit, output_format)]
    rows = [
        {
            "location": file.location.label,
            "size": file.size,
            "found_at": file.found_at,
            "copies": file.copies,
            "problem": file.problem,
            "intact_sha256": file.intact_sha256.hex(),
        }
        for file in shown
    ]
    columns = [
        Column("location", "Damaged"),
        Column("size", "Size", format_size, align_right=True),
        Column("found_at", "Found", format_local),
        Column("copies", "Intact copies"),
        Column("problem", "Can't be repaired"),
        Column("intact_sha256"),
    ]
    if rows or output_format is not OutputFormat.table:
        print_rows(rows, columns, output_format)
    *others, about_verifying = report.remarks
    say_answer(report.verdict, others, output_format, style=VERDICT_COLORS[report.tone])
    say_too = say if output_format is OutputFormat.table else say_aside
    say_too(f"{about_verifying} (hashtrail scan ROOT --verify)", style="dim")
    if output_format is not OutputFormat.table:
        return
    if len(shown) < len(report.files):
        say(f"The first {len(shown):,} are shown (--limit 0 shows all).")
    if output is not None:
        say(f"The script is saved as {output}. Look through it, and if you agree, run it yourself: sh {shlex.quote(str(output))}")
        say(repair_script.what_next(report))
    elif report.repairable:
        say("hashtrail repairs nothing. To get a script that you can run yourself, add: -o repair.sh", style="dim")
