"""Writing down what could go from a folder (see analysis/cleanup.py) as a script that the user can read, change and run.

hashtrail itself never deletes anything. This script does, if the user runs it, and it relies on nothing that hashtrail has
found out before: right before a file is removed, it is compared with the copy that stays, byte by byte. So the script can
also be run days later, or twice. And if somebody has made a second one that cleans up the other way round, the copies are
gone when it is run, and it leaves everything alone.

By default, the files go to the Trash, so everything can be taken back. Most network disks don't have one. The script notices that
at the first file, and asks what to do. (It isn't enough to name an option: after a double-click, nobody can add one.) It only
deletes files for good if the user has typed "delete", or has started it with --delete. As a share can be connected twice, it
gives such a file another name first: if the copy has the new name then, too, or is gone, they are the same file, and it gets
its name back.

What it has in common with other scripts is in shell_scripts.py.
"""

import os
import shlex
from datetime import datetime
from pathlib import Path

import structlog

from hashtrail.analysis.cleanup import CleanupPlan
from hashtrail.errors import HashtrailError
from hashtrail.shell_scripts import READ_ANSWER, fill_in, for_comment, quoted, save
from hashtrail.units import format_size, plural

log = structlog.get_logger(__name__)

_SCRIPT = r"""#!/bin/sh
# hashtrail cleanup script
#
# It was made by hashtrail on @DATE@. It is about duplicates in
#     @FOLDER@
# hashtrail itself never deletes anything. This script does, but only if you run it:
#
#     sh @NAME@              asks first, then moves the files to the Trash. (If the disk has none, it asks what to do.)
#     sh @NAME@ --check      only compares them, and changes nothing
#     sh @NAME@ --delete     asks first, then deletes them for good, e.g. on a network disk without a Trash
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
trap 'is_stopped=yes' HUP INT TERM # HUP: somebody closes the window of the Terminal

@READ_ANSWER@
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
    # (What counts is whether it has the new name: mv can be stopped right after it has done its work.)
    if [ -e "$1.hashtrail-delete" ] || { ! mv "$1" "$1.hashtrail-delete" && [ ! -e "$1.hashtrail-delete" ]; }; then
        leave_alone "It can't be deleted."
    elif [ ! -e "$2.hashtrail-delete" ] && cmp -s "$1.hashtrail-delete" "$2" && rm -f "$1.hashtrail-delete"; then
        note_removed "$2"
    else
        mv "$1.hashtrail-delete" "$1"
        leave_alone "The copy is different, can't be read, or is the same file: $2"
    fi
}

ask_without_trash() { # FILE COPY
    # Only as long as nothing could be moved to the Trash. Else, the disk has one, and the reason is this file, e.g. a locked one.
    printf 'It could not be moved to the Trash.\n\n'
    printf 'Many network disks have no Trash. What should happen to this file, and to all that come after it?\n'
    printf '    delete   delete them FOR GOOD. Each is still compared with its copy right before.\n'
    printf '    skip     leave this one alone, and try to move the next one to the Trash\n'
    printf '    Enter    stop\n'
    printf 'Please type a word, or only press Enter: '
    read_answer
    printf '\n'
    case $answer in
        delete)
            how=delete
            printf '%s: ' "$1"
            delete_for_good "$1" "$2"
            ;;
        skip)
            printf '%s: ' "$1"
            leave_alone "It could not be moved to the Trash."
            ;;
        *)
            printf 'Nothing was changed.\n'
            exit 1
            ;;
    esac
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
        if [ ! -e "$1" ]; then
            note_removed "$2"
        elif [ "$removed" -gt 0 ] || [ $is_stopped = yes ]; then
            leave_alone "It could not be moved to the Trash."
        else
            ask_without_trash "$1" "$2"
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
    read_answer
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
    save(script_for(plan, file.name), file)
    log.info("cleanup.script_saved", folder=plan.folder.label, files=len(plan.files), bytes=plan.total_bytes, output=str(file))


def script_for(plan: CleanupPlan, name: str) -> bytes:
    """The text of the script. As bytes, because names on Linux don't have to be valid UTF-8."""
    amount = f"{plural(len(plan.files), 'file')} ({format_size(plan.total_bytes)})"
    root = plan.folder.root_name
    scan_again = f"Now scan {root} again, so that hashtrail knows about it. (On the command line: hashtrail scan {shlex.quote(root)})"
    texts = {
        "READ_ANSWER": READ_ANSWER,
        "DATE": f"{datetime.now():%Y-%m-%d %H:%M}",
        "FOLDER": for_comment(f"{plan.folder.label}  ({plan.folder.disk_path})"),
        "NAME": for_comment(name),
        "AMOUNT": amount,
        "AMOUNT_QUOTED": quoted(amount),
        "SCAN_AGAIN": quoted(for_comment(scan_again)),
    }
    script = fill_in(_SCRIPT, texts)
    lines = [f"remove {quoted(str(file.file_on_disk))} {quoted(str(file.stays_on_disk))}\n" for file in plan.files]
    return os.fsencode(script + "".join(lines) + "finish\n")
