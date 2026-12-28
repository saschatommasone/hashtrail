"""Where the catalog, the log file and the backups of both are, unless the user says otherwise.

Shared by the command line and the GUI.
"""

import os
import re
import shutil
from pathlib import Path

DEFAULT_CATALOG = Path.home() / ".hashtrail" / "catalog.db"
CATALOG_ENVIRONMENT_VARIABLE = "HASHTRAIL_CATALOG"
LOG_FILE_NAME = "hashtrail.log.jsonl"
BACKGROUND_STATUS_FILE_NAME = "hashtrail.background.json"
BACKGROUND_ERROR_FILE_NAME = "hashtrail.background-errors.txt"
BACKUP_FOLDER_NAME = "hashtrail.backups"


def default_catalog_path() -> Path:
    """$HASHTRAIL_CATALOG if it is set (and not empty), else ~/.hashtrail/catalog.db."""
    return Path(os.environ.get(CATALOG_ENVIRONMENT_VARIABLE) or DEFAULT_CATALOG).expanduser()


def follow_link(catalog_path: Path) -> Path:
    """If the catalog is a symbolic link: the file it leads to. Everything that belongs to the catalog is next to that one.

    SQLite does the same with its own files. If only some parts of hashtrail did it, they would look for the log and the backups
    in different folders.
    """
    if not catalog_path.is_symlink():
        return catalog_path
    real_path = catalog_path.resolve()
    log_so_far, log_file = log_file_for(catalog_path), log_file_for(real_path)
    if real_path.exists() and log_so_far.exists() and not log_file.exists():  # version 1.0.0 has written it next to the link
        try:
            shutil.copyfile(log_so_far, log_file)
        except OSError:  # nobody can write there. Then the catalog can't be used either, and that is explained later
            pass
    return real_path


def background_status_file_for(catalog_path: Path) -> Path:
    """What scans with a closed window have found out last (see background_scans.py)."""
    return catalog_path.parent / BACKGROUND_STATUS_FILE_NAME


def background_error_file_for(catalog_path: Path) -> Path:
    """What Python says if it can't even start hashtrail in the background. Stays empty if all is well."""
    return catalog_path.parent / BACKGROUND_ERROR_FILE_NAME


def log_file_for(catalog_path: Path) -> Path:
    """The JSON-lines log file is written next to the catalog."""
    return catalog_path.parent / LOG_FILE_NAME


def backup_status_file_for(catalog_path: Path) -> Path:
    """Where the backups of this catalog are, and how the last one went (see backups.py)."""
    return catalog_path.with_name(f"{catalog_path.name}.backups.json")


def notification_file_for(catalog_path: Path) -> Path:
    """Whether the user wants notifications, and what they were told already (see notifications.py)."""
    return catalog_path.with_name(f"{catalog_path.name}.notifications.json")


def request_file_for(catalog_path: Path) -> Path:
    """What an open window should do, for a moment (see gui/requests.py)."""
    return catalog_path.with_name(f"{catalog_path.name}.request.json")


def window_lock_file_for(catalog_path: Path) -> Path:
    """Locked by the window that takes such requests."""
    return catalog_path.with_name(f"{catalog_path.name}.window")


def is_backup_folder_name(name: str) -> bool:
    """True for the name of a folder that only hashtrail's backups are in: "hashtrail.backups", or "hashtrail.backups-2"."""
    return re.fullmatch(rf"{re.escape(BACKUP_FOLDER_NAME)}(-\d+)?", name) is not None


def backup_folders_next_to(catalog_path: Path) -> list[Path]:
    """The folders with backups that are in the same folder as the catalog."""
    try:
        names = os.listdir(catalog_path.parent)
    except OSError:
        return []
    return [catalog_path.with_name(name) for name in sorted(names) if is_backup_folder_name(name)]
