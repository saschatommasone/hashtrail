"""Commands about contents that exist more than once: dupes (files) and dirs (folders)."""

from enum import Enum
from typing import Annotated

import typer

from hashtrail.analysis.blind_spots import doubts_about_places
from hashtrail.analysis.duplicates import find_duplicates, summarize_duplicates
from hashtrail.analysis.similar_folders import find_similar_folders
from hashtrail.catalog.roots import known_names
from hashtrail.cli.app import DUPLICATES, app, catalog_connection
from hashtrail.cli.options import FormatOption, LimitOption, MinSizeOption, RootsOption
from hashtrail.errors import HashtrailError
from hashtrail.output import Column, OutputFormat, print_rows, say, say_doubts
from hashtrail.units import format_count, format_size, parse_size, plural


class Measure(str, Enum):
    """By what folders are compared: the number of their files, or their size."""

    files = "files"
    bytes = "bytes"


@app.command(rich_help_panel=DUPLICATES)
def dupes(
    ctx: typer.Context,
    root: RootsOption = None,
    across_roots: Annotated[
        bool, typer.Option("--across-roots", help="Only show contents that exist in more than one root.")
    ] = False,
    min_size: MinSizeOption = "1",
    limit: LimitOption = 50,
    output_format: FormatOption = OutputFormat.table,
) -> None:
    """Find files with the same content, the ones that waste the most space first."""
    with catalog_connection(ctx) as db:
        filters = {
            "root_names": known_names(db, root or []),
            "min_size": parse_size(min_size),
            "across_roots": across_roots,
        }
        groups = find_duplicates(db, **filters, limit=limit or None)
        summary = summarize_duplicates(db, **filters)
        doubts = doubts_about_places(db, filters["root_names"])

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
    say_doubts(doubts, output_format)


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
        typer.Option(min=2, help="Ignore contents found in more folders than this, like standard icons."),
    ] = 50,
    show_all: Annotated[
        bool,
        typer.Option("--all", help="Also show pairs inside a pair that is shown, e.g. subfolders of copied backups."),
    ] = False,
    limit: LimitOption = 50,
    output_format: FormatOption = OutputFormat.table,
) -> None:
    """Find folders that are copies of each other, or lie mostly inside another folder.

    A folder's contents include its subfolders. If all of folder A is also in folder B, A
    could be deleted. Before you do that, check it with: hashtrail covered FOLDER
    """
    if across_roots and within_roots:
        raise HashtrailError("Folders can't be in different roots and in the same one: use --across-roots or --within-roots.")
    with catalog_connection(ctx) as db:
        pairs = find_similar_folders(
            db,
            root_names=known_names(db, root or []),
            across_roots=across_roots,
            within_roots=within_roots,
            min_overlap=min_overlap,
            min_common=min_common,
            by_bytes=by is Measure.bytes,
            min_size=parse_size(min_size),
            max_folders=max_folders,
            include_nested=show_all,
        )
        doubts = doubts_about_places(db, known_names(db, root or []))
    shown = pairs[:limit] if limit else pairs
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
        say("Before you delete one of them, check it with: hashtrail covered FOLDER", style="dim")
    say_doubts(doubts, output_format)


def _show_group_values_once(rows: list[dict]) -> list[dict]:
    """For tables: show a group's values only on its first row, to keep the groups readable."""
    group_keys = ("group", "wasted", "size", "copies")
    result = []
    for index, row in enumerate(rows):
        if index > 0 and rows[index - 1]["group"] == row["group"]:
            row = {**row, **{key: None for key in group_keys}}
        result.append(row)
    return result
