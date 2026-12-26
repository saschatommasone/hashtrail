"""Keeping a Mac awake while it scans: the first scan of a big disk can take all night."""

import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager


@contextmanager
def keep_awake(only_if_plugged_in: bool = False) -> Iterator[None]:
    """During the `with` block, a Mac doesn't fall asleep on its own. (Closing its lid still works.)

    `only_if_plugged_in` is for scans that nobody has asked for: they shouldn't empty the battery.
    On other systems, this does nothing.
    """
    caffeinate = shutil.which("caffeinate") if sys.platform == "darwin" else None  # a part of macOS
    if caffeinate is None:
        yield
        return
    # -i: don't sleep when idle. -s: the same, but only while plugged in.
    # -w: end together with this program, even if it crashes.
    how = "-s" if only_if_plugged_in else "-i"
    process = subprocess.Popen(
        [caffeinate, how, "-w", str(os.getpid())], stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    try:
        yield
    finally:
        process.terminate()
        process.wait()
