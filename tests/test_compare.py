"""Tests for comparing a folder listing with the catalog (no database needed)."""

from hashtrail.catalog.files import CatalogFile
from hashtrail.scan.compare import compare_folder
from hashtrail.scan.listing import FolderListing, ObservedFile

HASH = bytes(32)


def catalog_file(name: str, size=5, mtime_ns=100, version_id=1) -> CatalogFile:
    return CatalogFile(
        version_id=version_id, name=name, content_id=1, sha256=HASH, size=size, mtime_ns=mtime_ns, inode=7, links=1
    )


def disk_file(name: str, size=5, mtime_ns=100) -> ObservedFile:
    return ObservedFile(name=name, size=size, mtime_ns=mtime_ns, inode=7, links=1)


def test_same_size_and_mtime_counts_as_unchanged():
    listing = FolderListing("", files=[disk_file("a")])
    result = compare_folder(listing, {"a": catalog_file("a")})
    assert (result.unchanged_count, result.to_check, result.removed) == (1, [], [])


def test_new_and_possibly_changed_files_must_be_checked():
    listing = FolderListing("", files=[disk_file("new"), disk_file("bigger", size=6), disk_file("newer", mtime_ns=200)])
    known = {"bigger": catalog_file("bigger"), "newer": catalog_file("newer")}
    result = compare_folder(listing, known)
    assert [(check.observed.name, check.previous is not None) for check in result.to_check] == [
        ("new", False),
        ("bigger", True),
        ("newer", True),
    ]


def test_missing_files_are_removed_but_unreadable_ones_are_not():
    listing = FolderListing("", unreadable={"locked": "Permission denied"})
    known = {"gone": catalog_file("gone", version_id=1), "locked": catalog_file("locked", version_id=2)}
    result = compare_folder(listing, known)
    assert [file.name for file in result.removed] == ["gone"]


def test_known_hash_is_compared_directly():
    same = ObservedFile(name="a", size=None, mtime_ns=None, inode=None, sha256=HASH)
    other = ObservedFile(name="b", size=None, mtime_ns=None, inode=None, sha256=bytes([1] * 32))
    listing = FolderListing("", files=[same, other])
    result = compare_folder(listing, {"a": catalog_file("a"), "b": catalog_file("b")})
    assert result.unchanged_count == 1
    assert [check.observed.name for check in result.to_check] == ["b"]


def test_file_without_known_mtime_is_checked():
    # e.g. the catalog only knows the file from an imported manifest
    listing = FolderListing("", files=[disk_file("a")])
    result = compare_folder(listing, {"a": catalog_file("a", mtime_ns=None)})
    assert len(result.to_check) == 1


def test_two_names_that_are_the_same_in_the_catalog_are_recorded_once():
    # Possible on Linux: "Ü" as one character and as "U" with dots are two different files there.
    listing = FolderListing("", files=[disk_file("Übersicht.txt"), disk_file("Übersicht.txt", size=6)])
    result = compare_folder(listing, {"Übersicht.txt": catalog_file("Übersicht.txt")})
    assert (result.unchanged_count, result.to_check, result.name_clashes) == (1, [], ["Übersicht.txt"])


def test_new_number_of_hard_links_is_remembered():
    linked = ObservedFile(name="a", size=5, mtime_ns=100, inode=7, links=2)
    result = compare_folder(FolderListing("", files=[linked]), {"a": catalog_file("a")})
    assert (result.unchanged_count, len(result.new_details)) == (1, 1)
