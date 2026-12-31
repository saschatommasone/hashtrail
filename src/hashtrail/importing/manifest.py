"""Importing manifests written by `sha256sum` or by the earlier hashing script.

Two layouts are understood:

1. Plain `sha256sum` output, one line per file: "<64 hex digits>  <path>"
   ("<hash> *<path>" from binary mode works too).
2. The same lines after a short header, as the earlier script wrote them:

        Fri Jan 30 10:00:00 GMT 2026
        *** Photos ***
        + files: 1234
        + directories: 56
        + size: 500G
                                         <- an empty line
       5ddbce46...  /share/Photos/2019/img.jpg

The date in the header becomes the date of the import; without one, the manifest file's
modification time is used. Manifests contain no sizes or modification times, so
imported files have none either. The size of a content is filled in as soon as a scan
finds a file with the same content. A missing modification time also marks a file that was
never seen on a disk: it says what once existed, so it isn't counted as a backup copy.

Each manifest becomes one scan of the part of the root it covers: the share named in its
header, or else the deepest folder that contains all of its files. So several shares can be
imported into one root, and a newer manifest of the same share records what changed.
"""

import itertools
import posixpath
import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

import structlog

from hashtrail.catalog.lock import catalog_lock
from hashtrail.catalog.roots import Root, create_root, forget_root, get_root
from hashtrail.catalog.scans import COMPLETE, latest_scan_start, list_scans
from hashtrail.errors import HashtrailError
from hashtrail.paths import catalog_name, split, without_surrogates
from hashtrail.scan.excludes import ExcludeRules, rules_for_root
from hashtrail.scan.hashing import EMPTY_FILE_SHA256
from hashtrail.scan.listing import FolderListing, ObservedFile
from hashtrail.scan.recorder import ProgressCallback, record_snapshot
from hashtrail.scan.results import ScanResult
from hashtrail.steps import StopCheck
from hashtrail.timestamps import format_local, to_utc_text
from hashtrail.units import plural

log = structlog.get_logger(__name__)

# "<hash>  <path>" or "<hash> *<path>". A backslash at the start of the line means the path
# contains escapes ("\\" for a backslash, "\n" for a line break), as sha256sum writes them.
_HASH_LINE = re.compile(r"(?P<escaped>\\?)(?P<sha256>[0-9a-fA-F]{64}) [ *](?P<path>.+)")
_BROKEN_HASH_LINE = re.compile(r"\\?[0-9a-fA-F]{64}\b.*")  # begins like one, but has another layout
_TITLE_LINE = re.compile(r"\*\*\*\s*(?P<title>.*?)\s*\*\*\*")
_FILE_COUNT_LINE = re.compile(r"\+\s*files:\s*(?P<count>\d+)")


# The names that the `date` command writes. (Python's own functions for dates expect them in the language
# of the system: in the window, a German Mac would only understand "Dez".)
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

_LINES_TO_JUDGE_BY = 1000  # to find out whether a manifest was written on Windows


@dataclass
class ManifestHeader:
    """What the lines before the first file say."""

    is_empty: bool = True  # the manifest begins with the first file right away
    created_at: str | None = None  # catalog time text; None if there is no date
    title: str | None = None  # e.g. the share name from "*** Photos ***"
    declared_file_count: int | None = None  # from "+ files: N"


@dataclass
class Manifest:
    """One list of hashes, as it was read."""

    source: Path
    created_at: str  # catalog time text: from the header, else the file's modification time
    header: ManifestHeader
    files: dict[str, bytes] = field(default_factory=dict)  # path as written -> sha256
    malformed_lines: list[int] = field(default_factory=list)  # line numbers


def read_manifest(path: Path) -> Manifest:
    """Read a manifest file (see the module description for the layouts)."""
    header_lines: list[str] = []
    files: dict[str, bytes] = {}
    malformed_lines: list[int] = []
    for line_number, line in _numbered_lines(path):
        match = _HASH_LINE.fullmatch(line)
        if match:
            file_path = _unescape(match["path"]) if match["escaped"] else match["path"]
            files[file_path] = bytes.fromhex(match["sha256"])
        elif not files and not _BROKEN_HASH_LINE.fullmatch(line):
            header_lines.append(line)  # everything before the first file is the header
        elif line.strip():
            malformed_lines.append(line_number)
    header = _parse_header(header_lines)
    return Manifest(path, header.created_at or _modification_time(path), header, files, malformed_lines)


def manifest_date(path: Path) -> str:
    """When a manifest was made, reading only its header (to sort manifests cheaply)."""
    header_lines = []
    for _, line in _numbered_lines(path):
        if _HASH_LINE.fullmatch(line):
            break
        header_lines.append(line)
    return _parse_header(header_lines).created_at or _modification_time(path)


def manifest_listings(manifest: Manifest, prefix: str, excludes: ExcludeRules) -> tuple[str, list[FolderListing]]:
    """Turn the manifest's paths into folder listings relative to the root.

    `prefix` is the part of the paths that corresponds to the root's folder: with the
    prefix "/share", "/share/Photos/2019/a.jpg" becomes "Photos/2019/a.jpg". A path outside
    the prefix is an error: importing only part of a manifest would wrongly mark the
    other files as removed.
    Returns the part of the root that the manifest covers, and the listings.
    """
    files_by_folder: dict[str, list[ObservedFile]] = defaultdict(list)
    for written_path, sha256 in manifest.files.items():
        relative_path = _relative_to_prefix(written_path, prefix)
        if relative_path is None:
            raise HashtrailError(
                f"{manifest.source}: {written_path!r} is not inside {prefix!r}.", "Check --prefix."
            )
        if excludes.matches_any_part(relative_path):
            continue
        folder, name = split(catalog_name(relative_path))
        files_by_folder[folder].append(
            ObservedFile(
                name=name,
                size=0 if sha256 == EMPTY_FILE_SHA256 else None,  # an empty file's size is known
                mtime_ns=None,
                inode=None,
                sha256=sha256,
            )
        )

    if not files_by_folder:
        raise HashtrailError(f"{manifest.source}: there are no files to import.")
    covered_part = _covered_part(posixpath.commonpath(list(files_by_folder)), prefix, manifest.header.title)
    listings = [FolderListing(folder, files) for folder, files in sorted(files_by_folder.items())]
    return covered_part, listings


def import_manifests(
    db: sqlite3.Connection,
    root_name: str,
    manifest_paths: Sequence[Path],
    prefix: str | None = None,
    *,
    also_exclude: Sequence[str] = (),
    use_default_excludes: bool | None = None,
    allow_mass_removal: bool = False,
    on_progress: ProgressCallback | None = None,
    should_stop: StopCheck | None = None,
) -> list[ScanResult]:
    """Import manifests into a root, oldest first. Each one becomes an import scan.

    `prefix` is the folder in the manifests' paths that corresponds to the root (see
    `manifest_listings`). It is needed for a new root; for an existing root it defaults
    to the folder the root was created with.
    `also_exclude` and `use_default_excludes` are as in `scan_address`, and the other
    options as in `record_snapshot`.

    An import that stopped in the middle can simply be repeated with the same manifests:
    those that were imported already are left out.
    """
    with catalog_lock(db):
        root = get_root(db, root_name)
        is_new_root = root is None
        if is_new_root:
            if prefix is None:
                raise HashtrailError(
                    "For a new root, say which folder in the manifests' paths is the root's folder.",
                    "Use --prefix for that, e.g. --prefix /share",
                )
            root = create_root(db, root_name, Path(prefix), host=None)
            log.info("root.created", root=root.name, folder=prefix)
        if prefix is None:
            prefix = str(root.path)
        excludes = rules_for_root(db, root, also_exclude, use_default_excludes)

        results = []
        left_out = []  # names of manifests that were imported before
        try:
            for path in sorted(manifest_paths, key=manifest_date):
                if not _is_older_than_root(db, root, path):
                    results.append(
                        _import_manifest(
                            db,
                            root,
                            read_manifest(path),
                            prefix,
                            excludes,
                            allow_mass_removal=allow_mass_removal,
                            on_progress=on_progress,
                            should_stop=should_stop,
                        )
                    )
                elif _was_imported(db, root, path):
                    left_out.append(path.name)
                else:
                    raise _older_than_root_error(db, root, path)
        except BaseException:
            if is_new_root and latest_scan_start(db, root.id) is None:
                # Nothing got into the new root, e.g. because of a wrong prefix. It would remember that prefix.
                forget_root(db, root)
            raise
        if not results:
            raise HashtrailError(f"All of these lists were imported into {root.name!r} before.")
        if left_out:
            note = f"Left out, because they were imported before: {', '.join(left_out)}."
            results[0] = replace(results[0], notes=(*results[0].notes, note))
        return results


# --- helpers -------------------------------------------------------------------------------


def _import_manifest(db: sqlite3.Connection, root: Root, manifest: Manifest, prefix: str, excludes: ExcludeRules, **options: Any) -> ScanResult:
    """Import one manifest. The `options` are those of `record_snapshot`."""
    covered_part, listings = manifest_listings(manifest, prefix, excludes)
    result = record_snapshot(
        db,
        root,
        covered_part,
        listings,
        kind="import",
        source=str(manifest.source),
        started_at=manifest.created_at,
        excludes=excludes,
        **options,
    )
    skipped_count = len(manifest.files) - result.stats.files_seen
    return replace(result, notes=tuple(_describe_oddities(manifest, skipped_count)))


def _numbered_lines(path: Path) -> Iterator[tuple[int, str]]:
    """(line number, line without line ending) for every line of a text file."""
    # surrogateescape keeps paths that aren't valid UTF-8 instead of failing on them.
    with open(path, encoding="utf-8", errors="surrogateescape", newline="\n") as stream:
        is_from_windows = _is_from_windows(itertools.islice(stream, _LINES_TO_JUDGE_BY))
        stream.seek(0)
        for line_number, line in enumerate(stream, start=1):
            if line_number == 1:
                line = line.removeprefix("\ufeff")  # an invisible mark that some Windows programs begin files with
            line = line.removesuffix("\n")
            yield line_number, line.removesuffix("\r") if is_from_windows else line


def _is_from_windows(lines: Iterable[str]) -> bool:
    """True if every line ends with "\\r\\n".

    Otherwise, a "\\r" belongs to a file's name: Macs keep the icon of a folder in a file named
    "Icon\\r". (A list of nothing else looks as if it was from Windows, too.)
    """
    lines = [line for line in lines if line.endswith("\n")]  # the last one may have no line ending
    return all(line.endswith("\r\n") for line in lines) and not all(line.endswith("Icon\r\n") for line in lines)


def _parse_header(lines: list[str]) -> ManifestHeader:
    header = ManifestHeader(is_empty=not any(line.strip() for line in lines))
    for line in lines:
        text = line.strip()
        if title_match := _TITLE_LINE.fullmatch(text):
            header.title = title_match["title"]
        elif count_match := _FILE_COUNT_LINE.fullmatch(text):
            header.declared_file_count = int(count_match["count"])
        elif header.created_at is None and text:
            header.created_at = _parse_date_line(text)
    return header


def _parse_date_line(text: str) -> str | None:
    """Parse the output of the `date` command, e.g. "Fri Jan 30 10:00:00 GMT 2026".

    Time zone names can be ambiguous ("CST" is one in America, and one in China), so the zone is
    ignored and the time is taken as local time. Returns catalog time text, or None if the line is not such a date.
    """
    parts = text.split()
    if len(parts) == 6:  # weekday, month, day, time, time zone, year
        del parts[4]
    try:
        _, month, day, time, year = parts
        hour, minute, second = time.split(":")
        moment = datetime(int(year), _MONTHS.index(month) + 1, int(day), int(hour), int(minute), int(second))
    except ValueError:  # too few or too many parts, or one that isn't what it should be
        return None
    return to_utc_text(moment)


def _modification_time(path: Path) -> str:
    return to_utc_text(datetime.fromtimestamp(path.stat().st_mtime))


def _unescape(path: str) -> str:
    """Undo the escaping of sha256sum: "\\\\" is a backslash, "\\n" a line break, "\\r" a carriage return."""
    return re.sub(r"\\(.)", lambda match: {"n": "\n", "r": "\r"}.get(match[1], match[1]), path)


def _relative_to_prefix(path: str, prefix: str) -> str | None:
    """ "/share/Photos/a.jpg" with prefix "/share" -> "Photos/a.jpg"; None if outside the prefix.

    The prefix "" (or ".") is for manifests whose paths are already relative to the root,
    such as "./Photos/a.jpg" from running sha256sum inside the root's folder.
    Needless parts are removed: "/share//Photos/./a.jpg" (as some programs write it) is the same file.
    """
    if prefix in ("", "."):
        relative_path = path
    else:
        prefix = prefix.rstrip("/") + "/"
        if not path.startswith(prefix):
            return None
        relative_path = path[len(prefix) :]
    relative_path = posixpath.normpath(relative_path).lstrip("/")
    is_outside = relative_path in ("", ".", "..") or relative_path.startswith("../")
    return None if is_outside else relative_path


def _covered_part(common_folder: str, prefix: str, title: str | None) -> str:
    """The part of the root that a manifest describes.

    `common_folder` is the deepest folder that contains all of its files. The share named in the header
    can be bigger: if only files in Photos/2019 are left, the rest of Photos is gone.
    """
    if title is None:
        return common_folder
    prefix_names = [name for name in catalog_name(prefix).split("/") if name not in ("", ".")]
    names = prefix_names + common_folder.split("/")
    if catalog_name(title) not in names:
        return common_folder
    # (Nothing is left of it if the share is the root's folder itself: then it is all of the root.)
    return "/".join(names[len(prefix_names) : names.index(catalog_name(title)) + 1])


def _describe_oddities(manifest: Manifest, skipped_count: int) -> list[str]:
    """Anything about a manifest that the user should know, in plain words."""
    notes = []
    if manifest.header.created_at is None and not manifest.header.is_empty:
        notes.append(
            "There is no date in its header that could be understood, so the date of the file is used: "
            f"{format_local(manifest.created_at)}."
        )
    if manifest.malformed_lines:
        notes.append(
            f"{plural(len(manifest.malformed_lines), 'line')} could not be understood and "
            f"{'was' if len(manifest.malformed_lines) == 1 else 'were'} left out "
            f"(the first is line {manifest.malformed_lines[0]})."
        )
    declared = manifest.header.declared_file_count
    if declared is not None and declared != len(manifest.files):
        notes.append(f"The manifest should list {declared:,} files, but it lists {len(manifest.files):,}.")
    if skipped_count:
        notes.append(f"{plural(skipped_count, 'file')} skipped, because of the names this root skips.")
    return notes


def _is_older_than_root(db: sqlite3.Connection, root: Root, path: Path) -> bool:
    latest = latest_scan_start(db, root.id)
    return latest is not None and manifest_date(path) < latest


def _was_imported(db: sqlite3.Connection, root: Root, path: Path) -> bool:
    """True if this manifest (same name, same date) was imported into the root completely."""
    date = manifest_date(path)
    return any(
        scan["kind"] == "import"
        and scan["status"] == COMPLETE
        and scan["started_at"] == date
        and Path(scan["source"]).name == without_surrogates(path.name)
        for scan in list_scans(db, root.id)
    )


def _older_than_root_error(db: sqlite3.Connection, root: Root, path: Path) -> HashtrailError:
    """Versions must be recorded in time order, so a manifest can't be older than the root's last scan."""
    return HashtrailError(
        f"{path} is from {format_local(manifest_date(path))}, but root {root.name!r} already has a scan from "
        f"{format_local(latest_scan_start(db, root.id))}. Import older manifests first (all in one go is "
        "easiest), or into a new root."
    )
