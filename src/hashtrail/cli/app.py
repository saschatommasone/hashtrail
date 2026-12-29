"""The main `hashtrail` command: its options, opening the catalog, and showing errors."""

import sqlite3
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import structlog
import typer

from hashtrail import __version__
from hashtrail.backups import find_backups_if_lost
from hashtrail.catalog.database import open_catalog
from hashtrail.errors import HashtrailError
from hashtrail.logging_setup import configure_logging
from hashtrail.output import say, say_aside
from hashtrail.settings import CATALOG_ENVIRONMENT_VARIABLE, DEFAULT_CATALOG, follow_link, log_file_for

log = structlog.get_logger(__name__)

app = typer.Typer(
    help="Keep a catalog of the files on all your disks and devices: find duplicates, check backups, "
    "and see what changed. It never changes or deletes your files.",
    epilog="Start with: hashtrail scan ~/Pictures. Or open the window: hashtrail gui. "
    "Files in the catalog are written ROOT:PATH, e.g. pool:Photos/2019, or as a normal path.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_show_locals=False,
)

# `covered` ends with 1 if the folder must not be deleted. With this code, everything seems to be fine, but not everything could be
# looked at, or there are other doubts. It isn't 0, so that "covered X && rm -r X" doesn't rely on old knowledge.
EXIT_CODE_NOT_SURE = 3

GO_BACK = "To go back to the last backup: hashtrail backup --restore last"

# Headings under which --help lists the commands.
WINDOW = "In a window"
COLLECT = "Bring files into the catalog"
DUPLICATES = "Find duplicates"
BACKUPS = "Check backups"
FIND = "Find files"
PAST = "Look back"
CATALOG = "Manage the catalog"


@dataclass(frozen=True)
class Settings:
    """Options of the main command; every command finds them in `ctx.obj`."""

    catalog_path: Path
    verbose: bool


def _show_version(is_wanted: bool) -> None:
    if is_wanted:
        say(f"hashtrail {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    ctx: typer.Context,
    catalog: Annotated[
        Path,
        typer.Option(
            envvar=CATALOG_ENVIRONMENT_VARIABLE, help="The catalog file. A log is written next to it."
        ),
    ] = DEFAULT_CATALOG,
    verbose: Annotated[
        bool, typer.Option("--verbose", "-v", help="Show what is logged, e.g. each added, changed and removed file.")
    ] = False,
    version: Annotated[
        bool, typer.Option("--version", callback=_show_version, is_eager=True, help="Show the version of hashtrail.")
    ] = False,
) -> None:
    catalog = follow_link(catalog.expanduser())
    # Before there is a catalog, there is nothing to log either. (A typo in --catalog
    # shouldn't leave a log file behind.)
    configure_logging(log_file=log_file_for(catalog) if catalog.exists() else None, verbose=verbose)
    ctx.obj = Settings(catalog_path=catalog, verbose=verbose)


@contextmanager
def catalog_connection(ctx: typer.Context, create: bool = False) -> Iterator[sqlite3.Connection]:
    """Open the catalog for one command, and close it afterwards.

    Only commands that bring something into the catalog `create` it. For all others a
    missing catalog is an error, e.g. a typo in --catalog.
    """
    path = ctx.obj.catalog_path
    is_new, backups = not path.exists(), find_backups_if_lost(path)
    there_are_backups = f"there are backups of it, the newest one from {backups[0].made_at:%Y-%m-%d %H:%M}." if backups else ""
    if is_new and backups and not create:
        raise HashtrailError(f"There is no catalog at {path} anymore, but {there_are_backups}", GO_BACK)
    db = open_catalog(path, must_exist=not create)
    if is_new:
        say_aside(f"Created a new catalog: {path}")
        configure_logging(log_file=log_file_for(path), verbose=ctx.obj.verbose)
    if backups:
        say_aside(f"Nothing was scanned in this catalog yet, but {there_are_backups} {GO_BACK}", style="yellow")
    try:
        yield db
    finally:
        db.close()


def run() -> None:
    """Entry point of the `hashtrail` command. Expected errors are shown as a short message."""
    try:
        app()
    except HashtrailError as error:
        message = str(error)
    except sqlite3.Error as error:
        log.info("catalog.failed", exc_info=True)  # with all details, only for the log file
        message = f"The catalog can't be used right now: {error}."
        if isinstance(error, sqlite3.DatabaseError) and "malformed" in str(error):
            message = f"The catalog is damaged ({error}). {GO_BACK}"
    except OSError as error:  # e.g. an output file in a folder that doesn't exist
        message = f"{error.filename}: {error.strerror}." if error.filename else str(error)
    else:
        return
    log.info("command.failed", error=message)
    say_aside(f"Error: {message}", style="red")
    sys.exit(1)
