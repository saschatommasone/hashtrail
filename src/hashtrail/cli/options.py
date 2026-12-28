"""Options used by several commands, defined once so they read the same everywhere."""

from typing import Annotated, Optional

import typer

from hashtrail.output import OutputFormat

FormatOption = Annotated[OutputFormat, typer.Option("--format", "-f", help="Print a table, CSV or JSON.")]

RootsOption = Annotated[
    Optional[list[str]],
    typer.Option("--root", "-r", help="Only look at this root. Can be given several times."),
]

MinSizeOption = Annotated[str, typer.Option(help="Ignore smaller files, e.g. 1MB. 0 includes empty files.")]

LimitOption = Annotated[int, typer.Option(min=0, help="List at most this many. 0 = all.")]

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
