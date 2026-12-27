"""What the scripts that hashtrail writes have in common: cleanup_script.py and copy_script.py.

hashtrail itself changes nothing in the folders of the user. For what they want to do there, it writes a script that they
read, change and run themselves.

The scripts are for the `sh` of every Mac and Linux (they were tested with bash, dash and zsh). File names are always in
single quotes, where no character has a meaning. Names with line breaks and the like never get into a script.
"""

import re
import uuid
from pathlib import Path

from hashtrail.errors import HashtrailError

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
