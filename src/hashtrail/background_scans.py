"""Scanning what is due while the window is closed: what macOS starts every hour (see launch_agent.py).

Nobody sees what happens then. So it is all logged, and what the user should know is kept in a small file next
to the catalog, for the window: when this ran last, which folders it isn't allowed to read, and which scans
could not even begin. (If a scan fails later, the catalog knows that.)
"""

import json
import os
import signal
import sqlite3
import threading
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path

import structlog

from hashtrail import launch_agent, notifications
from hashtrail.catalog.database import about_one_moment, catalog_file, open_catalog
from hashtrail.catalog.lock import CatalogBusy
from hashtrail.catalog.roots import Root, is_connected, list_roots
from hashtrail.catalog.scans import ABORTED, RUNNING, finish_scan, last_scan_of_whole_root
from hashtrail.errors import HashtrailError
from hashtrail.installation import name_for_macos
from hashtrail.keep_awake import keep_awake
from hashtrail.remote.connection import SshSettings
from hashtrail.scan.results import NoLongerDue, ScanCancelled
from hashtrail.scan.scanner import roots_to_scan_again, scan_address
from hashtrail.scan.schedule import is_due
from hashtrail.settings import background_status_file_for
from hashtrail.steps import StopCheck
from hashtrail.timestamps import format_day, format_local, to_utc_text, utc_now
from hashtrail.watchdog import Watchdog

log = structlog.get_logger(__name__)

REASONS_OF_MACOS = ("Operation not permitted", "Permission denied")
ONLY_WHILE_OPEN = "Automatic scans only run while hashtrail is open."
SILENT_FOR_TOO_LONG = timedelta(days=3)  # it looks every hour, but not while the Mac is off, e.g. over a weekend
HANGS_AFTER_SECONDS = 3600  # without any progress; a huge folder on a slow network disk can take some minutes


@dataclass(frozen=True)
class BackgroundStatus:
    """What a run has found out."""

    looked_at: str  # when it began
    # Both: name of a root -> reason
    not_readable: dict[str, str] = field(default_factory=dict)  # roots whose folder can't be read
    failed: dict[str, str] = field(default_factory=dict)  # roots whose last scan failed, e.g. on a NAS that is off
    readable: list[str] = field(default_factory=list)  # roots whose folder could be read


def scan_what_is_due(db: sqlite3.Connection, should_stop: StopCheck) -> None:
    """One run: look at the folders, scan those that are due, and remember how it went."""
    catalog = catalog_file(db)
    last_status = read_status(catalog) or BackgroundStatus(looked_at="")
    due_roots = roots_to_scan_again(db, only_due=True).connected
    due_roots.sort(key=lambda root: root.name in last_status.failed)  # so that one that hangs doesn't hinder others
    # What has failed the last time counts until it is tried again.
    failed = {root.name: last_status.failed[root.name] for root in due_roots if root.name in last_status.failed}
    status = _look_into_folders(db, last_status, due_roots, BackgroundStatus(utc_now(), failed=failed))
    for name, reason in status.not_readable.items():
        if last_status.not_readable.get(name) != reason:  # not every hour again
            log.info("background.folder_not_readable", root=name, reason=reason)
            notifications.tell_scan_failed(catalog, name, f"Its folder can't be read: {reason}.")
    # Now, and not only at the end: a scan can take hours.
    _write_status(catalog, status)
    for root in due_roots:
        if should_stop():
            return  # before the next scan begins: there is only one try per day
        if root.name in status.not_readable:
            continue
        log.info("scan.due", root=root.name, schedule=root.schedule, started_by="background")
        failed = {name: reason for name, reason in status.failed.items() if name != root.name}
        give_up = partial(_give_up, catalog, root, replace(status, failed={**failed, root.name: _HANGS}))
        try:
            with keep_awake(only_if_plugged_in=True), Watchdog(HANGS_AFTER_SECONDS, give_up) as watchdog:
                result = scan_address(
                    db,
                    root.address,
                    root_name=root.name,
                    is_automatic=True,
                    on_progress=watchdog.note,
                    should_stop=should_stop,
                    ssh=SshSettings(has_terminal=False),
                )
            notifications.tell_about_result(catalog, result)
        except (CatalogBusy, ScanCancelled):
            return  # the window is scanning, or the Mac is being shut down: another time
        except NoLongerDue as error:
            log.info("scan.skipped", root=root.name, reason=error.message)
        except HashtrailError as error:  # go on with the next root
            log.info("scan.failed", root=root.name, address=root.address, error=error.message)
            failed[root.name] = error.message
        except Exception as error:  # not expected: with all details in the log. The next root may be fine.
            log.exception("scan.failed", root=root.name, address=root.address, error=str(error))
            failed[root.name] = str(error) or type(error).__name__
        if root.name in failed:
            notifications.tell_scan_failed(catalog, root.name, failed[root.name])
        if failed != status.failed:
            status = replace(status, failed=failed)
            _write_status(catalog, status)


_HANGS = "it didn't get on for an hour, so it was given up. Is the disk or share still connected?"


def _give_up(catalog: Path, root: Root, status: BackgroundStatus) -> None:
    """The scan of this root hangs: note that, and end this program. (Another thread is waiting for the disk.)"""
    log.info("scan.failed", root=root.name, address=root.address, error=_HANGS)
    try:
        notifications.tell_scan_failed(catalog, root.name, _HANGS)
        _write_status(catalog, status)
        db = open_catalog(catalog, must_exist=True)
        scan = last_scan_of_whole_root(db, root.id)
        if scan is not None and scan["status"] == RUNNING:
            finish_scan(db, scan["id"], ABORTED, {"reason": _HANGS, "is_automatic": True})
    finally:  # whatever happens
        os._exit(1)


def stop_on_request() -> StopCheck:
    """A check for `should_stop`: True as soon as the system asks this program to end, e.g. at a shutdown."""
    stop_requested = threading.Event()
    signal.signal(signal.SIGTERM, lambda signal_number, frame: stop_requested.set())
    return stop_requested.is_set


def _look_into_folders(
    db: sqlite3.Connection, last_status: BackgroundStatus, due_roots: Sequence[Root], status: BackgroundStatus
) -> BackgroundStatus:
    """Note in the status which folders of roots with a schedule can be read, also of those that aren't due.

    macOS protects some folders, and asks the user when a program wants to read one for the first time. This
    way, it asks right after background scans were switched on, and not in the middle of the night.

    But once a folder could be read, it is left alone until it is due: looking into it every hour would never let
    its disk sleep.
    """
    not_readable, readable = {}, []
    for root in list_roots(db):
        if root.schedule is None or root.is_remote:
            continue
        if root.name in last_status.readable and root not in due_roots:
            readable.append(root.name)
        elif is_connected(root):
            try:
                os.listdir(root.path)
            except OSError as error:
                not_readable[root.name] = error.strerror or str(error)
            else:
                readable.append(root.name)
    return replace(status, not_readable=not_readable, readable=readable)


# --- for the user --------------------------------------------------------------------------


@about_one_moment
def describe_automatic_scans(db: sqlite3.Connection, catalog: Path) -> tuple[str, list[str]]:
    """When automatic scans run, and what keeps them from working: a sentence or two for each problem."""
    failed, not_readable, problems = problems_of_automatic_scans(db), {}, []
    if not launch_agent.is_switched_on(catalog):
        when = ONLY_WHILE_OPEN
        other_catalog = launch_agent.catalog_of_job()
        if other_catalog is not None:
            when += f" (While it is closed, macOS looks after another catalog: {other_catalog})"
    else:
        status = read_status(catalog_file(db))
        last_look = f"Last look: {format_local(status.looked_at)}." if status else "It hasn't looked yet."
        when = f"Automatic scans also run while hashtrail is closed: macOS looks every hour what is due. {last_look}"
        moments = [launch_agent.described_at(), status and datetime.fromisoformat(status.looked_at)]
        last_sign = max(filter(None, moments), default=None)
        if last_sign and datetime.now(timezone.utc) - last_sign > SILENT_FOR_TOO_LONG:
            problems.append(
                f"macOS hasn't looked since {format_day(to_utc_text(last_sign))}. If this Mac was on in the meantime, the background job "
                "doesn't work: maybe hashtrail was "
                "moved, or the job is switched off in System Settings > General > Login Items. Switch it off here and on again."
            )
        if status is not None:
            # Since then, roots can have been renamed or removed, or scanned by somebody else.
            scheduled = {root.name: root for root in list_roots(db) if root.schedule is not None}
            not_readable = {name: reason for name, reason in status.not_readable.items() if name in scheduled}
            still_due = {name for name, root in scheduled.items() if is_due(db, root)}
            failed |= {name: reason for name, reason in status.failed.items() if name in still_due}
    problems += [f"{name} can't be read in the background: {reason}." for name, reason in not_readable.items()]
    if any(reason in REASONS_OF_MACOS for reason in not_readable.values()):
        problems.append(
            "To allow it: System Settings > Privacy & Security > Files and Folders (or Full Disk Access), and "
            f"there “{name_for_macos()}”."
        )
    failed = {name: reason for name, reason in failed.items() if name not in not_readable}
    problems += [f"The last automatic scan of {name} failed: {reason}" for name, reason in failed.items()]
    if failed:
        problems.append(f"To decide what to do, scan {'it' if len(failed) == 1 else 'them'} yourself.")
    return when, problems


def _write_status(catalog: Path, status: BackgroundStatus) -> None:
    file = background_status_file_for(catalog)
    unfinished = file.with_name(f"{file.name}.unfinished")
    try:
        unfinished.write_text(json.dumps(asdict(status)), encoding="utf-8")
        unfinished.replace(file)  # so nobody ever reads half of it
    except OSError as error:  # e.g. a full disk: no reason not to try the scans
        log.info("background.status_not_written", reason=error.strerror)


def read_status(catalog: Path) -> BackgroundStatus | None:
    """What the last run has found out. None if there was none yet."""
    try:
        status = BackgroundStatus(**json.loads(background_status_file_for(catalog).read_text(encoding="utf-8")))
        datetime.fromisoformat(status.looked_at)
        return replace(
            status, not_readable=dict(status.not_readable), failed=dict(status.failed), readable=list(status.readable)
        )
    except (OSError, ValueError, TypeError):  # it isn't there, is damaged, or is from another version
        return None


def problems_of_automatic_scans(db: sqlite3.Connection) -> dict[str, str]:
    """The roots whose last scan was an automatic one that failed: name -> reason.

    If somebody has stopped it, or if the Mac was shut down, that is no problem.
    """
    problems = {}
    for root in list_roots(db):
        last = last_scan_of_whole_root(db, root.id)
        if root.schedule is None or last is None or last["status"] != ABORTED:
            continue
        if last.get("is_automatic") and not last.get("was_cancelled"):
            problems[root.name] = last.get("reason", "")
    return problems
