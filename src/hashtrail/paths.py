"""Helpers for the paths stored in the catalog.

Paths in the catalog are relative to their root and always separated by "/", on every
operating system. The root folder itself is the empty string "".
"""

import posixpath
import unicodedata
from collections.abc import Iterable

from hashtrail.errors import HashtrailError


def join(folder: str, name: str) -> str:
    """Join a folder path and a name: join("", "a") == "a", join("a", "b") == "a/b"."""
    return f"{folder}/{name}" if folder else name


def split(path: str) -> tuple[str, str]:
    """Split a path into folder and name: split("a/b/c.txt") == ("a/b", "c.txt")."""
    return posixpath.split(path)


def is_within(path: str, folder: str) -> bool:
    """True if `path` is `folder` itself or lies below it. Everything lies within ""."""
    return folder == "" or path == folder or path.startswith(folder + "/")


def put_into(folder: str, path: str) -> str:
    """The path of something after everything was put into `folder`: put_into("a", "b/c") == "a/b/c"."""
    return f"{folder}/{path}" if folder and path else folder or path


def path_inside(folder: str, path: str) -> str | None:
    """The reverse: path_inside("a", "a/b/c") == "b/c". None if `path` isn't in `folder`."""
    if not is_within(path, folder):
        return None
    return path[len(folder) :].lstrip("/") if folder else path


def common_folder(folders: Iterable[str]) -> str:
    """The deepest folder that all of these are in, or are. "" is the root's own folder."""
    return posixpath.commonpath(set(folders))


def location(root_name: str, path: str) -> str:
    """How a file or folder is shown to the user: "pool:Photos/2024/img.jpg".

    The root's top folder is shown as "pool:/".
    """
    return f"{root_name}:{path or '/'}"


def parse_location(text: str) -> tuple[str, str]:
    """The reverse of `location`: "pool:Photos/2024" -> ("pool", "Photos/2024").

    "pool:" and "pool:/" both mean the root's top folder, ("pool", "").
    """
    root_name, colon, path = text.partition(":")
    if not colon or not root_name:
        raise HashtrailError(
            f"Not a location in the catalog: {text!r}. Write it as ROOT:PATH, e.g. pool:Photos/2024."
        )
    return root_name, catalog_name(path.strip("/"))


def comparable(text: str) -> str:
    """For searching: the same text for "Übung", however its umlaut is written, "übung" and "ÜBUNG"."""
    return unicodedata.normalize("NFC", text).casefold()


def catalog_name(name: str) -> str:
    """The form in which a file name (or a whole path) is stored in the catalog.

    - An umlaut like "Ü" can be written as one character or as "U" plus two dots, and
      systems differ in which one they use. The catalog always uses the first (called
      NFC), so a file has the same name whether it is seen on a Mac, over the network or
      over SSH, and can be looked up as it is typed.
    - On Linux, file names are just bytes and need not be valid UTF-8 (names from old
      Windows machines or NAS boxes often aren't). Python keeps such bytes as "surrogate"
      characters, which SQLite can't store; they are replaced with escapes like "\\udce9".

    The result is always the same for the same name, so a file keeps its identity.
    """
    return without_surrogates(unicodedata.normalize("NFC", name))


def without_surrogates(text: str) -> str:
    """The text with escapes for all bytes that aren't valid UTF-8 (see `catalog_name`). Neither SQLite nor a terminal takes them."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return text.encode("utf-8", "backslashreplace").decode("utf-8")
    return text
