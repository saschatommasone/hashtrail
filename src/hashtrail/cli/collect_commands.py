"""Commands that bring hashes into the catalog: scan and import."""

import os
import shlex
import sqlite3
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Optional

import structlog
import typer

from hashtrail.analysis.damage import damage_found_since
from hashtrail.analysis.file_history import PlacesNow, describe_copies, sightings_of_content
from hashtrail.backups import back_up_if_due
from hashtrail.catalog.roots import get_root, list_roots
from hashtrail.catalog.scans import highest_scan_id
from hashtrail.catalog.unreadable import describe_unreadable, hints_for, problems_first
from hashtrail.cli.app import COLLECT, app, catalog_connection
from hashtrail.cli.options import AllowMassRemovalOption, DefaultExcludesOption, ExcludeOption
from hashtrail.cli.scan_progress import ScanDisplay
from hashtrail.errors import HashtrailError
from hashtrail.importing.manifest import import_manifests
from hashtrail.keep_awake import keep_awake
from hashtrail.output import Column, OutputFormat, print_rows, say, say_aside
from hashtrail.remote.connection import SshSettings, is_ssh_address
from hashtrail.scan.results import NoLongerDue, ScanCancelled, ScanResult, SilentChange, TimeIsUp, describe_skipped, how_it_goes_on, time_limit
from hashtrail.scan.scanner import RootsToScan, roots_to_scan_again, scan_address
from hashtrail.scan.targets import FolderNotFound, address_to_scan, local_path
from hashtrail.units import parse_duration, plural

log = structlog.get_logger(__name__)

UNREADABLE_SHOWN = 10  # how many unreadable files are listed after a scan
EXIT_CODE_STOPPED = 130  # what programs return when they were stopped with Ctrl-C


@app.command(rich_help_panel=COLLECT)
def scan(
    ctx: typer.Context,
    folder: Annotated[
        Optional[str],
        typer.Argument(
            metavar="FOLDER",
            help="The folder to scan. A folder on another machine is written ssh://USER@HOST/PATH; that "
            "machine needs ssh and python3, nothing gets installed. To scan a folder again, the name of "
            "its root is enough.",
        ),
    ] = None,
    scan_all: Annotated[bool, typer.Option("--all", help="Scan all known roots again that are connected.")] = False,
    scan_due: Annotated[
        bool,
        typer.Option("--due", help="Scan the roots that are due, according to their schedules (see: hashtrail schedule)."),
    ] = False,
    root: Annotated[
        Optional[str],
        typer.Option(help="A name for the folder tree. Without it, a new one is named after the folder."),
    ] = None,
    moved: Annotated[
        bool,
        typer.Option("--moved", help="The root given with --root is now at this folder, e.g. a disk mounted elsewhere."),
    ] = False,
    verify: Annotated[
        bool,
        typer.Option(
            "--verify",
            help="Read every file again, also unchanged ones, and report files whose content changed "
            "without being saved, e.g. through bit rot. Ends with exit code 1 if there are any, if a file "
            "could not be read, or if it was stopped by --stop-after.",
        ),
    ] = False,
    download: Annotated[
        bool,
        typer.Option(
            "--download",
            help="Also read files that are only in the cloud (iCloud, Dropbox, ...). macOS downloads them for that, which can "
            "take long and needs space on this Mac. Without this option, they are never downloaded.",
        ),
    ] = False,
    exclude: ExcludeOption = None,
    default_excludes: DefaultExcludesOption = None,
    allow_mass_removal: AllowMassRemovalOption = False,
    jobs: Annotated[
        int, typer.Option(min=1, help="Files read at the same time. Use 1 for a single spinning disk.")
    ] = 4,
    stop_after: Annotated[
        Optional[str],
        typer.Option(
            help="Stop after this time, e.g. 6h or 90m. What was read is kept, and the next scan goes on from there. (With --verify, it begins from "
            "the start: then better verify one folder after the other.)"
        ),
    ] = None,
    remote_python: Annotated[
        str, typer.Option(help="The Python on the other machine, for ssh:// folders (e.g. /usr/local/bin/python3).")
    ] = "python3",
) -> None:
    """Scan a folder: read new and changed files, and remember what changed since the last scan."""
    if [folder is not None, scan_all, scan_due].count(True) != 1 or (root and folder is None):
        raise HashtrailError(
            "Say which folder to scan (hashtrail scan FOLDER), scan all again (hashtrail scan --all), or those that are "
            "due (hashtrail scan --due)."
        )
    if download and folder is None:
        raise HashtrailError("Say which folder to download files for: hashtrail scan FOLDER --download")
    options = {
        "also_exclude": exclude or [],
        "use_default_excludes": default_excludes,
        "jobs": jobs,
        "verify": verify,
        "allow_mass_removal": allow_mass_removal,
        "is_automatic": scan_due,
        "download": download,
        "ssh": SshSettings(remote_python=remote_python),
    }
    if stop_after is not None:
        options["end"] = time.monotonic() + parse_duration(stop_after)  # for all roots together
    if folder is not None and not ctx.obj.catalog_path.exists():
        _refuse_missing_folder(folder)
    with catalog_connection(ctx, create=folder is not None) as db:
        if scan_all:
            all_is_well = _scan_all(ctx, db, options)
        elif scan_due:
            all_is_well = _scan_due(ctx, db, options)
        else:
            address = address_to_scan(db, folder)
            all_is_well = _scan_and_report(ctx, db, address, {**options, "root_name": root, "allow_relocation": moved})
        _back_up(db)
    if not all_is_well:
        raise typer.Exit(1)


def _back_up(db: sqlite3.Connection) -> None:
    """Make a backup of the catalog, if it is time for one. Only a problem is worth mentioning."""
    problem = back_up_if_due(db)
    if problem:
        say_aside(f"{problem} (See: hashtrail backup)", style="yellow")


def _refuse_missing_folder(folder: str) -> None:
    """A typo shouldn't leave a new, empty catalog behind."""
    if not is_ssh_address(folder) and not os.path.isdir(local_path(folder)):
        raise FolderNotFound(local_path(folder), root=None)


def _scan_all(ctx: typer.Context, db: sqlite3.Connection, options: dict) -> bool:
    """Scan every root that can be reached. Returns False if there was a problem with any of them."""
    roots = roots_to_scan_again(db)
    if roots.are_none:
        raise HashtrailError("There is nothing to scan again yet. Start with: hashtrail scan FOLDER")
    return _scan_those(ctx, db, roots, options)


def _scan_due(ctx: typer.Context, db: sqlite3.Connection, options: dict) -> bool:
    """Scan every root that is due and can be reached. Returns False if there was a problem with any of them."""
    roots = roots_to_scan_again(db, only_due=True)
    if roots.are_none:
        say("No scan is due.")
    for root in roots.connected:
        log.info("scan.due", root=root.name, schedule=root.schedule, started_by="command line")
    return _scan_those(ctx, db, roots, options)


def _scan_those(ctx: typer.Context, db: sqlite3.Connection, roots: RootsToScan, options: dict) -> bool:
    """Scan these roots, one after the other. False if there was a problem with one of them."""
    for root in roots.not_connected:
        say(f"{root.name}: skipped, {root.path} is not connected.", style="yellow")
    for root in roots.gone:
        say(
            f"{root.name}: skipped, {root.path} doesn't exist anymore. What to do: hashtrail scan {shlex.quote(root.name)}",
            style="yellow",
        )
    all_is_well = True
    for root in roots.connected:
        try:
            again = {"root_name": root.name, "root_must_exist": True}
            all_is_well &= _scan_and_report(ctx, db, root.address, {**options, **again})
        except ScanCancelled:
            raise
        except NoLongerDue as error:  # no problem: e.g. the window has just scanned it
            say_aside(f"{root.name}: skipped. {error}")
        except HashtrailError as error:  # go on with the next root
            say_aside(f"{root.name}: {error}", style="red")
            all_is_well = False
    return all_is_well


def _scan_and_report(ctx: typer.Context, db: sqlite3.Connection, address: str, options: dict) -> bool:
    """Scan one folder and print the result. Returns False if a verify found files that are, or may be, damaged, or if it was stopped."""
    roots_before, scans_before = {root.name for root in list_roots(db)}, highest_scan_id(db)
    end = options.get("end")
    options = {name: value for name, value in options.items() if name != "end"}
    try:
        with keep_awake(), ScanDisplay(ctx.obj.verbose) as display, time_limit(end and end - time.monotonic(), display.should_stop) as should_stop:
            result = scan_address(db, address, on_progress=display.show, should_stop=should_stop, **options)
    except HashtrailError as error:
        for root_name, changes in damage_found_since(db, scans_before).items():  # nobody will hear of them again
            _print_silent_changes(db, root_name, changes)
        if not isinstance(error, ScanCancelled):
            raise
        is_verify, is_late = options["verify"], isinstance(error, TimeIsUp)
        if is_verify:
            say_aside(f"{'The time is up' if is_late else 'Stopped'}, so not all files were verified. {how_it_goes_on(verify=True)}")
        elif is_late:
            say_aside("The time is up. Everything read so far is kept: the next scan goes on from there.")
        else:
            say_aside("Stopped. Everything read so far is kept: scan again to continue.")
        raise typer.Exit(int(is_verify) if is_late else EXIT_CODE_STOPPED) from None
    _print_result(result)
    if result.silent_changes:
        _print_silent_changes(db, result.root_name, result.silent_changes)
    if result.root_name not in roots_before:
        say("Next: scan more folders and disks, then find duplicates with: hashtrail dupes, or: hashtrail dirs", style="dim")
    return not (options["verify"] and (result.silent_changes or result.unreadable or result.stats.vanished))


def _print_result(result: ScanResult) -> None:
    say(f"{result.label}: {result.stats.describe()}.")
    if skipped := describe_skipped(result.stats.skipped):
        say(f"{skipped}. More: hashtrail skipped {shlex.quote(result.root_name)}", style="dim")
    for note in result.notes:
        say(f"Note: {note}", style="yellow")
    if result.unreadable:
        say(describe_unreadable(result.unreadable), style="yellow")
        for problem in problems_first(result.unreadable)[:UNREADABLE_SHOWN]:
            say(f"  {problem.path}: {problem.reason}")
        if len(result.unreadable) > UNREADABLE_SHOWN:
            say(f"  ... and {len(result.unreadable) - UNREADABLE_SHOWN:,} more (all of them: hashtrail roots --unreadable)")
        for hint in hints_for(result.unreadable):
            say(hint, style="yellow")


def _print_silent_changes(db: sqlite3.Connection, root_name: str, changes: Sequence[SilentChange]) -> None:
    """List files that changed without a new modification time, with copies of their old content."""
    say(
        f"{plural(len(changes), 'file')} changed without being saved: damaged, or a program kept "
        "the old modification time. Copies of the old content:",
        style="red",
    )
    places = PlacesNow(db)
    rows = [
        {
            "path": change.path,
            "old_content": change.old_sha256.hex(),
            "copies": describe_copies(sightings_of_content(db, change.old_sha256, places=places)),
        }
        for change in changes
    ]
    columns = [
        Column("path", "File"),
        Column("old_content", "Old content", lambda sha256: f"{sha256[:12]}…"),
        Column("copies", "Copies of the old content"),
    ]
    print_rows(rows, columns, OutputFormat.table)
    say(f"To replace them by intact copies: hashtrail damaged --root {shlex.quote(root_name)} -o repair.sh", style="dim")


@app.command("import", rich_help_panel=COLLECT)
def import_command(
    ctx: typer.Context,
    manifests: Annotated[
        list[Path],
        typer.Argument(exists=True, dir_okay=False, help="Manifest files: sha256sum output, with or without header."),
    ],
    root_name: Annotated[str, typer.Option("--root", help="Root to import into. Created if needed.")],
    prefix: Annotated[
        Optional[str],
        typer.Option(
            help="The folder in the manifests' paths that is the root's folder, e.g. /share. "
            "Needed for a new root."
        ),
    ] = None,
    exclude: ExcludeOption = None,
    default_excludes: DefaultExcludesOption = None,
    allow_mass_removal: AllowMassRemovalOption = False,
) -> None:
    """Import lists of hashes (sha256sum output, e.g. from an older tool) as scans of a root."""
    with catalog_connection(ctx, create=True) as db:
        existed_before = get_root(db, root_name) is not None
        results = import_manifests(
            db,
            root_name,
            manifests,
            prefix,
            also_exclude=exclude or [],
            use_default_excludes=default_excludes,
            allow_mass_removal=allow_mass_removal,
        )
        _back_up(db)
    for result in results:
        say(f"{Path(result.source).name}: {result.stats.describe()}, imported into {result.root_name}.")
        for note in result.notes:
            say(f"  Note: {note}", style="yellow")
    if not existed_before:
        say("Imported files may not exist anymore, so they don't count as backups.", style="dim")
