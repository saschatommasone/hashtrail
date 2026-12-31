"""Notifications of macOS about problems that nobody would notice otherwise: with a closed window, or behind other ones.

There are three kinds: an automatic scan failed, files are damaged or can't be read anymore, or there was no backup of the
catalog for a while, e.g. because its disk isn't connected. All of them can also be seen in the window and in the log.

- The same problem isn't told again for a week. When it is solved, it is forgotten, so the next time counts as a new one.
- The user can switch them off, for each catalog.
- If a notification can't be shown, that is no error: nothing depends on it.

macOS only lets registered apps show notifications of their own. So they are shown by `osascript`, which every Mac has. In the
settings of macOS, they belong to "Script Editor".
"""

import json
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import structlog

from hashtrail.backups import read_status as read_backup_status
from hashtrail.catalog.unreadable import UnreadablePath, is_only_in_cloud
from hashtrail.errors import HashtrailError
from hashtrail.scan.results import ScanResult, SilentChange
from hashtrail.settings import notification_file_for
from hashtrail.timestamps import format_local, utc_now
from hashtrail.units import plural

log = structlog.get_logger(__name__)

DAYS_OF_SILENCE = 7  # about a problem that was told already
DAYS_WITHOUT_BACKUP = 7  # a disk for backups isn't connected all the time, so one day without it is no problem

# The texts are arguments, and not a part of the program: a file name can contain anything.
_SCRIPT = (
    "on run argv",
    'display notification (item 2 of argv) with title "hashtrail" subtitle (item 1 of argv)',
    "end run",
)


@dataclass(frozen=True)
class _Memory:
    """What the user has chosen, and what they were told. It is in a small file next to the catalog."""

    is_on: bool = True
    told: dict[str, str] = field(default_factory=dict)  # problem -> when it was told the last time


def is_possible() -> bool:
    return sys.platform == "darwin"


def are_on(catalog: Path) -> bool:
    return is_possible() and _read(catalog).is_on


def switch(catalog: Path, is_on: bool) -> None:
    """Show notifications from now on, or don't. If they are switched on, what was told already is told again."""
    try:
        _write(catalog, _Memory(is_on=is_on))
    except OSError as error:
        raise HashtrailError(f"That can't be remembered next to the catalog: {error.strerror}.") from error
    log.info("notifications.switched_on" if is_on else "notifications.switched_off")


def show_example() -> bool:
    """Show one, so that the user can see whether macOS allows it. False if that wasn't possible."""
    return _show("This is how it looks", "hashtrail tells you here if a scan fails, a file is damaged or there are no backups.")


# --- the problems --------------------------------------------------------------------------


# `is_watched` is True if the user sees the problem in the window right now. Then a notification would only disturb.


def tell_scan_failed(catalog: Path, root_name: str, reason: str, is_watched: bool = False) -> None:
    if not is_watched:
        _tell(catalog, f"scan of {root_name}", f"The scan of {root_name} failed", reason)


def tell_about_result(catalog: Path, result: ScanResult, is_watched: bool = False) -> None:
    """After a scan that got to its end: tell which files are damaged, or can't be read anymore."""
    _forget(catalog, f"scan of {result.root_name}")
    if result.silent_changes:
        tell_about_damage(catalog, result.root_name, result.scan_id, result.silent_changes, is_watched)
    topic = f"unreadable files in {result.root_name}"
    first = _first_problem(result.unreadable)
    if first is None:
        _forget(catalog, topic)
    elif result.no_longer_readable and not is_watched:
        _tell(
            catalog,
            topic,
            f"Files in {result.root_name} can't be read anymore",
            f"An earlier scan could read {plural(result.no_longer_readable, 'file')} that this one could not, e.g. {first.path} ({first.reason}).",
        )


def tell_about_damage(catalog: Path, root_name: str, scan_id: int, changes: Sequence[SilentChange], is_watched: bool = False) -> None:
    """`scan_id`: which one has found it. Found once more, it is news again."""
    if not is_watched:
        _tell(
            catalog,
            f"damage in scan {scan_id}",
            f"Damaged files in {root_name}?",
            f"{plural(len(changes), 'file has', 'files have')} changed without being saved, e.g. {changes[0].path}",
        )


def tell_about_backup(catalog: Path, problem: str, is_watched: bool = False) -> None:
    """After looking whether a backup is due. `problem` says why there was none ("": all is well)."""
    topic = "backup"
    if not problem:
        _forget(catalog, topic)
    if not problem or is_watched:
        return
    last = read_backup_status(catalog).made_at
    if last and datetime.now(timezone.utc) - datetime.fromisoformat(last) < timedelta(days=DAYS_WITHOUT_BACKUP):
        return
    since = f"since {format_local(last).split(' ')[0]}" if last else "yet"
    _tell(catalog, topic, f"No backup of the catalog {since}", problem)


def _first_problem(unreadable: Sequence[UnreadablePath]) -> UnreadablePath | None:
    """A file that is only in the cloud is no problem."""
    return next((problem for problem in unreadable if not is_only_in_cloud(problem.reason)), None)


# --- telling it once -----------------------------------------------------------------------


def _tell(catalog: Path, topic: str, title: str, text: str) -> None:
    memory = _read(catalog)
    if not is_possible() or not memory.is_on or not _was_long_ago(memory.told.get(topic)):
        return
    if _show(title, text):
        log.info("notification.shown", title=title, text=text)
        told = {name: moment for name, moment in memory.told.items() if not _was_long_ago(moment)}
        _try_to_write(catalog, replace(memory, told={**told, topic: utc_now()}))


def _forget(catalog: Path, topic: str) -> None:
    memory = _read(catalog)
    if topic in memory.told:
        _try_to_write(catalog, replace(memory, told={name: moment for name, moment in memory.told.items() if name != topic}))


def _was_long_ago(moment: str | None) -> bool:
    if moment is None:
        return True
    return not timedelta(0) <= datetime.now(timezone.utc) - datetime.fromisoformat(moment) < timedelta(days=DAYS_OF_SILENCE)


def _read(catalog: Path) -> _Memory:
    try:
        memory = _Memory(**json.loads(notification_file_for(catalog).read_text(encoding="utf-8")))
        for moment in memory.told.values():
            _was_long_ago(moment)
    except (OSError, ValueError, TypeError, AttributeError):  # it isn't there, is damaged, or is from another version
        return _Memory()
    return memory


def _write(catalog: Path, memory: _Memory) -> None:
    file = notification_file_for(catalog)
    unfinished = file.with_name(f"{file.name}.unfinished")
    unfinished.write_text(json.dumps(asdict(memory)), encoding="utf-8")
    unfinished.replace(file)  # so nobody ever reads half of it


def _try_to_write(catalog: Path, memory: _Memory) -> None:
    try:
        _write(catalog, memory)
    except OSError as error:  # e.g. a full disk. Then something is told twice
        log.info("notifications.not_remembered", reason=error.strerror)


def _show(title: str, text: str) -> bool:
    command = ["/usr/bin/osascript", *(part for line in _SCRIPT for part in ("-e", line)), title, text]
    try:
        answer = subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=20, check=False)
        problem = answer.stderr.strip() if answer.returncode else ""
    except (OSError, subprocess.SubprocessError) as error:
        problem = str(error)
    if problem:
        log.info("notification.failed", title=title, reason=problem)
    return not problem
