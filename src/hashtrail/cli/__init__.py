"""The `hashtrail` command line.

The commands are grouped in modules by topic. Each command only reads its options and
calls the module that does the work, so the logic can be read and tested without the
command-line layer.

    app.py                 the main command and its options, opening the catalog, errors
    options.py             options used by several commands
    scan_progress.py       the progress bar of a scan, and stopping it with Ctrl-C
    collect_commands.py    scan, import: bring hashes into the catalog
    background_commands.py background, notifications: scan what is due while the window is closed, and tell about problems
    duplicate_commands.py  dupes, dirs, compare, cleanup: files and folders that exist more than once, and what could go
    backup_commands.py     covered, rescue, unique, lost: is the data safe, and what has to be copied first?
    discard_commands.py    discard: what was thrown away on purpose
    find_commands.py       find, where: files by name, size, date or hash, and every place of a file
    history_commands.py    diff, history: what changed, and when
    catalog_commands.py    roots, scans, export, excludes, skipped, schedule, rename, forget, backup: manage the catalog
    gui_command.py         gui, finder: start the desktop GUI, also from the menu of the Finder
"""

from hashtrail.cli.app import app, run

# Importing these modules registers their commands; --help lists them in this order.
from hashtrail.cli import (  # noqa: E402, F401
    gui_command,
    collect_commands,
    background_commands,
    duplicate_commands,
    backup_commands,
    discard_commands,
    find_commands,
    history_commands,
    catalog_commands,
)

__all__ = ["app", "run"]
