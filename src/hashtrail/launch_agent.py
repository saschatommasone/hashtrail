"""Letting macOS start hashtrail every hour, so that what is due is scanned while the window is closed, too.

macOS calls such a job a launch agent. It is described by a file in ~/Library/LaunchAgents, and `launchctl`
tells the system about it. If the Mac sleeps at that time, it is started when the Mac wakes up. What it does is
in background_scans.py. The user can also see it, and switch it off, in the system settings ("Login Items").

There is one job for each user, for one catalog.
"""

import os
import plistlib
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import structlog

from hashtrail.errors import HashtrailError
from hashtrail.installation import is_in_temporary_place, own_command
from hashtrail.settings import background_error_file_for

LABEL = "hashtrail.automatic-scans"
AGENTS_FOLDER = Path.home() / "Library" / "LaunchAgents"
MINUTE = 7  # of every hour; not 0, when many other programs start something
SECONDS_TO_WAIT_FOR_MACOS = 10

log = structlog.get_logger(__name__)


def is_possible() -> bool:
    """Only on a Mac. Elsewhere, `hashtrail scan --due` can be run by cron or the like."""
    return sys.platform == "darwin"


def catalog_of_job() -> Path | None:
    """The catalog in which macOS scans what is due. None if it doesn't do that in any."""
    return _catalog_in_description() if is_possible() else None


def is_switched_on(catalog: Path) -> bool:
    """True if macOS scans what is due in this catalog."""
    catalog_now = catalog_of_job()
    return catalog_now is not None and os.path.realpath(catalog_now) == os.path.realpath(catalog)


def described_at() -> datetime | None:
    """When the job was switched on, or described anew the last time. None if there is none."""
    try:
        return datetime.fromtimestamp(_agent_file().stat().st_mtime, timezone.utc)
    except OSError:
        return None


def switch_on(catalog: Path) -> None:
    """Let macOS start `hashtrail background run` every hour from now on, and once right away.

    If it did that for another catalog, that one isn't scanned anymore.
    """
    if is_in_temporary_place():
        raise HashtrailError(
            "Please move hashtrail to the folder “Applications” first, and open it from there. Where it is now, macOS "
            "wouldn't find it anymore later."
        )
    file = _agent_file()
    _write_description(file, _description(catalog))
    _launchctl("bootout", _service())  # an earlier one, if there is one
    _launchctl("enable", _service())
    answer = _launchctl("bootstrap", _domain(), str(file))
    give_up_at = time.monotonic() + SECONDS_TO_WAIT_FOR_MACOS
    while answer.returncode != 0 and time.monotonic() < give_up_at:  # it can still be ending the earlier one
        time.sleep(0.5)
        answer = _launchctl("bootstrap", _domain(), str(file))
    if answer.returncode != 0:
        file.unlink(missing_ok=True)
        raise HashtrailError(
            f"macOS didn't accept the background job: {answer.stderr.strip() or answer.returncode}. Maybe it is switched "
            "off in System Settings > General > Login Items."
        )
    log.info("background.switched_on", catalog=str(catalog), description=str(file))
    run_now()


def switch_off() -> None:
    """Let macOS forget about it. If it is scanning right now, that scan is stopped in good order."""
    _launchctl("bootout", _service())
    _agent_file().unlink(missing_ok=True)
    log.info("background.switched_off")


def run_now() -> None:
    """Start it now, and not only at the next full hour, e.g. because a schedule was changed."""
    _launchctl("kickstart", _service())


def update_if_needed(catalog: Path) -> None:
    """Describe the job anew if hashtrail or its Python are somewhere else now. Else, macOS would not find them."""
    if not is_switched_on(catalog) or is_in_temporary_place():  # e.g. just having a look at a new version
        return
    catalog = catalog_of_job()  # the same file, but maybe reached in another way. That is no reason to change anything.
    if _agent_file().read_bytes() != _description(catalog):
        switch_on(catalog)


# --- the description -----------------------------------------------------------------------


def _agent_file() -> Path:
    return AGENTS_FOLDER / f"{LABEL}.plist"


def _write_description(file: Path, description: bytes) -> None:
    """Either all of it is written, or the file stays as it was: macOS and hashtrail couldn't read half of it."""
    unfinished = file.with_name(f"{file.name}.unfinished")
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        unfinished.write_bytes(description)
        unfinished.replace(file)
    except OSError as error:  # e.g. a full disk
        unfinished.unlink(missing_ok=True)
        raise HashtrailError(f"The background job can't be written to {file}: {error.strerror}.") from error


def _description(catalog: Path) -> bytes:
    """What macOS has to know. The keys are explained by `man launchd.plist`."""
    catalog = catalog.absolute()
    return plistlib.dumps(
        {
            "Label": LABEL,
            "ProgramArguments": [*own_command(), "--catalog", str(catalog), "background", "run"],
            "StartCalendarInterval": {"Minute": MINUTE},
            "ProcessType": "Background",  # other programs come first
            # Folders that are only in iCloud can be listed, as in the window. (Their files are not read.)
            "MaterializeDatalessFiles": True,
            "StandardErrorPath": str(background_error_file_for(catalog)),
        }
    )


def _catalog_in_description() -> Path | None:
    """The catalog in the description. None if there is no description, or if nobody can understand it."""
    try:
        arguments = plistlib.loads(_agent_file().read_bytes())["ProgramArguments"]
        return Path(arguments[arguments.index("--catalog") + 1])
    except Exception:  # there are many ways in which such a file can be damaged
        return None


# --- talking to macOS ----------------------------------------------------------------------


def _domain() -> str:
    return f"gui/{os.getuid()}"  # the programs that belong to the user's session


def _service() -> str:
    return f"{_domain()}/{LABEL}"


def _launchctl(*arguments: str) -> subprocess.CompletedProcess:
    return subprocess.run(["/bin/launchctl", *arguments], capture_output=True, text=True, check=False)
