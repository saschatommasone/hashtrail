"""The command background: scanning what is due while the window is closed."""

import shlex
from enum import Enum
from pathlib import Path
from typing import Annotated, Optional

import structlog
import typer

from hashtrail import launch_agent
from hashtrail.background_scans import (
    ONLY_WHILE_OPEN,
    describe_automatic_scans,
    scan_what_is_due,
    stop_on_request,
)
from hashtrail.backups import back_up_if_due
from hashtrail.cli.app import COLLECT, app, catalog_connection
from hashtrail.errors import HashtrailError
from hashtrail.installation import name_for_macos
from hashtrail.output import say

log = structlog.get_logger(__name__)


class Background(str, Enum):
    """What `hashtrail background` can be told to do."""

    on = "on"
    off = "off"
    run = "run"  # what macOS starts


@app.command(rich_help_panel=COLLECT)
def background(
    ctx: typer.Context,
    what: Annotated[
        Optional[Background], typer.Argument(metavar="[on|off]", help="Switch it on or off. Without it, just show it.")
    ] = None,
) -> None:
    """Show or change whether scans that are due also run while the window is closed (only on a Mac).

    Which roots are scanned, and how often, is said by their schedules: hashtrail schedule ROOT day
    """
    catalog = ctx.obj.catalog_path
    if what is Background.run:
        if catalog.exists():  # else, it is on a disk that isn't connected
            _run(ctx)
        return
    if not launch_agent.is_possible():
        raise HashtrailError("Only a Mac can do that.", "Elsewhere, let cron or the like run: hashtrail scan --due")
    if what is Background.off:
        _switch_off(catalog)
        say(ONLY_WHILE_OPEN)
        return
    with catalog_connection(ctx) as db:
        if what is Background.on:
            _switch_on(catalog)
        when, problems = describe_automatic_scans(db, catalog)
    say(when)
    for problem in problems:
        say(f"- {problem}", style="yellow")


def _switch_on(catalog: Path) -> None:
    catalog_so_far = _other_catalog_of_job(catalog)
    launch_agent.switch_on(catalog)
    if catalog_so_far is not None:
        say(f"Before, macOS did that for another catalog: {catalog_so_far}. It can only do it for one.", style="yellow")
    say(
        f"macOS can ask now whether {name_for_macos()} may read your folders. If you don't allow it, they can't be "
        "scanned."
    )


def _switch_off(catalog: Path) -> None:
    """This doesn't need the catalog: it can have been deleted."""
    other_catalog = _other_catalog_of_job(catalog)
    if other_catalog is not None:
        raise HashtrailError(
            f"macOS doesn't scan this catalog, but another one: {other_catalog}",
            f"To switch that off: hashtrail --catalog {shlex.quote(str(other_catalog))} background off",
        )
    launch_agent.switch_off()


def _other_catalog_of_job(catalog: Path) -> Path | None:
    """The catalog that macOS scans now, if it isn't this one."""
    return None if launch_agent.is_switched_on(catalog) else launch_agent.catalog_of_job()


def _run(ctx: typer.Context) -> None:
    """Nobody sees what this prints, so it doesn't print anything. Everything is in the log."""
    should_stop = stop_on_request()
    try:
        with catalog_connection(ctx) as db:
            scan_what_is_due(db, should_stop)
            if not should_stop():
                back_up_if_due(db)  # also if nothing was scanned now: maybe the disk for the backups is back
    except HashtrailError as error:
        log.info("background.failed", error=error.message)
    except Exception:  # not expected: with all details
        log.exception("background.failed")
        raise typer.Exit(1) from None
