"""Commands about contents that exist more than once: dupes (files), dirs and compare (folders), and cleanup (what could go)."""

import shlex
import sqlite3
from enum import Enum
from pathlib import Path
from typing import Annotated, Optional

import typer

from hashtrail.analysis.blind_spots import (
    doubts_about_copies,
    doubts_about_places,
    doubts_about_unknown_files,
    doubts_about_whole_folders,
)
from hashtrail.analysis.cleanup import plan_cleanup
from hashtrail.analysis.comparing import DIFFERENT, MOVED, ONLY_IN_A, ONLY_IN_B, compare_folders, some_of_each_kind
from hashtrail.analysis.duplicates import DuplicateSummary, find_duplicates, summarize_duplicates
from hashtrail.analysis.similar_folders import find_similar_folders
from hashtrail.analysis.wasted_space import FolderWaste, find_wasteful_folders
from hashtrail.catalog.database import one_moment
from hashtrail.catalog.roots import known_names, list_roots, names_without_backups
from hashtrail.cleanup_script import save_script
from hashtrail.cli.app import DUPLICATES, EXIT_CODE_NOT_SURE, app, catalog_connection
from hashtrail.cli.options import FormatOption, LimitOption, MinSizeOption, RootsOption, WithBackupsOption, left_out_as_too_small, rows_to_show
from hashtrail.errors import HashtrailError
from hashtrail.output import Column, OutputFormat, print_rows, say, say_answer, say_aside, say_doubts
from hashtrail.scan.targets import resolve_location
from hashtrail.units import format_count, format_share, format_size, parse_size, plural

MAX_HINTS = 3  # `dirs` says for this many pairs at most which of the two folders is a heap


class Measure(str, Enum):
    """By what folders are compared: the number of their files, or their size."""

    files = "files"
    bytes = "bytes"


def _without_backups(db: sqlite3.Connection) -> list[str]:
    """The roots to look at if the user names none. Says so if there are backups: their copies are wanted."""
    names = names_without_backups(db)
    if names:
        backups = [root.name for root in list_roots(db) if root.is_backup]
        say_aside(f"Copies in {', '.join(backups)} are wanted, so they aren't listed (--with-backups lists them, too).", style="dim")
    return names


@app.command(rich_help_panel=DUPLICATES)
def dupes(
    ctx: typer.Context,
    root: RootsOption = None,
    across_roots: Annotated[
        bool, typer.Option("--across-roots", help="Only show contents that exist in more than one root.")
    ] = False,
    by_folder: Annotated[
        bool, typer.Option("--by-folder", help="Show which folders waste the most space, instead of single files.")
    ] = False,
    min_size: MinSizeOption = "1",
    with_backups: WithBackupsOption = False,
    limit: LimitOption = 50,
    output_format: FormatOption = OutputFormat.table,
) -> None:
    """Find files with the same content, the ones that waste the most space first. Or the folders with the most of them."""
    with catalog_connection(ctx) as db, one_moment(db):
        filters = {
            "root_names": known_names(db, root or []) or ([] if with_backups else _without_backups(db)),
            "min_size": parse_size(min_size),
            "across_roots": across_roots,
        }
        summary = summarize_duplicates(db, **filters)
        doubts = (doubts_about_whole_folders if by_folder else doubts_about_copies)(db, filters["root_names"])
        row_count = rows_to_show(ctx, limit, output_format)
        if by_folder:
            _print_folders(find_wasteful_folders(db, **filters, limit=row_count), summary, output_format)
            say_doubts(doubts, output_format)
            return
        groups = find_duplicates(db, **filters, limit=row_count)

    # One row per file; the group's values are repeated so CSV and JSON rows stand alone.
    rows = [
        {
            "group": number,
            "sha256": group.sha256.hex(),
            "size": group.size,
            "copies": group.copies,
            "wasted": group.wasted_bytes,
            "location": place.label,
            "only_in_manifest": place.only_in_manifest,
            "unreadable": place.is_unreadable,
            "shown_location": f"{place.label} ({place.remark})" if place.remark else place.label,
        }
        for number, group in enumerate(groups, start=1)
        for place in group.locations
    ]
    columns = [
        Column("group", "#", align_right=True),
        Column("wasted", "Wasted", format_size, align_right=True),
        Column("size", "Size", format_size, align_right=True),
        Column("copies", "Copies", align_right=True),
        Column("sha256"),
        Column("location"),
        Column("only_in_manifest"),
        Column("unreadable"),
    ]
    if output_format is not OutputFormat.table:
        print_rows(rows, columns, output_format)
        say_doubts(doubts, output_format)
        return
    columns.append(Column("shown_location", "Where"))
    print_rows(_show_group_values_once(rows), columns, output_format, if_empty="No duplicates found.")
    if groups:
        shown = f"; the {len(groups):,} most wasteful are shown" if len(groups) < summary.groups else ""
        say(
            f"{plural(summary.groups, 'content exists', 'contents exist')} more than once. "
            f"The extra copies take {format_size(summary.wasted_bytes)}{shown}."
        )
        say("Before you delete one of them, check where the others are right now: hashtrail where FILE", style="dim")
        say("To clean up a whole folder: hashtrail cleanup FOLDER. Where that is worth the most: hashtrail dupes --by-folder", style="dim")
    say_doubts(doubts, output_format)


def _print_folders(folders: list[FolderWaste], summary: DuplicateSummary, output_format: OutputFormat) -> None:
    """List the folders that waste the most space."""
    rows = [
        {
            "folder": folder.location.label,
            "wasted": folder.wasted_bytes,
            "files": folder.wasted_files,
            "size": folder.total_bytes,
            "share": folder.share,
        }
        for folder in folders
    ]
    columns = [
        Column("wasted", "Could go", format_size, align_right=True),
        Column("share", "of all in it", format_share, align_right=True),
        Column("files", "Files", format_count, align_right=True),
        Column("folder", "Folder"),
        Column("size"),
    ]
    print_rows(rows, columns, output_format, if_empty="No duplicates found.")
    if rows and output_format is OutputFormat.table:
        say(
            f"All extra copies take {format_size(summary.wasted_bytes)}. If two of these folders are copies of each other, only "
            "one of them can go."
        )
        say("To see which files that are, and to get a script for them: hashtrail cleanup FOLDER", style="dim")


@app.command(rich_help_panel=DUPLICATES)
def dirs(
    ctx: typer.Context,
    root: RootsOption = None,
    across_roots: Annotated[
        bool, typer.Option("--across-roots", help="Only pairs of folders in different roots.")
    ] = False,
    within_roots: Annotated[
        bool, typer.Option("--within-roots", help="Only pairs of folders in the same root.")
    ] = False,
    min_overlap: Annotated[
        float,
        typer.Option(
            min=0.0, max=1.0, help="Show a pair if at least this share of one folder is also in the other (0.8 = 80%)."
        ),
    ] = 0.8,
    min_common: Annotated[
        int, typer.Option(min=1, help="Only show pairs with at least this many contents in common.")
    ] = 2,
    by: Annotated[Measure, typer.Option(help="Measure the shares by number of files, or by their size.")] = Measure.files,
    min_size: MinSizeOption = "1",
    max_folders: Annotated[
        int,
        typer.Option(min=2, help="Contents found in more folders than this, like standard icons, are no reason to compare two folders."),
    ] = 50,
    show_all: Annotated[
        bool,
        typer.Option("--all", help="Also show pairs inside a pair that is shown, e.g. subfolders of copied backups."),
    ] = False,
    with_backups: WithBackupsOption = False,
    limit: LimitOption = 50,
    output_format: FormatOption = OutputFormat.table,
) -> None:
    """Find folders that are copies of each other, or lie mostly inside another folder.

    A folder's contents include its subfolders. If all of folder A is also in folder B, one of
    the two could be cleaned up. Decide first which one you want to keep. Before you delete a
    folder, check it with: hashtrail covered FOLDER
    """
    if across_roots and within_roots:
        raise HashtrailError("Folders can't be in different roots and in the same one: use --across-roots or --within-roots.")
    with catalog_connection(ctx) as db, one_moment(db):
        root_names = known_names(db, root or []) or ([] if with_backups else _without_backups(db))
        pairs = find_similar_folders(
            db,
            root_names=root_names,
            across_roots=across_roots,
            within_roots=within_roots,
            min_overlap=min_overlap,
            min_common=min_common,
            by_bytes=by is Measure.bytes,
            min_size=parse_size(min_size),
            max_folders=max_folders,
            include_nested=show_all,
        )
        doubts = (doubts_about_places if within_roots else doubts_about_copies)(db, root_names) + doubts_about_unknown_files(db, root_names)
    shown = pairs[: rows_to_show(ctx, limit, output_format)]
    rows = [
        {
            "a_in_b": pair.a_in_b,
            "b_in_a": pair.b_in_a,
            "jaccard": pair.jaccard,
            "common_files": pair.common_files,
            "common_bytes": pair.common_bytes,
            "folder_a": pair.folder_a.label,
            "folder_b": pair.folder_b.label,
            "relation": pair.relation,
        }
        for pair in shown
    ]
    columns = [
        Column("relation", "Relation"),
        Column("a_in_b"),
        Column("b_in_a"),
        Column("jaccard"),
        Column("common_files", "In common", format_count, align_right=True),
        Column("common_bytes", "Size", format_size, align_right=True),
        Column("folder_a", "Folder A"),
        Column("folder_b", "Folder B"),
    ]
    print_rows(rows, columns, output_format, if_empty="No similar folders found.")
    if output_format is OutputFormat.table and pairs:
        shown_text = f"; the first {len(shown):,} are shown" if len(shown) < len(pairs) else ""
        say(f"{plural(len(pairs), 'pair')} of similar folders{shown_text}.")
        for pair in [pair for pair in shown if pair.heap][:MAX_HINTS]:
            heap, other = pair.heap_folder.label, pair.sorted_folder.label
            say(f"{heap} is probably a heap: {other} sorts these files into {pair.heap.sorted_into:,} folders. To clean up the heap:")
            say(f"  hashtrail cleanup {shlex.quote(heap)} --keep {shlex.quote(other)}")
        say("Before you delete one of them, check it with: hashtrail covered FOLDER", style="dim")
    say_doubts(doubts + left_out_as_too_small(min_size), output_format)


class Differences(str, Enum):
    """Which kind of difference `compare` lists."""

    a = "a"
    b = "b"
    different = "different"
    moved = "moved"


_KINDS = {Differences.a: ONLY_IN_A, Differences.b: ONLY_IN_B, Differences.different: DIFFERENT, Differences.moved: MOVED}


@app.command(rich_help_panel=DUPLICATES)
def compare(
    ctx: typer.Context,
    text_a: Annotated[str, typer.Argument(metavar="FOLDER_A", help="A folder in the catalog: ROOT:PATH, or a normal path.")],
    text_b: Annotated[str, typer.Argument(metavar="FOLDER_B", help="The other one.")],
    only: Annotated[
        Optional[Differences],
        typer.Option(
            help="List only one kind: files that are only in A or in B, that are different (another content in the same place), "
            "or that were moved (the same content in another place). A file that is different is also only in A if B has its "
            "content nowhere."
        ),
    ] = None,
    limit: LimitOption = 200,
    output_format: FormatOption = OutputFormat.table,
) -> None:
    """Compare two folders, file by file. They can be on disks that aren't connected.

    Shows what the last scans have found. Exit code 0: both have the same files in the same places. 1: there are differences. 3: they
    seem to be the same, but there is a reason to doubt that, e.g. because both are probably one and the same folder.
    """
    with catalog_connection(ctx) as db, one_moment(db):
        comparison = compare_folders(db, *resolve_location(db, text_a), *resolve_location(db, text_b))
    wanted = [difference for difference in comparison.differences if only is None or difference.belongs_to(_KINDS[only])]
    is_table = output_format is OutputFormat.table
    row_count = rows_to_show(ctx, limit, output_format)
    shown = wanted if row_count is None else some_of_each_kind(wanted, row_count)
    rows = [
        {
            "kind": difference.kind,
            "path_a": difference.path_a,
            "path_b": difference.path_b,
            "size_a": difference.size_a,
            "size_b": difference.size_b,
        }
        for difference in shown
    ]
    columns = [
        Column("kind", "What"),
        Column("path_a", "In A"),
        Column("path_b", "In B"),
        Column("size_a", "Size in A", format_size, align_right=True),
        Column("size_b", "Size in B", format_size, align_right=True),
    ]
    if is_table:
        say(f"A is {comparison.folder_a.label}, B is {comparison.folder_b.label}.")
        say(comparison.verdict, style="green" if comparison.are_same and not comparison.doubts else "")
    if rows or not is_table:
        print_rows(rows, columns, output_format)
    if is_table and not comparison.are_same:
        if len(shown) < len(wanted):
            of_each = ", some of each kind" if len({difference.kind for difference in wanted}) > 1 else ""
            say(f"{len(shown):,} of {len(wanted):,} are shown{of_each} (--limit 0 shows all).")
        say(comparison.describe())
    say_doubts(comparison.doubts, output_format)
    if not comparison.are_same:
        raise typer.Exit(1)
    if comparison.doubts:
        raise typer.Exit(EXIT_CODE_NOT_SURE)


@app.command(rich_help_panel=DUPLICATES)
def cleanup(
    ctx: typer.Context,
    folder_text: Annotated[
        str, typer.Argument(metavar="FOLDER", help="The folder to clean up: ROOT:PATH (e.g. usb:old) or a normal path.")
    ],
    keep: Annotated[
        Optional[list[str]],
        typer.Option(help="Only if there is a copy in this folder, which stays as it is. Can be given several times."),
    ] = None,
    inside: Annotated[
        bool,
        typer.Option("--inside", help="Also files whose copies are all in FOLDER itself: the one with the shortest path stays."),
    ] = False,
    min_size: Annotated[str, typer.Option(help="Leave smaller files alone, e.g. 1MB.")] = "1",
    output: Annotated[
        Optional[Path], typer.Option("--output", "-o", help="Write a script that moves these files to the Trash if you run it.")
    ] = None,
    limit: LimitOption = 100,
    output_format: FormatOption = OutputFormat.table,
) -> None:
    """Find the files of a folder that could go, because a copy of them stays somewhere else.

    hashtrail deletes nothing. With -o, it writes a script that you can read, change and run yourself. The script compares
    each file with the copy that stays, byte by byte, right before it moves it to the Trash.
    """
    with catalog_connection(ctx) as db:
        root, folder = resolve_location(db, folder_text)
        places_to_keep = [resolve_location(db, text) for text in keep or []]
        plan = plan_cleanup(db, root, folder, places_to_keep, also_inside=inside, min_size=parse_size(min_size))
    if output is not None:
        save_script(plan, output)
    shown = plan.files[: rows_to_show(ctx, limit, output_format)]
    if output is None or output_format is not OutputFormat.table:
        rows = [{"location": file.file.label, "size": file.size, "stays": file.stays.label} for file in shown]
        columns = [
            Column("location", "Could go"),
            Column("size", "Size", format_size, align_right=True),
            Column("stays", "The copy that stays"),
        ]
        if rows or output_format is not OutputFormat.table:
            print_rows(rows, columns, output_format)
    say_answer(plan.verdict, plan.remarks, output_format, style="green" if plan.files else "")
    if output_format is not OutputFormat.table:
        return
    if output is not None:
        say(f"The script is saved as {output}. Look through it, and if you agree, run it yourself: sh {shlex.quote(str(output))}")
    elif plan.files:
        if len(shown) < len(plan.files):
            say(f"The first {len(shown):,} are shown (--limit 0 shows all).")
        say("hashtrail deletes nothing. To get a script that you can run yourself, add: -o cleanup.sh", style="dim")


def _show_group_values_once(rows: list[dict]) -> list[dict]:
    """For tables: show a group's values only on its first row, to keep the groups readable."""
    group_keys = ("group", "wasted", "size", "copies")
    result = []
    for index, row in enumerate(rows):
        if index > 0 and rows[index - 1]["group"] == row["group"]:
            row = {**row, **{key: None for key in group_keys}}
        result.append(row)
    return result
