"""Writing down how a folder can be rebuilt (see analysis/rebuilding.py), as a script for the user.

hashtrail itself writes nothing to the folders of the user. This script does, if the user runs it. It never replaces or deletes a
file. A new file is written under a name that nothing else has, and only gets its own name if it has the hash that the lost one
had. So the script can also be stopped, and run twice.

What it has in common with other scripts is in shell_scripts.py.
"""

import os
import shlex
import uuid
from datetime import datetime, timezone
from pathlib import Path

import structlog

from hashtrail.analysis.rebuilding import FileToRebuild, RebuildPlan
from hashtrail.errors import HashtrailError
from hashtrail.shell_scripts import HASH_OF, READ_ANSWER, fill_in, for_comment, quoted, save
from hashtrail.timestamps import format_local
from hashtrail.units import format_size, plural

log = structlog.get_logger(__name__)

_SCRIPT = r"""#!/bin/sh
# hashtrail rebuild script
#
# It was made by hashtrail on @DATE@. It rebuilds the folder
#     @FOLDER@
# as it was on @STATE@, from copies of its files that are still somewhere. The new files go to
#     @TARGET@
# hashtrail itself never changes anything in your folders. This script does, but only if you run it:
#
#     sh @NAME@              asks first, then copies the files
#     sh @NAME@ --check      only looks at the copies, and changes nothing
#
# At the end, there are lines for each file: @AMOUNT@. First a copy that is still there, then the place of the
# new file, its SHA-256 hash, and its former date. No file is ever replaced or deleted. A new file only stays if its hash is
# right. If you don't want to have a file back, delete its lines.

set -u

target=@TARGET_QUOTED@

how=copy
case "${1-}" in
    '') ;;
    --check) how=check ;;
    *) printf 'Usage: sh %s [--check]\n' "$0" >&2; exit 2 ;;
esac

rebuilt=0
there_already=0
left_out=0
is_stopped=no
trap 'is_stopped=yes' HUP INT TERM # HUP: somebody closes the window of the Terminal

@READ_ANSWER@
leave_out() { # REASON
    left_out=$((left_out + 1))
    printf 'NOT REBUILT. %s\n' "$1"
}

finish() {
    if [ $how = check ]; then
        printf '\n%s could be rebuilt, %s there already, %s not possible. Nothing was changed.\n' "$rebuilt" "$there_already" "$left_out"
        return
    fi
    if [ "$rebuilt" -gt 0 ]; then
        sync # until now, the last files can be only in the memory of the computer
    fi
    printf '\n%s rebuilt, %s there already, %s not possible.\n' "$rebuilt" "$there_already" "$left_out"
    if [ $((rebuilt + there_already)) -gt 0 ]; then
        printf '%s\n' @WHAT_NEXT@
    fi
}

@HASH_OF@
rebuild() { # COPY NEW_FILE HASH DATE
    if [ $is_stopped = yes ]; then
        finish
        exit 130
    fi
    printf '%s: ' "$2" # copying big files takes a while
    unfinished="${2%/*}/hashtrail-@ID@.unfinished" # nothing else has this name, only what this script has begun
    if [ -e "$2" ] || [ -L "$2" ]; then
        if [ -L "$2" ] || [ ! -f "$2" ] || [ "$(hash_of "$2")" != "$3" ]; then
            leave_out "There is something else with this name."
        else
            there_already=$((there_already + 1))
            printf 'there already\n'
        fi
    elif [ -L "$1" ] || [ ! -f "$1" ]; then
        leave_out "The copy isn't there anymore: $1"
    elif [ $how = check ]; then
        if [ "$(hash_of "$1")" = "$3" ]; then
            rebuilt=$((rebuilt + 1))
            printf 'could be rebuilt from %s\n' "$1"
        else
            leave_out "This copy has another content by now, or can't be read: $1"
        fi
    elif ! mkdir -p "${2%/*}"; then
        leave_out "The folder for it can't be created."
    else
        rm -f "$unfinished" # from the last time, if the script was killed
        cp "$1" "$unfinished"
        if [ $is_stopped = yes ]; then
            rm -f "$unfinished"
            leave_out "You have stopped the script."
        elif [ "$(hash_of "$unfinished")" != "$3" ]; then
            rm -f "$unfinished"
            leave_out "The content isn't right. Is there enough space, and is this copy all right? $1"
        else
            if [ -n "$4" ]; then TZ=UTC0 touch -t "$4" "$unfinished"; else touch -r "$1" "$unfinished"; fi
            mv -n "$unfinished" "$2"
            if [ -e "$unfinished" ]; then # -n: something else has got this name right now
                rm -f "$unfinished"
                leave_out "There is something else with this name."
            else
                rebuilt=$((rebuilt + 1))
                printf 'rebuilt\n'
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

# rebuild   a copy   the new file   its hash   its date (year, month, day, hour, minute, second in UTC)
"""


def save_script(plan: RebuildPlan, file: Path) -> None:
    """Write the script for a plan. It can be started with a double-click, if its name ends with ".command"."""
    if not plan.files:
        raise HashtrailError(f"{plan.verdict} So there is no script to save.")
    file = file.expanduser()
    save(script_for(plan, file.name), file)
    log.info("rebuilding.script_saved", folder=plan.folder.label, files=len(plan.files), bytes=plan.total_bytes, output=str(file))


def what_next(plan: RebuildPlan) -> str:
    """What to do after the script was run."""
    return f"Now scan {plan.target_root or plan.target}, so that hashtrail knows about the new files."


def script_for(plan: RebuildPlan, name: str) -> bytes:
    """The text of the script. As bytes, because names on Linux don't have to be valid UTF-8."""
    amount = f"{plural(len(plan.files), 'file')} ({format_size(plan.total_bytes)})"
    command = f"hashtrail scan {shlex.quote(plan.target_root or str(plan.target))}"
    texts = {
        "READ_ANSWER": READ_ANSWER,
        "DATE": f"{datetime.now():%Y-%m-%d %H:%M}",
        "FOLDER": for_comment(f"{plan.folder.label}  ({plan.folder.disk_path})"),
        "STATE": format_local(plan.state.started_at),
        "TARGET": for_comment(str(plan.target)),
        "TARGET_QUOTED": quoted(str(plan.target)),
        "NAME": for_comment(name),
        "AMOUNT": amount,
        "AMOUNT_QUOTED": quoted(amount),
        "HASH_OF": HASH_OF,
        "ID": uuid.uuid4().hex[:12],
        "WHAT_NEXT": quoted(for_comment(f"{what_next(plan)} (On the command line: {command})")),
    }
    lines = [
        f"rebuild {quoted(str(file.copy_on_disk))} \\\n    {quoted(str(file.new_file))} \\\n    {file.sha256.hex()} '{_date_for_touch(file)}'\n"
        for file in plan.files
    ]
    return os.fsencode(fill_in(_SCRIPT, texts) + "".join(lines) + "finish\n")


def _date_for_touch(file: FileToRebuild) -> str:
    """As `touch -t` wants it. "" if it is unknown, or if `touch` can't write it: then the file gets the date of its copy."""
    if file.mtime_ns is None or not 0 <= file.mtime_ns < 4_102_444_800 * 10**9:  # until 2100
        return ""
    return f"{datetime.fromtimestamp(file.mtime_ns // 10**9, timezone.utc):%Y%m%d%H%M.%S}"
