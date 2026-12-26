"""Tests for importing sha256sum manifests (synthetic files in the old tool's layout)."""

import locale
from datetime import datetime

import pytest

from hashtrail.analysis.duplicates import find_duplicates
from hashtrail.catalog.roots import list_roots
from hashtrail.catalog.scans import list_scans
from hashtrail.errors import HashtrailError
from hashtrail.importing.manifest import import_manifests, read_manifest
from hashtrail.scan.results import MassRemovalRefused
from hashtrail.timestamps import to_utc_text

from helpers import FIXED_MTIME, catalog_state, scan_tree, set_mtime, sha256, write_files


def header(date: str, title: str, file_count: int) -> str:
    """A header like the old hashing script wrote: indented lines, then an empty line."""
    return f" {date}\n *** {title} ***\n + files: {file_count}\n + directories: 2\n + size: 1K\n\n"


def line(content: str, path: str) -> str:
    return f"{sha256(content).hex()}  {path}\n"


def write_manifest_file(folder, name: str, text: str):
    path = folder / name
    path.write_text(text)
    return path


@pytest.fixture
def photos_manifest(tmp_path):
    return write_manifest_file(
        tmp_path,
        "Photos.lst",
        header("Fri Jan 30 12:34:56 GMT 2026", "Photos", 3)
        + line("a", "/share/Photos/a.jpg")
        + line("b", "/share/Photos/2019/b.jpg")
        + line("thumb", "/share/Photos/.@__thumb/a.jpg"),
    )


def test_header_is_read_and_the_first_file_is_kept(photos_manifest):
    manifest = read_manifest(photos_manifest)
    assert manifest.header.title == "Photos"
    assert manifest.header.declared_file_count == 3
    assert manifest.created_at == to_utc_text(datetime(2026, 1, 30, 12, 34, 56))
    # The first line after the header is a file too (the old C++ reader skipped it).
    assert list(manifest.files) == [
        "/share/Photos/a.jpg",
        "/share/Photos/2019/b.jpg",
        "/share/Photos/.@__thumb/a.jpg",
    ]


def test_plain_sha256sum_output_with_escapes_and_binary_mode(tmp_path):
    path = write_manifest_file(
        tmp_path,
        "plain.sha256",
        line("a", "./a.txt")
        + f"\\{sha256('b').hex()}  ./back\\\\slash.txt\n"
        + f"{sha256('c').hex()} *./binary.bin\n"
        + "not a manifest line\n",
    )
    manifest = read_manifest(path)
    assert list(manifest.files) == ["./a.txt", "./back\\slash.txt", "./binary.bin"]
    assert manifest.malformed_lines == [4]
    assert manifest.header.title is None


def test_import_creates_the_root_and_skips_thumbnails(db, photos_manifest):
    import_manifests(db, "qnap", [photos_manifest], "/share")
    assert catalog_state(db, "qnap") == {"Photos/a.jpg": sha256("a"), "Photos/2019/b.jpg": sha256("b")}
    scan = list_scans(db)[0]
    assert (scan["kind"], scan["subtree"], scan["status"]) == ("import", "Photos", "complete")


def test_newer_manifest_records_changes_and_leaves_other_shares_alone(db, tmp_path, photos_manifest):
    music = write_manifest_file(
        tmp_path, "Music.lst", header("Sat Jan 31 10:00:00 GMT 2026", "Music", 1) + line("song", "/share/Music/s.mp3")
    )
    import_manifests(db, "qnap", [music, photos_manifest], "/share")  # sorted by date

    newer_photos = write_manifest_file(
        tmp_path,
        "Photos-2.lst",
        header("Sun Feb  1 10:00:00 GMT 2026", "Photos", 1) + line("a, edited", "/share/Photos/a.jpg"),
    )
    [result] = import_manifests(db, "qnap", [newer_photos])
    assert (result.stats.modified, result.stats.removed) == (1, 1)
    assert catalog_state(db, "qnap") == {"Photos/a.jpg": sha256("a, edited"), "Music/s.mp3": sha256("song")}


def test_paths_outside_the_prefix_are_refused(db, photos_manifest):
    with pytest.raises(HashtrailError, match="Check --prefix"):
        import_manifests(db, "qnap", [photos_manifest], "/volume1")


def test_new_root_needs_a_prefix(db, photos_manifest):
    with pytest.raises(HashtrailError, match="--prefix"):
        import_manifests(db, "qnap", [photos_manifest])


def test_manifest_older_than_the_last_scan_is_refused(db, tmp_path, photos_manifest):
    newer = write_manifest_file(
        tmp_path, "newer.lst", header("Tue Feb  3 10:00:00 GMT 2026", "Photos", 1) + line("a", "/share/Photos/a.jpg")
    )
    import_manifests(db, "qnap", [newer], "/share")
    with pytest.raises(HashtrailError, match="Import older manifests first"):
        import_manifests(db, "qnap", [photos_manifest])


def test_oddities_of_a_manifest_are_explained(db, tmp_path):
    manifest = write_manifest_file(
        tmp_path,
        "odd.lst",
        header("Fri Jan 30 12:34:56 GMT 2026", "Photos", 5)
        + line("a", "/share/a.jpg") + "damaged line\n" + line("t", "/share/.@__thumb/a.jpg"),
    )
    [result] = import_manifests(db, "qnap", [manifest], "/share")
    assert result.notes == (
        "1 line could not be understood and was left out (the first is line 8).",
        "The manifest should list 5 files, but it lists 2.",
        "1 file skipped, because of the names this root skips.",
    )


def test_imported_files_are_duplicates_of_scanned_ones(db, tmp_path, photos_manifest):
    import_manifests(db, "qnap", [photos_manifest], "/share")
    write_files(tmp_path / "laptop", {"copy-of-a.jpg": "a"})
    scan_tree(db, (tmp_path / "laptop").resolve(), "laptop")

    [group] = find_duplicates(db, across_roots=True)
    assert sorted(location.label for location in group.locations) == ["laptop:copy-of-a.jpg", "qnap:Photos/a.jpg"]
    # The scan taught the catalog the size, so the wasted space is known.
    assert group.wasted_bytes == 1
    # But whether the imported one still exists is unknown.
    assert [location.root_name for location in group.locations if location.only_in_manifest] == ["qnap"]


def test_import_can_be_repeated_after_it_was_refused(db, tmp_path):
    first = write_manifest_file(
        tmp_path,
        "first.lst",
        header("Fri Jan 30 12:34:56 GMT 2026", "Photos", 200)
        + "".join(line(str(number), f"/share/Photos/{number}.jpg") for number in range(200)),
    )
    second = write_manifest_file(
        tmp_path,
        "second.lst",
        header("Sat Jan 31 12:34:56 GMT 2026", "Photos", 2) + line("0", "/share/Photos/0.jpg") + line("1", "/share/Photos/1.jpg"),
    )
    with pytest.raises(MassRemovalRefused):
        import_manifests(db, "qnap", [first, second], "/share")
    [result] = import_manifests(db, "qnap", [first, second], "/share", allow_mass_removal=True)
    assert result.stats.removed == 198
    assert result.notes == ("Left out, because they were imported before: first.lst.",)
    with pytest.raises(HashtrailError, match="were imported into 'qnap' before"):
        import_manifests(db, "qnap", [first])


def test_wrong_prefix_leaves_no_root_behind(db, photos_manifest):
    with pytest.raises(HashtrailError, match="Check --prefix"):
        import_manifests(db, "qnap", [photos_manifest], "/volume1")
    assert list_roots(db) == []


def test_needless_parts_of_paths_are_removed(db, tmp_path):
    text = line("a", "/share//Photos/a.jpg") + line("b", "/share/Photos//2019/b.jpg") + line("c", "/share/./c.jpg")
    import_manifests(db, "qnap", [write_manifest_file(tmp_path, "find.lst", text)], "/share")
    assert catalog_state(db, "qnap").keys() == {"Photos/a.jpg", "Photos/2019/b.jpg", "c.jpg"}


def test_carriage_returns_belong_to_the_name_unless_the_file_is_from_windows(tmp_path):
    path = tmp_path / "icons.sha256"
    path.write_bytes((line("i", "Icon\r") + line("a", "a.txt") + f"\\{sha256('j').hex()}  sub/Icon\\r\n").encode())
    assert list(read_manifest(path).files) == ["Icon\r", "a.txt", "sub/Icon\r"]
    path.write_bytes((line("a", "a.txt") + line("b", "b.txt")).replace("\n", "\r\n").encode())
    assert list(read_manifest(path).files) == ["a.txt", "b.txt"]


def test_date_in_the_header_is_understood_whatever_language_the_system_has(photos_manifest):
    # The window switches Python to the language of the system, and then "Fri" and "Jan" may be unknown.
    before = locale.setlocale(locale.LC_ALL)
    for name in ("de_DE.UTF-8", "fr_FR.UTF-8"):
        try:
            locale.setlocale(locale.LC_ALL, name)
        except locale.Error:
            continue  # not installed here
        try:
            assert read_manifest(photos_manifest).created_at == to_utc_text(datetime(2026, 1, 30, 12, 34, 56))
        finally:
            locale.setlocale(locale.LC_ALL, before)


def test_header_without_an_understandable_date_is_mentioned(db, tmp_path):
    text = " Fr 30. Jan 12:34:56 CET 2026\n *** Photos ***\n\n" + line("a", "/share/Photos/a.jpg")
    manifest = write_manifest_file(tmp_path, "german.lst", text)
    set_mtime(manifest, FIXED_MTIME)
    [result] = import_manifests(db, "qnap", [manifest], "/share")
    assert "There is no date in its header that could be understood" in result.notes[0] and "2023-11-1" in result.notes[0]
    # A list without any header always has the date of its file, so there is nothing to mention.
    [result] = import_manifests(db, "plain", [write_manifest_file(tmp_path, "plain.lst", line("a", "/share/a"))], "/share")
    assert result.notes == ()


@pytest.mark.parametrize(("prefix", "expected"), [("/share", {"Photos/2019/b.jpg"}), ("/share/Photos", {"2019/b.jpg"})])
def test_everything_else_in_the_share_is_gone_if_only_one_folder_is_left(db, tmp_path, prefix, expected):
    older = header("Fri Jan 30 12:34:56 GMT 2026", "Photos", 2) + line("a", "/share/Photos/2018/a.jpg") + line("b", "/share/Photos/2019/b.jpg")
    newer = header("Sat Jan 31 12:34:56 GMT 2026", "Photos", 1) + line("b", "/share/Photos/2019/b.jpg")
    manifests = [write_manifest_file(tmp_path, name, text) for name, text in (("1.lst", older), ("2.lst", newer))]
    import_manifests(db, "qnap", manifests, prefix)
    assert catalog_state(db, "qnap").keys() == expected


def test_lists_changed_by_windows_programs_lose_no_file(tmp_path):
    path = tmp_path / "list.sha256"
    path.write_bytes(("\ufeff" + line("a", "a.txt") + line("b", "b.txt")).replace("\n", "\r\n").encode()[:-2])
    assert list(read_manifest(path).files) == ["a.txt", "b.txt"]  # also without a line ending at the end
    path.write_bytes((line("i", "Icon\r") + line("j", "sub/Icon\r")).encode())  # from a Mac
    assert list(read_manifest(path).files) == ["Icon\r", "sub/Icon\r"]


def test_broken_first_line_is_not_taken_for_a_header(tmp_path):
    text = f"{sha256('a').hex()} a.txt\n" + line("b", "b.txt")  # only one space
    manifest = read_manifest(write_manifest_file(tmp_path, "odd.sha256", text))
    assert (list(manifest.files), manifest.malformed_lines) == (["b.txt"], [1])
