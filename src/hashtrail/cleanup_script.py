"""Writing down what could go from a folder (see analysis/cleanup.py) as a script that the user can read, change and run.

hashtrail itself never deletes anything. This script does, if the user runs it, and it relies on nothing that hashtrail has
found out before: right before a file is removed, it is compared with the copy that stays, byte by byte. So the script can
also be run days later, or twice. And if somebody has made a second one that cleans up the other way round, the copies are
gone when it is run, and it leaves everything alone.

By default, the files go to the Trash, so everything can be taken back. Network disks don't have one. For them, the script can
delete files for good. As a share can be connected twice, it gives such a file another name first: if the copy has the new
name then, too, or is gone, they are the same file, and it gets its name back.

The script is for the `sh` of every Mac and Linux (it was tested with bash, dash and zsh). File names are always in single
quotes, where no character has a meaning. Names with line breaks and the like never get into a plan.
"""

import os
import re
import shlex
import uuid
from datetime import datetime
from pathlib import Path

import structlog

from hashtrail.analysis.cleanup import CleanupPlan
from hashtrail.errors import HashtrailError
from hashtrail.units import format_size, plural

log = structlog.get_logger(__name__)

FIRST_LINES = b"#!/bin/sh\n# hashtrail cleanup script"  # to recognise one, because no other file is ever replaced

_SCRIPT = r"""#!/bin/sh
# hashtrail cleanup script
#
# It was made by hashtrail on @DATE@. It is about duplicates in
#     @FOLDER@
# hashtrail itself never deletes anything. This script does, but only if you run it:
#
#     sh @NAME@              asks first, then moves the files to the Trash
#     sh @NAME@ --check      only compares them, and changes nothing
#     sh @NAME@ --delete     asks first, then deletes them for good, e.g. on a network disk, which has no Trash
#
# At the end, there is a line for each file that could go: @AMOUNT@. Behind each of them is the copy that
# stays. Right before a file is removed, it is compared with this copy, byte by byte. If they are different, or if one of
# them isn't there anymore, nothing happens to it. If you want to keep a file, delete its line.

set -u

how=trash
case "${1-}" in
    '') ;;
    --check) how=check ;;
    --delete) how=delete ;;
    *) printf 'Usage: sh %s [--check | --delete]\n' "$0" >&2; exit 2 ;;
esac

removed=0
left_alone=0
is_stopped=no
trap 'is_stopped=yes' INT TERM

leave_alone() { # REASON
    left_alone=$((left_alone + 1))
    printf 'LEFT ALONE. %s\n' "$1"
}

note_removed() { # COPY
    removed=$((removed + 1))
    case $how in
        check) printf 'could go\n' ;;
        trash) printf 'moved to the Trash\n' ;;
        delete) printf 'deleted\n' ;;
    esac
    if [ ! -f "$1" ]; then
        printf '\nSTOPPED. The copy disappeared together with this file, so both were the same file:\n    %s\n' "$1"
        [ $how = trash ] && printf 'Please take the file back out of the Trash.\n'
        exit 1
    fi
}

finish() {
    case $how in
        check) printf '\n%s could go, %s would be left alone. Nothing was changed.\n' "$removed" "$left_alone" ;;
        trash) printf '\n%s moved to the Trash, %s left alone.\n' "$removed" "$left_alone" ;;
        delete) printf '\n%s deleted, %s left alone.\n' "$removed" "$left_alone" ;;
    esac
    if [ $how != check ] && [ "$removed" -gt 0 ]; then
        printf '%s\n' @SCAN_AGAIN@
    fi
}

move_to_trash() { # FILE
    if command -v trash >/dev/null 2>&1; then trash "$1"; else gio trash "$1"; fi
}

delete_for_good() { # FILE COPY
    # First, it gets another name. If the copy has that name then, too, or is gone, both are the same file, reached in two
    # ways. (It can seem to be there under its former name, too: computers remember the names on network disks for a while.)
    if [ -e "$1.hashtrail-delete" ] || ! mv "$1" "$1.hashtrail-delete"; then
        leave_alone "It can't be deleted."
    elif [ ! -e "$2.hashtrail-delete" ] && cmp -s "$1.hashtrail-delete" "$2" && rm -f "$1.hashtrail-delete"; then
        note_removed "$2"
    else
        mv "$1.hashtrail-delete" "$1"
        leave_alone "The copy is different, can't be read, or is the same file: $2"
    fi
}

remove() { # FILE COPY
    if [ $is_stopped = yes ]; then
        finish
        exit 130
    fi
    if [ ! -e "$1" ] && [ -f "$1.hashtrail-delete" ]; then
        mv "$1.hashtrail-delete" "$1" # the script was killed in the middle of this file the last time
    fi
    printf '%s: ' "$1" # comparing big files takes a while
    if [ -L "$1" ] || [ ! -f "$1" ]; then
        leave_alone "It isn't there anymore."
    elif [ -L "$2" ] || [ ! -f "$2" ]; then
        leave_alone "The copy isn't there: $2"
    elif [ "$1" -ef "$2" ]; then
        leave_alone "This is the same file, not a copy: $2"
    elif [ $how = delete ]; then
        delete_for_good "$1" "$2"
    elif ! cmp -s "$1" "$2"; then
        leave_alone "The copy is different, or can't be read: $2"
    elif [ $how = check ]; then
        note_removed "$2"
    else
        move_to_trash "$1"
        if [ -e "$1" ]; then
            leave_alone "It could not be moved to the Trash. Network disks don't have one: for them, there is --delete."
        else
            note_removed "$2"
        fi
    fi
}

if [ $how = trash ] && ! command -v trash >/dev/null 2>&1 && ! command -v gio >/dev/null 2>&1; then
    printf 'There is no command for the Trash on this system. (A Mac has one since macOS 15.)\n' >&2
    printf 'To delete the files for good instead: sh %s --delete\n' "$0" >&2
    exit 1
fi
if [ $how != check ]; then
    if [ $how = trash ]; then
        printf 'This moves %s to the Trash.\n' @AMOUNT_QUOTED@
    else
        printf 'This deletes %s FOR GOOD.\n' @AMOUNT_QUOTED@
    fi
    printf 'Each file is compared with the copy that stays right before. Go on? [y/N] '
    read -r answer || answer=
    case $answer in
        [yY] | [yY][eE][sS]) ;;
        *) printf 'Nothing was changed.\n'; exit 0 ;;
    esac
fi

# remove   what could go   the copy that stays
"""


def save_script(plan: CleanupPlan, file: Path) -> None:
    """Write the script for a plan. It can be started with a double-click, if its name ends with ".command"."""
    if not plan.files:
        raise HashtrailError(f"{plan.verdict} So there is no script to save.")
    file = file.expanduser()
    if file.exists() and not _is_cleanup_script(file):
        raise HashtrailError(f"{file} exists already, and isn't a script of hashtrail, so it isn't replaced.")
    # It only gets its name when it is complete.
    unfinished = file.with_name(f"hashtrail-{uuid.uuid4().hex}.unfinished")
    try:
        unfinished.write_bytes(script_for(plan, file.name))
        unfinished.chmod(0o755)
        unfinished.replace(file)
    except BaseException as error:
        unfinished.unlink(missing_ok=True)
        if isinstance(error, OSError):
            raise HashtrailError(f"The script can't be saved as {file}: {error.strerror}.") from error
        raise
    log.info("cleanup.script_saved", folder=plan.folder.label, files=len(plan.files), bytes=plan.total_bytes, output=str(file))


def script_for(plan: CleanupPlan, name: str) -> bytes:
    """The text of the script. As bytes, because names on Linux don't have to be valid UTF-8."""
    amount = f"{plural(len(plan.files), 'file')} ({format_size(plan.total_bytes)})"
    root = plan.folder.root_name
    scan_again = f"Now scan {root} again, so that hashtrail knows about it. (On the command line: hashtrail scan {shlex.quote(root)})"
    texts = {
        "DATE": f"{datetime.now():%Y-%m-%d %H:%M}",
        "FOLDER": _for_comment(f"{plan.folder.label}  ({plan.folder.disk_path})"),
        "NAME": _for_comment(name),
        "AMOUNT": amount,
        "AMOUNT_QUOTED": _quoted(amount),
        "SCAN_AGAIN": _quoted(_for_comment(scan_again)),
    }
    script = re.sub("@([A-Z_]+)@", lambda match: texts[match[1]], _SCRIPT)
    lines = [f"remove {_quoted(str(file.file_on_disk))} {_quoted(str(file.stays_on_disk))}\n" for file in plan.files]
    return os.fsencode(script + "".join(lines) + "finish\n")


def _quoted(text: str) -> str:
    """In single quotes, nothing has a meaning for the shell, except for a single quote."""
    return "'" + text.replace("'", "'\\''") + "'"


def _for_comment(text: str) -> str:
    """A comment ends with its line. What comes after a line break in a name would be a command."""
    return re.sub(r"[\x00-\x1f\x7f]", "?", text)


def _is_cleanup_script(file: Path) -> bool:
    try:
        with open(file, "rb") as stream:
            return stream.read(len(FIRST_LINES)) == FIRST_LINES
    except OSError:
        return False
