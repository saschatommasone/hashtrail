"""The commands background (scanning what is due while the window is closed) and notifications (about problems)."""

import shlex
from enum import Enum
from pathlib import Path
from typing import Annotated, Optional

import structlog
import typer

from hashtrail import launch_agent, notifications
from hashtrail.background_scans import (
    ONLY_WHILE_OPEN,
    describe_automatic_scans,
    scan_what_is_due,
    stop_on_request,
)
from hashtrail.backups import back_up_if_due, find_backups_if_lost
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
        # If it isn't there, its disk isn't connected. If it was lost, nothing is to do, and it must stay empty: so the window can
        # offer its backups.
        if catalog.exists() and not find_backups_if_lost(catalog):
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


class Notifications(str, Enum):
    """What `hashtrail notifications` can be told to do."""

    on = "on"
    off = "off"
    test = "test"


@app.command("notifications", rich_help_panel=COLLECT)
def notifications_command(
    ctx: typer.Context,
    what: Annotated[
        Optional[Notifications],
        typer.Argument(metavar="[on|off|test]", help="Switch them on or off, or show one. Without it, just say whether they are on."),
    ] = None,
) -> None:
    """Show or change whether a Mac tells you if an automatic scan fails, files are damaged or there are no backups.

    macOS shows them in the name of "Script Editor", and can ask whether that is allowed.
    """
    catalog = ctx.obj.catalog_path
    if not notifications.is_possible():
        raise HashtrailError("Only a Mac can do that.")
    if what in (Notifications.on, Notifications.off):
        with catalog_connection(ctx):  # it has to be there
            notifications.switch(catalog, is_on=what is Notifications.on)
    if what in (Notifications.on, Notifications.test) and not notifications.show_example():
        raise HashtrailError("macOS didn't show a notification. The reason is in the log.")
    if what is not Notifications.test:
        are_on = notifications.are_on(catalog)
        say(f"Notifications about problems are {'on' if are_on else 'off'}.")
    if what in (Notifications.on, Notifications.test):
        say(
            "There should be one now. If you don't see it, allow it in System Settings > Notifications > Script Editor.",
            style="dim",
        )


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
                problem = back_up_if_due(db)  # also if nothing was scanned now: maybe the disk for the backups is back
                notifications.tell_about_backup(ctx.obj.catalog_path, problem)
    except HashtrailError as error:
        log.info("background.failed", error=error.message)
    except Exception:  # not expected: with all details
        log.exception("background.failed")
        raise typer.Exit(1) from None
