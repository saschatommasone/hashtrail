"""What the scripts that hashtrail writes have in common: cleanup_script.py, copy_script.py, rebuild_script.py and repair_script.py.

hashtrail itself changes nothing in the folders of the user. For what they want to do there, it writes a script that they
read, change and run themselves.

The scripts are for the `sh` of every Mac and Linux (they were tested with bash, dash and zsh). File names are always in
single quotes, where no character has a meaning. Names with line breaks and the like never get into a script.
"""

import os
import re
import shutil
import uuid
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

from hashtrail.errors import HashtrailError
from hashtrail.units import format_size

# For scripts that need to know whether a file is intact.
HASH_OF = r"""hash_of() { # FILE
    # From the input, because these programs write odd names in an odd way.
    if command -v sha256sum >/dev/null 2>&1; then sha256sum <"$1"; else shasum -a 256 <"$1"; fi 2>/dev/null | cut -c 1-64
}

if ! command -v sha256sum >/dev/null 2>&1 && ! command -v shasum >/dev/null 2>&1; then
    printf 'This system has neither sha256sum nor shasum, so it is not possible to tell which file is intact.\n' >&2
    exit 1
fi
"""

# For the answer to a question. Everywhere else, Ctrl-C only sets `is_stopped`, so that no file is left half done. While the
# script waits for an answer, nothing is half done, so it ends at once. (Else, the sh of a Mac would first wait for Enter.)
READ_ANSWER = r"""read_answer() {
    trap - HUP INT TERM
    answer=
    [ $is_stopped = yes ] || read -r answer || answer=
    trap 'is_stopped=yes' HUP INT TERM
}
"""

# For scripts that give a file another name. If it can't get its old one back, nobody must think that it is gone.
SAY_OTHER_NAME = r"""say_other_name() { # OTHER_NAME_OF_FILE
    if [ -e "$1" ]; then
        printf 'The old file still exists, but is now called:\n    %s\n' "$1"
        printf 'Run this script again, and it gets its old name back, unless something else has that name by then.\n'
    fi
}
"""

_CONTROL_CHARACTER = re.compile(r"[\x00-\x1f\x7f]")


def fits_into_script(path: Path) -> bool:
    """False if there is a line break or the like in it."""
    return _CONTROL_CHARACTER.search(str(path)) is None


def quoted(text: str) -> str:
    """In single quotes, nothing has a meaning for the shell, except for a single quote."""
    return "'" + text.replace("'", "'\\''") + "'"


def for_comment(text: str) -> str:
    """A comment ends with its line. What comes after a line break in a name would be a command."""
    return _CONTROL_CHARACTER.sub("?", text)


def fill_in(template: str, texts: dict[str, str]) -> str:
    """Replace each @NAME@ in the template. The new texts can have an @ in them, too."""
    return re.sub("@([A-Z_]+)@", lambda match: texts[match[1]], template)


def make_script(template: str, name: str, amount: str, texts: dict[str, str], commands: Iterable[str]) -> bytes:
    """The whole script: the template with these texts, and with those that all scripts have. Then one command for each file.

    `name` is what the file of the script is called, `amount` says how much it is about. As bytes, because names on Linux
    don't have to be valid UTF-8.
    """
    common_texts = {
        "READ_ANSWER": READ_ANSWER,
        "SAY_OTHER_NAME": SAY_OTHER_NAME,
        "HASH_OF": HASH_OF,
        "DATE": f"{datetime.now():%Y-%m-%d %H:%M}",
        "NAME": for_comment(name),
        "AMOUNT": amount,
        "AMOUNT_QUOTED": quoted(amount),
        "ID": uuid.uuid4().hex[:12],
    }
    return os.fsencode(fill_in(template, common_texts | texts) + "".join(commands) + "finish\n")


def refuse_unusable_target(target: Path) -> None:
    """For a script that puts new files into this folder."""
    if not target.is_dir():
        raise HashtrailError(f"{target} is not a folder. Is its disk connected?")
    if not fits_into_script(target):
        raise HashtrailError(f"There is a line break or the like in the name of {str(target)!r}. Please choose another folder.")


def refuse_if_too_full(target: Path, needed_bytes: int) -> None:
    """The same, once it is known how big the files are."""
    free = shutil.disk_usage(target).free
    if free < needed_bytes:
        raise HashtrailError(f"There isn't enough space in {target}: {format_size(needed_bytes)} are needed, and {format_size(free)} are free.")


def save(script: bytes, file: Path) -> None:
    """Write a script to a file, so that it can be started with a double-click if its name ends with ".command".

    Only a script of the same kind is replaced (its first two lines tell), and never any other file. It only gets its name
    when it is complete.
    """
    first_lines = b"\n".join(script.split(b"\n", 2)[:2])
    if file.exists() and not _begins_with(file, first_lines):
        raise HashtrailError(f"{file} exists already, and isn't such a script of hashtrail, so it isn't replaced.")
    unfinished = file.with_name(f"hashtrail-{uuid.uuid4().hex}.unfinished")
    try:
        unfinished.write_bytes(script)
        unfinished.chmod(0o755)
        unfinished.replace(file)
    except BaseException as error:
        unfinished.unlink(missing_ok=True)
        if isinstance(error, OSError):
            raise HashtrailError(f"The script can't be saved as {file}: {error.strerror}.") from error
        raise


def _begins_with(file: Path, beginning: bytes) -> bool:
    try:
        with open(file, "rb") as stream:
            return stream.read(len(beginning)) == beginning
    except OSError:
        return False
