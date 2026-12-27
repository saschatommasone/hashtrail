"""How this hashtrail was installed: as an app for the Mac, or as a package for Python (with pip).

The app (see packaging/) brings its own Python, and that can only run hashtrail. So whatever starts hashtrail
once more, or tells the user which name macOS shows for it, asks here.
"""

import os
import sys
from pathlib import Path


def is_mac_app() -> bool:
    """True in hashtrail.app. PyInstaller, which builds it, leaves this mark."""
    return getattr(sys, "frozen", False)


def own_command() -> list[str]:
    """How another program can start this hashtrail, e.g. macOS every hour. Options and commands come after it."""
    if is_mac_app():
        return [os.path.realpath(sys.executable)]  # not a link to it, e.g. the one for the terminal
    python = Path(sys.executable).with_name("python3")  # the same, whatever name it was started with
    return [str(python if python.exists() else sys.executable), "-m", "hashtrail"]


def command_for_window() -> list[str]:
    """How another program on a Mac can start this hashtrail so that it opens a window. Options and commands come after it.

    For the app, macOS does that itself: only then it knows that this is hashtrail, and which folders it may read.
    """
    if is_mac_app():
        app = Path(own_command()[0]).parents[2]  # hashtrail.app/Contents/MacOS/hashtrail
        return ["/usr/bin/open", "-n", "-a", str(app), "--args"]
    return own_command()


def name_for_macos() -> str:
    """The name in the questions and settings of macOS that are about reading folders."""
    return "hashtrail" if is_mac_app() else "Python"


def is_in_temporary_place() -> bool:
    """True if the app was opened right from the disk image, or where it was downloaded, and never moved from there.

    In the second case, macOS starts a copy in a folder with a random name. Neither place exists for long.
    """
    if not is_mac_app():
        return False
    program = os.path.realpath(sys.executable)
    return "/AppTranslocation/" in program or bool(os.statvfs(program).f_flag & os.ST_RDONLY)
