"""Deciding which root (and which part of it) a scanned folder belongs to.

A folder is on this computer, or on another machine reached over SSH; then its host is
"ssh://..." (see catalog/roots.py). A folder only belongs to roots on the same machine.

Two roots never overlap: a file in both of them would count as its own backup.
"""

import os
import posixpath
import shlex
import sqlite3
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path, PurePath

import structlog

from hashtrail.catalog.roots import (
    Root,
    create_root,
    current_host,
    default_root_name,
    describe_known_roots,
    get_root,
    is_remote_host,
    list_roots,
    suggest_root_name,
)
from hashtrail.errors import HashtrailError
from hashtrail.paths import catalog_name, without_surrogates

log = structlog.get_logger(__name__)


class FolderNotFound(HashtrailError):
    """The folder to scan isn't there. `root` is the root whose folder it is, if it was scanned before."""

    def __init__(self, folder: PurePath, root: Root | None):
        super().__init__(
            f"{folder} is not a folder. Is the disk or share connected?",
            f"If it is somewhere else now: hashtrail scan NEW_FOLDER --root {shlex.quote(root.name)} --moved"
            if root is not None
            else "",
        )


@dataclass(frozen=True)
class ScanTarget:
    """What a scan is about: which root, which part of it, and where that is."""

    root: Root
    subtree: str  # the part of the root to scan, relative to its folder; "" = all of it
    folder: PurePath  # the folder to scan, on the root's machine
    # True if the root was somewhere else before. The new place in `root` isn't stored in the
    # catalog yet: it could be the wrong folder (see scanner.py).
    is_relocated: bool = False
    # If the root is extended to a folder that contains its folder so far: where that lies in the new
    # one, e.g. "Photos". Otherwise "".
    former_folder: str = ""


def local_path(text: str) -> Path:
    """The path on this computer meant by `text`, which can start with "~" for the home folder.

    The name of a file can start with "~", too, such as "~$letter.docx" (made by Office).
    """
    if not text:
        raise HashtrailError("The name of the file or folder is empty.")
    path = Path(text)
    if os.path.lexists(path):
        return path
    try:
        return path.expanduser()
    except RuntimeError:  # "~name", but there is no user with this name
        return path


def path_as_on_disk(path: Path) -> Path:
    """The absolute path without symbolic links, and with every name written as it is on the disk.

    Macs don't care about upper and lower case: "photos" also opens the folder "Photos". The
    catalog has to know that it is the same folder, or each file in it would count as its own
    backup. And on Linux, the name on the disk can be written differently than in the catalog
    (see paths.catalog_name). Parts of the path that don't exist stay as they are.
    """
    resolved = path.resolve()
    on_disk = Path(resolved.anchor)
    for name in resolved.parts[1:]:
        on_disk /= _name_on_disk(on_disk, name)
    return on_disk


def _name_on_disk(folder: Path, name: str) -> str:
    try:
        names = os.listdir(folder)
    except OSError:  # it doesn't exist, or it can be opened, but not listed
        return name
    if name in names:
        return name
    is_match = _is_same_name if os.path.lexists(folder / name) else _is_same_in_catalog
    return next((other for other in names if is_match(other, name)), name)


def _is_same_in_catalog(one: str, other: str) -> bool:
    return catalog_name(one) == catalog_name(other)


def _is_same_name(one: str, other: str) -> bool:
    """True if two names (or paths) only differ in upper/lower case, or in how umlauts are written."""
    return _simplified(one) == _simplified(other)


def _simplified(name: str) -> str:
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", name).casefold())


def resolve_scan_target(
    db: sqlite3.Connection,
    folder: PurePath,
    root_name: str | None = None,
    allow_relocation: bool = False,
    host: str | None = None,
) -> ScanTarget:
    """Find out which root `folder` belongs to, creating the root if needed.

    `host` is None for a folder on this computer, or "ssh://..." for a folder on another
    machine; that folder must already be absolute, with symbolic links resolved.

    With a root name:
      - unknown name               -> a new root with that name, at `folder`
      - folder is in the root      -> scan that part of the root
      - folder is somewhere else   -> only with `allow_relocation`: the root has moved
                                      (e.g. a disk mounted elsewhere), or is extended to
                                      a folder that contains it, so scan all of the new
                                      folder (see ScanTarget.is_relocated)
    Without a root name:
      - folder is in a known root  -> scan that part of it
      - otherwise                  -> a new root, named after the folder
    "In a root" includes the root's folder itself.
    """
    if host is None:
        folder = path_as_on_disk(Path(folder))
        host = current_host()

    containing = find_root_containing(db, folder, host)
    known_root = get_root(db, root_name) if root_name is not None else None
    if containing is not None and (root_name is None or known_root == containing):
        return ScanTarget(containing, path_in_root(folder, containing.path), folder)

    if without_surrogates(str(folder)) != str(folder):
        # Below a root, such names are no problem. But the folder of a root has to be found again.
        raise HashtrailError(
            f"{folder} can't be a root, because its path has a name in it that isn't valid UTF-8, as on old disks. Scan a folder "
            "above it, or rename it."
        )
    if known_root is None:
        root = _create_root(db, root_name or default_root_name(folder), folder, host)
        return ScanTarget(root, subtree="", folder=folder)

    if not allow_relocation:
        place = "was imported from manifests" if known_root.is_imported else f"is at {known_root.address}"
        raise HashtrailError(
            f"There already is a root named {known_root.name!r}: it {place}.",
            f"If {folder} is the same folder in a new place (e.g. a disk mounted elsewhere), confirm that with "
            "--moved. Otherwise, choose another name with --root.",
        )
    refuse_overlap(list_roots(db), folder, host, apart_from=known_root)
    former_folder = ""
    if roots_inside([known_root], folder, host):
        path_so_far = known_root.path if is_remote_host(host) else path_as_on_disk(known_root.path)
        former_folder = path_in_root(path_so_far, folder)
    root = replace(known_root, path=Path(folder), host=host)
    return ScanTarget(root, subtree="", folder=folder, is_relocated=True, former_folder=former_folder)


def find_root_containing(db: sqlite3.Connection, folder: PurePath, host: str | None = None) -> Root | None:
    """The root whose folder is `folder` or contains it (the innermost one, if nested).

    Only roots on the same machine count; `host` as for `resolve_scan_target`.
    """
    if host is None:
        folder = path_as_on_disk(Path(folder))
        host = current_host()
    return root_containing(list_roots(db), folder, host)


def root_containing(roots: Iterable[Root], folder: PurePath, host: str | None) -> Root | None:
    """Like `find_root_containing`, for `roots` that were read from the catalog already."""
    containing = [root for root in roots if _on_machine(root, host) and _lies_in(folder, root.path, host)]
    return max(containing, key=lambda root: len(root.path.parts), default=None)


def resolve_location(db: sqlite3.Connection, text: str) -> tuple[Root, str]:
    """The root and path meant by `text`: ROOT:PATH, or just a path on this computer.

    "pool:Photos/2019" and "/Volumes/pool/Photos/2019" mean the same, if the root "pool"
    is at /Volumes/pool. The file or folder doesn't have to exist anymore. Just "pool" is
    all of this root, unless it is also the path of something in a root.
    """
    root_name, colon, path = text.partition(":")
    root = get_root(db, root_name) if colon else None
    if root is not None:
        return root, _tidy_path(path)

    folder = path_as_on_disk(local_path(text))
    root = find_root_containing(db, folder)
    if root is not None:
        return root, path_in_root(folder, root.path)
    root = get_root(db, text)
    if root is not None:
        return root, ""
    if colon and "/" not in root_name:
        raise HashtrailError(f"There is no root named {root_name!r}. {describe_known_roots(db, root_name)}")
    raise HashtrailError(f"{text} is not in any scanned folder. {describe_known_roots(db)}")


def folder_outside(db: sqlite3.Connection, text: str) -> Path | None:
    """The folder on this computer that is meant by `text`, if it isn't in the catalog. Else None: `resolve_location` knows it."""
    root_name, colon, _ = text.partition(":")
    if get_root(db, text) is not None or (colon and get_root(db, root_name) is not None):
        return None
    folder = path_as_on_disk(local_path(text))
    return folder if folder.is_dir() and find_root_containing(db, folder) is None else None


def _tidy_path(path: str) -> str:
    """The path of a file or folder in a root, without needless parts: "/a//b/./c/" is "a/b/c"."""
    path = posixpath.normpath(path.strip("/") or ".")
    if path.split("/")[0] == "..":
        raise HashtrailError(f"{path} leads out of the root's folder.")
    return "" if path == "." else catalog_name(path)


def address_to_scan(db: sqlite3.Connection, text: str) -> str:
    """The folder (or ssh:// address) meant by `text`: a folder, a root's name, or ROOT:PATH."""
    if is_remote_host(text) or os.path.isdir(local_path(text)):
        return text
    root_name, _, path = text.partition(":")
    root = get_root(db, root_name)
    if root is None:
        return text  # scanning it explains what is wrong
    if root.is_imported:
        raise HashtrailError(
            f"Root {root.name!r} was imported from manifests.",
            f"To scan the folder it stands for, use: hashtrail scan FOLDER --root {shlex.quote(root.name)} --moved",
        )
    path = _tidy_path(path)
    return f"{root.address.rstrip('/')}/{path}" if path else root.address


def _on_machine(root: Root, host: str | None) -> bool:
    """Whether a root lies on the machine `host` (None: this computer).

    Roots over SSH must have the same "ssh://..." host. Any other scanned root counts as
    being on this computer: a laptop's own host name changes from network to network.
    Imported roots are nowhere.
    """
    if root.is_imported:
        return False
    return root.host == host if is_remote_host(host) else not root.is_remote


def _lies_in(folder: PurePath, other: PurePath, host: str | None) -> bool:
    """True if `folder` is the folder `other`, or lies below it."""
    if folder.is_relative_to(other):
        return True
    # On this computer, they can be the same folder although they are written differently
    # (see path_as_on_disk), e.g. if the root's folder was renamed from "photos" to "Photos".
    start = Path(*folder.parts[: len(other.parts)])
    if is_remote_host(host) or not _is_same_name(str(start), str(other)):
        return False
    try:
        return os.path.samefile(start, other)
    except OSError:  # one of them doesn't exist
        return False


def path_in_root(folder: PurePath, root_folder: PurePath) -> str:
    """Catalog path of `folder` inside the root's folder: "" for the root folder itself."""
    return catalog_name("/".join(folder.parts[len(root_folder.parts) :]))


def _create_root(db: sqlite3.Connection, name: str, folder: PurePath, host: str) -> Root:
    existing = get_root(db, name)
    if existing is not None:  # only possible for a name taken from the folder
        free_name = suggest_root_name(folder, [root.name for root in list_roots(db)], host)
        raise HashtrailError(
            f"There already is a root named {name!r}, at {existing.address}.",
            f"Give this one another name, e.g.: --root {shlex.quote(free_name)}\n"
            f"Or, if it is the same folder in a new place: --root {shlex.quote(name)} --moved",
        )
    refuse_overlap(list_roots(db), folder, host)
    root = create_root(db, name, Path(folder), host)
    log.info("root.created", root=root.name, folder=str(folder), host=host)
    return root


def roots_inside(roots: Iterable[Root], folder: PurePath, host: str | None) -> list[Root]:
    """Those of `roots` that lie in `folder`, on the machine `host` (None: this computer)."""
    return [root for root in roots if _on_machine(root, host) and _lies_in(root.path, folder, host)]


def refuse_overlap(
    roots: Iterable[Root], folder: PurePath, host: str | None, apart_from: Root | None = None
) -> None:
    """Raise an error if `folder` can't become a root, because it lies in one of `roots`, or contains one."""
    others = [root for root in roots if root != apart_from]
    outer = root_containing(others, folder, host)
    if outer is not None:
        raise HashtrailError(
            f"{folder} is already part of root {outer.name!r} ({outer.address}). A file can't be in two "
            "roots, because it would count as its own backup.",
            "Scan it without --root to update that part.",
        )
    inside = roots_inside(others, folder, host)
    if not inside:
        return
    inner = inside[0]
    problem = (
        f"{folder} contains root {inner.name!r} ({inner.address}). A file can't be in two roots, because it "
        "would count as its own backup."
    )
    if len(inside) == 1 and apart_from is None:
        address = f"{host}{folder.as_posix()}" if is_remote_host(host) else str(folder)
        raise HashtrailError(
            problem,
            f"To extend {inner.name!r} to the bigger folder: hashtrail scan {shlex.quote(address)} "
            f"--root {shlex.quote(inner.name)} --moved",
        )
    raise HashtrailError(
        f"{problem} To scan the bigger folder instead, first remove {inner.name!r} from the catalog.",
        f"The command for that: hashtrail forget {shlex.quote(inner.name)}",
    )
