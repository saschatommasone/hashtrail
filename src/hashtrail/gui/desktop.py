"""What is around the window: the system's file manager (Finder, Explorer, ...), and whether somebody is looking."""

import os
import subprocess
import sys
from pathlib import Path

from PyQt6.QtCore import Qt, QUrl
from PyQt6.QtGui import QDesktopServices, QGuiApplication

from hashtrail.silent_disks import ask_disk


def is_somebody_looking() -> bool:
    """False if another program is in front. Then nobody sees what happens in the window."""
    return QGuiApplication.applicationState() == Qt.ApplicationState.ApplicationActive


def file_manager_name() -> str:
    return {"darwin": "Finder", "win32": "Explorer"}.get(sys.platform, "file manager")


def show_in_file_manager(path: Path) -> bool:
    """Show `path` in the file manager, selected if possible. False if it isn't on this computer (right now)."""
    if not ask_disk(os.path.exists, str(path), if_silent=False):
        return False
    if sys.platform == "darwin":
        subprocess.run(["open", "-R", str(path)], check=False)
    elif sys.platform == "win32":
        subprocess.run(["explorer", f"/select,{path}"], check=False)
    else:  # Linux and others: open the folder that contains the file
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent)))
    return True
