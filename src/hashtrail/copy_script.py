"""Writing down what has to be copied from a folder before it can go (see analysis/copying.py), as a script for the user.

hashtrail itself writes nothing to the folders of the user. This script does, if the user runs it. It never replaces or
deletes a file: a copy is written under a name that nothing else has, is compared with the file, byte by byte, and only then
gets its own name. So it can also be stopped, and run twice.

What it has in common with other scripts is in shell_scripts.py.
"""

import os
import shlex
import uuid
from datetime import datetime
from pathlib import Path

import structlog

from hashtrail.analysis.copying import CopyPlan
from hashtrail.errors import HashtrailError
from hashtrail.mounted_disks import is_on_network_disk, is_on_system_disk
from hashtrail.shell_scripts import READ_ANSWER, fill_in, for_comment, quoted, save
from hashtrail.units import format_size, plural

log = structlog.get_logger(__name__)

_SCRIPT = r"""#!/bin/sh
# hashtrail copy script
#
# It was made by hashtrail on @DATE@. It is about files that exist only in
#     @FOLDER@
# It copies them to
#     @TARGET@
# so that nothing gets lost if you delete the first folder after that. hashtrail itself never changes anything in your
# folders. This script does, but only if you run it:
#
#     sh @NAME@              asks first, then copies the files
#     sh @NAME@ --check      only says what it would do, and changes nothing
#
# At the end, there is a line for each file: @AMOUNT@. Behind each of them is the place of its copy. No file is
# ever replaced or deleted. Each copy is compared with the file, byte by byte. If you don't want to copy a file, delete its
# line.

set -u

target=@TARGET_QUOTED@

how=copy
case "${1-}" in
    '') ;;
    --check) how=check ;;
    *) printf 'Usage: sh %s [--check]\n' "$0" >&2; exit 2 ;;
esac

copied=0
there_already=0
left_out=0
is_stopped=no
trap 'is_stopped=yes' HUP INT TERM # HUP: somebody closes the window of the Terminal

@READ_ANSWER@
leave_out() { # REASON
    left_out=$((left_out + 1))
    printf 'NOT COPIED. %s\n' "$1"
}

finish() {
    if [ $how = check ]; then
        printf '\n%s would be copied, %s there already, %s not possible. Nothing was changed.\n' "$copied" "$there_already" "$left_out"
        return
    fi
    if [ "$copied" -gt 0 ]; then
        sync # until now, the last copies can be only in the memory of the computer
    fi
    printf '\n%s copied, %s there already, %s not copied.\n' "$copied" "$there_already" "$left_out"
    if [ $((copied + there_already)) -gt 0 ]; then
        printf '%s\n' @WHAT_NEXT@
    fi
}

copy() { # FILE PLACE
    if [ $is_stopped = yes ]; then
        finish
        exit 130
    fi
    printf '%s: ' "$1" # copying big files takes a while
    unfinished="${2%/*}/hashtrail-@ID@.unfinished" # nothing else has this name, only what this script has begun
    if [ -L "$1" ] || [ ! -f "$1" ]; then
        leave_out "It isn't there anymore."
    elif [ -e "$2" ] || [ -L "$2" ]; then
        if [ -L "$2" ] || [ ! -f "$2" ] || [ "$1" -ef "$2" ] || ! cmp -s "$1" "$2"; then
            leave_out "There is something else with this name: $2"
        else
            there_already=$((there_already + 1))
            printf 'there already\n'
        fi
    elif [ $how = check ]; then
        copied=$((copied + 1))
        printf 'would be copied to %s\n' "$2"
    elif ! mkdir -p "${2%/*}"; then
        leave_out "The folder for it can't be created."
    else
        rm -f "$unfinished" # from the last time, if the script was killed
        cp "$1" "$unfinished"
        if [ $is_stopped = yes ]; then
            rm -f "$unfinished"
            leave_out "You have stopped the script."
        elif ! cmp -s "$1" "$unfinished"; then
            rm -f "$unfinished"
            leave_out "The copy isn't the same. Is there enough space, and is the disk all right?"
        else
            touch -r "$1" "$unfinished" # with the same date
            mv -n "$unfinished" "$2"
            if [ -e "$unfinished" ]; then # -n: something else has got this name right now
                rm -f "$unfinished"
                leave_out "There is something else with this name: $2"
            else
                copied=$((copied + 1))
                printf 'copied to %s\n' "$2"
            fi
        fi
    fi
}

if [ ! -d "$target" ]; then
    printf 'This folder is not there. Is its disk connected?\n    %s\n' "$target" >&2
    exit 1
fi
if [ $how = copy ]; then
    printf 'This copies %s to\n    %s\nGo on? [y/N] ' @AMOUNT_QUOTED@ "$target"
    read_answer
    case $answer in
        [yY] | [yY][eE][sS]) ;;
        *) printf 'Nothing was changed.\n'; exit 0 ;;
    esac
fi

# copy   the file   the place of its copy
"""


def save_script(plan: CopyPlan, file: Path) -> None:
    """Write the script for a plan. It can be started with a double-click, if its name ends with ".command"."""
    if not plan.files:
        raise HashtrailError(f"{plan.verdict} So there is no script to save.")
    file = file.expanduser()
    save(script_for(plan, file.name), file)
    log.info("copying.script_saved", folder=plan.folder.label, files=len(plan.files), bytes=plan.total_bytes, output=str(file))


def what_next(plan: CopyPlan) -> str:
    """What to do after the script was run."""
    place, first = plan.target_root or str(plan.target), ""
    if not is_on_system_disk(plan.target) and not is_on_network_disk(plan.target):
        # The system remembers what was written a moment ago, and doesn't read it from the disk.
        first = "If the disk with the copies can be ejected, eject it now, and connect it again: then the next scan reads what is really on it. "
    return f"{first}Now scan {place}, and then check once more whether {plan.folder.label} can be deleted: only then the copies count."


def script_for(plan: CopyPlan, name: str) -> bytes:
    """The text of the script. As bytes, because names on Linux don't have to be valid UTF-8."""
    amount = f"{plural(len(plan.files), 'file')} ({format_size(plan.total_bytes)})"
    commands = (
        f"hashtrail scan {shlex.quote(plan.target_root or str(plan.target))} && hashtrail covered {shlex.quote(plan.folder.label)}"
    )
    texts = {
        "READ_ANSWER": READ_ANSWER,
        "DATE": f"{datetime.now():%Y-%m-%d %H:%M}",
        "FOLDER": for_comment(f"{plan.folder.label}  ({plan.folder.disk_path})"),
        "TARGET": for_comment(str(plan.target)),
        "TARGET_QUOTED": quoted(str(plan.target)),
        "NAME": for_comment(name),
        "AMOUNT": amount,
        "AMOUNT_QUOTED": quoted(amount),
        "ID": uuid.uuid4().hex[:12],
        "WHAT_NEXT": quoted(for_comment(f"{what_next(plan)} (On the command line: {commands})")),
    }
    lines = [f"copy {quoted(str(file.file_on_disk))} {quoted(str(file.copy_on_disk))}\n" for file in plan.files]
    return os.fsencode(fill_in(_SCRIPT, texts) + "".join(lines) + "finish\n")
