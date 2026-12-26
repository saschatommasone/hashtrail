"""Where the catalog and the log file are, unless the user says otherwise.

Shared by the command line and the GUI.
"""

import os
from pathlib import Path

DEFAULT_CATALOG = Path.home() / ".hashtrail" / "catalog.db"
CATALOG_ENVIRONMENT_VARIABLE = "HASHTRAIL_CATALOG"
LOG_FILE_NAME = "hashtrail.log.jsonl"
BACKGROUND_STATUS_FILE_NAME = "hashtrail.background.json"
BACKGROUND_ERROR_FILE_NAME = "hashtrail.background-errors.txt"


def default_catalog_path() -> Path:
    """$HASHTRAIL_CATALOG if it is set (and not empty), else ~/.hashtrail/catalog.db."""
    return Path(os.environ.get(CATALOG_ENVIRONMENT_VARIABLE) or DEFAULT_CATALOG).expanduser()


def background_status_file_for(catalog_path: Path) -> Path:
    """What scans with a closed window have found out last (see background_scans.py)."""
    return catalog_path.parent / BACKGROUND_STATUS_FILE_NAME


def background_error_file_for(catalog_path: Path) -> Path:
    """What Python says if it can't even start hashtrail in the background. Stays empty if all is well."""
    return catalog_path.parent / BACKGROUND_ERROR_FILE_NAME


def log_file_for(catalog_path: Path) -> Path:
    """The JSON-lines log file is written next to the catalog."""
    return catalog_path.parent / LOG_FILE_NAME
