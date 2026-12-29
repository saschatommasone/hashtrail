"""How fast is a disk with listing files, and what makes it faster? For developers, and for people with a slow NAS.

    python docs/measure_listing.py /Volumes/share/Photos

It only looks at names, sizes and dates, and changes nothing. The subfolders are shared out at random among the ways to list them,
because a computer remembers what it has just seen: the same folder is always faster the second time. So take a folder with many
subfolders that nobody has looked at since the disk was connected.
"""

import os
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from hashtrail.scan.bulk_listing import NotPossible, list_at_once  # noqa: E402
from hashtrail.scan.walker import FOLDERS_AHEAD, _ask_one_by_one  # noqa: E402

FOLDERS = 400  # as many are enough


def main(top: Path) -> None:
    folders, to_visit = [], [str(top)]
    while to_visit and len(folders) < FOLDERS:
        with os.scandir(to_visit.pop(0)) as entries:
            below = [entry.path for entry in entries if entry.is_dir(follow_symlinks=False) and not entry.name.startswith((".", "@"))]
        folders += below
        to_visit += below
    random.shuffle(folders)
    ways = {
        "one file after the other": (1, _ask_one_by_one),
        "all files of a folder at once": (1, list_at_once),
        f"one after the other, {FOLDERS_AHEAD} folders at a time": (FOLDERS_AHEAD, _ask_one_by_one),
        f"at once, {FOLDERS_AHEAD} folders at a time (as hashtrail does it)": (FOLDERS_AHEAD, list_at_once),
    }
    print(f"{len(folders)} folders in {top}")
    for number, (name, (jobs, ask)) in enumerate(ways.items()):
        share = folders[number :: len(ways)]
        begin = time.perf_counter()
        try:
            with ThreadPoolExecutor(jobs) as pool:
                files = sum(pool.map(lambda folder, ask=ask: sum(entry.is_file for entry in ask(folder)), share))
        except NotPossible as reason:
            print(f"{name:65} not possible: {reason}")
            continue
        seconds = time.perf_counter() - begin
        print(f"{name:65} {files:8,} files in {seconds:6.2f} s: {files / seconds if seconds else 0:10,.0f} files per second")


if __name__ == "__main__":
    if len(sys.argv) != 2 or not Path(sys.argv[1]).is_dir():
        sys.exit(__doc__)
    main(Path(sys.argv[1]))
