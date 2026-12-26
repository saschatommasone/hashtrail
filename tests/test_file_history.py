"""Tests for the past of single files: versions of a path, and places of a content."""

import os
import shutil

import pytest

from hashtrail.analysis.file_history import (
    CHANGED,
    GONE,
    IN_MANIFEST,
    LAST_SEEN,
    THERE,
    UNREADABLE,
    describe_copies,
    describe_sightings,
    resolve_content_hash,
    sightings_of_content,
    versions_of_file,
)
from hashtrail.catalog.roots import require_root
from hashtrail.errors import HashtrailError
from hashtrail.importing.manifest import import_manifests
from hashtrail.scan.results import ScanCancelled

from helpers import FIXED_MTIME, scan_tree, set_mtime, sha256, unplug, write_files


def test_every_version_of_a_file(db, tmp_path):
    folder = tmp_path / "tree"
    write_files(folder, {"notes.txt": "first"})
    first = scan_tree(db, folder.resolve())
    (folder / "notes.txt").write_text("second")
    set_mtime(folder / "notes.txt", FIXED_MTIME + 1)
    second = scan_tree(db, folder.resolve())
    (folder / "notes.txt").unlink()
    third = scan_tree(db, folder.resolve(), allow_mass_removal=True)

    versions = versions_of_file(db, require_root(db, "test").id, "notes.txt")
    assert [(version.sha256, version.added_in_scan, version.removed_in_scan) for version in versions] == [
        (sha256("first"), first.scan_id, second.scan_id),
        (sha256("second"), second.scan_id, third.scan_id),
    ]
    assert versions[0].added_at and versions[1].removed_at  # dates of those scans


def test_places_of_a_content_now_and_before(db, tmp_path):
    folder = tmp_path / "tree"
    write_files(folder, {"a/photo.jpg": "pixels", "b/copy.jpg": "pixels", "c/old.jpg": "pixels"})
    scan_tree(db, folder.resolve())
    (folder / "c/old.jpg").unlink()
    scan_tree(db, folder.resolve())

    sightings = sightings_of_content(db, sha256("pixels"))
    assert [(sighting.location.label, sighting.state) for sighting in sightings] == [
        ("test:a/photo.jpg", THERE),
        ("test:b/copy.jpg", THERE),
        ("test:c/old.jpg", GONE),  # listed after the current places
    ]
    assert describe_sightings(sightings) == "This content is in 2 places now, and was in 1 other place before."
    assert describe_copies(db, sha256("pixels")) == "test:a/photo.jpg, test:b/copy.jpg"
    assert sightings_of_content(db, sha256("never seen")) == []
    assert describe_sightings([]) == "The catalog has never seen this content."
    assert describe_copies(db, sha256("never seen")) == "none"


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_places_are_looked_at_right_now(db, tmp_path):
    """Somebody might delete a file because it is said to be in another place, too."""
    for name in ("changed", "deleted", "locked", "whole-folder-gone", "mnt/unplugged", "laptop"):
        write_files(tmp_path / name, {"photo.jpg": "pixels"})
        scan_tree(db, tmp_path / name, name.rpartition("/")[2])
    (tmp_path / "list.sha256").write_text(f"{sha256('pixels').hex()}  photo.jpg\n")
    import_manifests(db, "imported", [tmp_path / "list.sha256"], ".")

    (tmp_path / "changed/photo.jpg").write_text("PIXELS")
    (tmp_path / "deleted/photo.jpg").unlink()
    (tmp_path / "locked/photo.jpg").chmod(0)
    scan_tree(db, tmp_path / "locked", "locked", verify=True)
    shutil.rmtree(tmp_path / "whole-folder-gone")
    unplug(tmp_path / "mnt/unplugged")

    sightings = sightings_of_content(db, sha256("pixels"))
    assert {sighting.location.root_name: sighting.state for sighting in sightings} == {
        "changed": CHANGED,
        "deleted": CHANGED,
        "whole-folder-gone": CHANGED,
        "locked": UNREADABLE,
        "unplugged": LAST_SEEN,
        "imported": IN_MANIFEST,
        "laptop": THERE,
    }
    assert describe_sightings(sightings) == (
        "This content is in 4 places now (1 of them only according to the last scan, 1 of them only according to an "
        "imported manifest, 1 of them can't be read), and was in 3 other places before."
    )
    assert describe_copies(db, sha256("pixels")) == (
        "imported:photo.jpg (in a manifest), laptop:photo.jpg, unplugged:photo.jpg (there at the last scan)"
    )
    with pytest.raises(ScanCancelled):
        sightings_of_content(db, sha256("pixels"), should_stop=lambda: True)


def test_content_can_be_given_as_hash_file_or_location(db, tmp_path):
    folder = tmp_path / "tree"
    write_files(folder, {"a.txt": "alpha"})
    scan_tree(db, folder.resolve())
    expected = sha256("alpha")

    assert resolve_content_hash(db, expected.hex()) == expected
    assert resolve_content_hash(db, str(folder / "a.txt")) == expected  # read from disk
    assert resolve_content_hash(db, "test:a.txt") == expected
    with pytest.raises(HashtrailError, match="doesn't know a file"):
        resolve_content_hash(db, "test:missing.txt")
    with pytest.raises(HashtrailError, match="not in any scanned folder"):
        resolve_content_hash(db, "nothing at all")

    # A deleted file is still known: its content may exist in other places.
    (folder / "a.txt").unlink()
    scan_tree(db, folder, allow_mass_removal=True)
    assert resolve_content_hash(db, "test:a.txt") == expected
    assert resolve_content_hash(db, str(folder / "a.txt")) == expected


def test_reading_a_big_file_can_be_stopped(db, tmp_path):
    write_files(tmp_path, {"film.mp4": "x" * 3_000_000})
    chunks = []
    with pytest.raises(ScanCancelled):
        resolve_content_hash(db, str(tmp_path / "film.mp4"), should_stop=lambda: chunks.append(1) or len(chunks) == 2)
    assert len(chunks) == 2  # of 3
