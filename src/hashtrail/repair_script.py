"""Writing down how damaged files can be replaced by intact copies (see analysis/damage.py), as a script for the user.

hashtrail itself changes no file of the user. This script does, if the user runs it. It relies on nothing but the two hashes: the
new file must have the hash from before the damage, and the old one the hash of the damaged content. If somebody has changed the
file in the meantime, it is left alone. The damaged file isn't deleted, but gets another name: maybe it isn't damaged at all, and a
program has kept its old date on purpose.

What it has in common with other scripts is in shell_scripts.py.
"""

import os
import shlex
import uuid
from datetime import datetime
from pathlib import Path

import structlog

from hashtrail.analysis.damage import DamageReport
from hashtrail.errors import HashtrailError
from hashtrail.shell_scripts import fill_in, for_comment, quoted, save
from hashtrail.units import format_size, plural

log = structlog.get_logger(__name__)

_SCRIPT = r"""#!/bin/sh
# hashtrail repair script
#
# It was made by hashtrail on @DATE@. It is about files that seem to be damaged: their content has
# changed, but not their date, so nobody has saved them. It replaces them by intact copies. hashtrail itself never changes
# anything in your folders. This script does, but only if you run it:
#
#     sh @NAME@              asks first, then replaces the files
#     sh @NAME@ --check      only reads them and their copies, and changes nothing
#
# At the end, there are lines for each file: @AMOUNT@. First the damaged file, then the intact copy, then the new
# name of the damaged file: it isn't deleted. The two long numbers are the SHA-256 hashes of what the file should contain, and of
# what it contains now. A file is only replaced if both are right. If you don't want to replace a file, delete its lines.

set -u

how=repair
case "${1-}" in
    '') ;;
    --check) how=check ;;
    *) printf 'Usage: sh %s [--check]\n' "$0" >&2; exit 2 ;;
esac

repaired=0
fine_already=0
left_alone=0
is_stopped=no
trap 'is_stopped=yes' HUP INT TERM # HUP: somebody closes the window of the Terminal

leave_alone() { # REASON
    left_alone=$((left_alone + 1))
    printf 'LEFT ALONE. %s\n' "$1"
}

finish() {
    if [ $how = check ]; then
        printf '\n%s could be replaced, %s are fine already, %s would be left alone. Nothing was changed.\n' "$repaired" "$fine_already" "$left_alone"
        return
    fi
    printf '\n%s replaced, %s are fine already, %s left alone.\n' "$repaired" "$fine_already" "$left_alone"
    if [ $((repaired + fine_already)) -gt 0 ]; then
        printf '%s\n' @WHAT_NEXT@
    fi
}

hash_of() { # FILE
    # From the input, because these programs write odd names in an odd way.
    if command -v sha256sum >/dev/null 2>&1; then sha256sum <"$1"; else shasum -a 256 <"$1"; fi 2>/dev/null | cut -c 1-64
}

repair() { # FILE COPY NEW_NAME_OF_FILE INTACT_HASH DAMAGED_HASH
    if [ $is_stopped = yes ]; then
        finish
        exit 130
    fi
    printf '%s: ' "$1" # reading big files takes a while
    unfinished="${1%/*}/hashtrail-@ID@.unfinished" # nothing else has this name, only what this script has begun
    if [ ! -e "$1" ] && [ ! -L "$1" ] && [ -f "$3" ]; then
        mv -n "$3" "$1" # the script was killed in the middle of this file the last time
    fi
    if [ -L "$1" ] || [ ! -f "$1" ]; then
        leave_alone "It isn't there anymore."
        return
    fi
    now=$(hash_of "$1")
    if [ "$now" = "$4" ]; then
        fine_already=$((fine_already + 1))
        printf 'fine already\n'
    elif [ "$now" != "$5" ]; then
        leave_alone "It has another content by now, or can't be read."
    elif [ -e "$3" ] || [ -L "$3" ]; then
        leave_alone "There is something with the name that it should get: $3"
    elif [ -L "$2" ] || [ ! -f "$2" ]; then
        leave_alone "The intact copy isn't there: $2"
    elif [ $how = check ]; then
        if [ "$(hash_of "$2")" = "$4" ]; then
            repaired=$((repaired + 1))
            printf 'could be replaced by %s\n' "$2"
        else
            leave_alone "This copy isn't intact anymore, or can't be read: $2"
        fi
    else
        rm -f "$unfinished" # from the last time, if the script was killed
        cp "$2" "$unfinished"
        if [ $is_stopped = yes ]; then
            rm -f "$unfinished"
            leave_alone "You have stopped the script."
        elif [ "$(hash_of "$unfinished")" != "$4" ]; then
            rm -f "$unfinished"
            leave_alone "The new file isn't intact. Is there enough space, and is this copy all right? $2"
        else
            touch -r "$1" "$unfinished" # with the same date
            replace "$1" "$3" "$unfinished"
        fi
    fi
}

replace() { # FILE NEW_NAME_OF_FILE NEW_FILE
    # What counts is what is there after that: mv can be stopped right after it has done its work.
    mv -n "$1" "$2"
    if [ -e "$1" ] || [ ! -e "$2" ]; then
        rm -f "$3"
        leave_alone "It can't get another name."
        return
    fi
    mv -n "$3" "$1"
    if [ -e "$3" ] || [ ! -e "$1" ]; then
        [ -e "$1" ] || mv -n "$2" "$1"
        rm -f "$3"
        leave_alone "The new file can't get its name."
    else
        repaired=$((repaired + 1))
        printf 'replaced. The damaged one is now: %s\n' "$2"
    fi
}

if ! command -v sha256sum >/dev/null 2>&1 && ! command -v shasum >/dev/null 2>&1; then
    printf 'This system has neither sha256sum nor shasum, so it is not possible to tell which file is intact.\n' >&2
    exit 1
fi
if [ $how = repair ]; then
    printf 'This replaces %s by intact copies. The damaged ones get another name, and are not deleted. Go on? [y/N] ' @AMOUNT_QUOTED@
    read -r answer || answer=
    case $answer in
        [yY] | [yY][eE][sS]) ;;
        *) printf 'Nothing was changed.\n'; exit 0 ;;
    esac
fi

# repair   the damaged file   an intact copy   the new name of the damaged file   hash of the intact one   hash of the damaged one
"""


def save_script(report: DamageReport, file: Path) -> None:
    """Write the script for all files that can be repaired. It can be started with a double-click, if its name ends with ".command"."""
    if not report.repairable:
        raise HashtrailError(f"{report.verdict} So there is no script to save.")
    file = file.expanduser()
    save(script_for(report, file.name), file)
    log.info("repair.script_saved", files=len(report.repairable), output=str(file))


def what_next(report: DamageReport) -> str:
    """What to do after the script was run."""
    roots = list(dict.fromkeys(file.location.root_name for file in report.repairable))
    return (
        f"Now scan {', '.join(roots)} again. Look at the new files, and only then delete the old ones with “(damaged)” in their names. If a disk "
        "damages files again and again, don't rely on it anymore."
    )


def script_for(report: DamageReport, name: str) -> bytes:
    """The text of the script. As bytes, because names on Linux don't have to be valid UTF-8."""
    files = report.repairable
    amount = f"{plural(len(files), 'file')} ({format_size(sum(file.size or 0 for file in files))})"
    roots = dict.fromkeys(file.location.root_name for file in files)
    commands = " && ".join(f"hashtrail scan {shlex.quote(root)}" for root in roots)
    texts = {
        "DATE": f"{datetime.now():%Y-%m-%d %H:%M}",
        "NAME": for_comment(name),
        "AMOUNT": amount,
        "AMOUNT_QUOTED": quoted(amount),
        "ID": uuid.uuid4().hex[:12],
        "WHAT_NEXT": quoted(for_comment(f"{what_next(report)} (On the command line: {commands})")),
    }
    lines = [
        f"repair {quoted(str(file.repair.file_on_disk))} \\\n    {quoted(str(file.repair.copy_on_disk))} \\\n"
        f"    {quoted(str(file.repair.kept_as))} \\\n    {file.intact_sha256.hex()} {file.sha256.hex()}\n"
        for file in files
    ]
    return os.fsencode(fill_in(_SCRIPT, texts) + "".join(lines) + "finish\n")
