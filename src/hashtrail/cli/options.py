"""Options used by several commands, defined once so they read the same everywhere."""

from typing import Annotated, Optional

import typer

from hashtrail.output import OutputFormat
from hashtrail.units import format_size, parse_size

FormatOption = Annotated[OutputFormat, typer.Option("--format", "-f", help="Print a table, CSV or JSON.")]

RootsOption = Annotated[
    Optional[list[str]],
    typer.Option("--root", "-r", help="Only look at this root. Can be given several times."),
]

MinSizeOption = Annotated[str, typer.Option(help="Ignore smaller files, e.g. 1MB. 0 includes empty files.")]

LimitOption = Annotated[int, typer.Option(min=0, help="List at most this many. 0 = all. The default is only for tables: CSV and JSON have all.")]

ExcludeOption = Annotated[
    Optional[list[str]],
    typer.Option(
        "--exclude",
        "-e",
        help="Also skip files and folders with this name, now and in later scans of this root. Wildcards "
        "allowed, case is ignored. Can be given several times. See also: hashtrail excludes.",
    ),
]

DefaultExcludesOption = Annotated[
    Optional[bool],
    typer.Option(
        "--default-excludes/--no-default-excludes",
        help="Skip NAS thumbnails, recycle bins, .DS_Store files and the like. Remembered for the root.",
        show_default="skip them",
    ),
]

AllowMassRemovalOption = Annotated[
    bool,
    typer.Option(
        "--allow-mass-removal",
        help="Record removals even if a large part of the files, or the whole folder, seems to be gone.",
    ),
]
WithBackupsOption = Annotated[
    bool, typer.Option("--with-backups", help="Also look at roots that are marked as backups (see: hashtrail wanted).")
]


def left_out_as_too_small(min_size: str) -> list[str]:
    """With a MinSizeOption, an answer such as "all of A is also in B" is only about a part of the files."""
    size = parse_size(min_size)
    return [f"Files smaller than {format_size(size)} were ignored, so this isn't about them."] if size > 1 else []


def rows_to_show(ctx: typer.Context, limit: int, output_format: OutputFormat) -> int | None:
    """How many rows a command with a LimitOption prints. None = all.

    Programs get everything, unless somebody has asked for less. Below a table, a sentence says that there are more rows. But who only reads
    CSV or JSON doesn't notice that, and thinks e.g. that 100 files have no backup.
    """
    is_default = ctx.get_parameter_source("limit").name == "DEFAULT"  # Click's ParameterSource, but newer versions of Typer have a Click of their own
    return None if limit == 0 or (is_default and output_format is not OutputFormat.table) else limit
