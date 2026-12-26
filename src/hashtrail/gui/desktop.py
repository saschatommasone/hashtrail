"""Showing a file in the system's file manager (Finder, Explorer, ...)."""

import subprocess
import sys
from pathlib import Path

from PyQt6.QtCore import QUrl
from PyQt6.QtGui import QDesktopServices


def file_manager_name() -> str:
    return {"darwin": "Finder", "win32": "Explorer"}.get(sys.platform, "file manager")


def show_in_file_manager(path: Path) -> bool:
    """Show `path` in the file manager, selected if possible. False if it isn't on this computer."""
    if not path.exists():
        return False
    if sys.platform == "darwin":
        subprocess.run(["open", "-R", str(path)], check=False)
    elif sys.platform == "win32":
        subprocess.run(["explorer", f"/select,{path}"], check=False)
    else:  # Linux and others: open the folder that contains the file
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent)))
    return True
