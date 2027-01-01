"""Tests for the past of single files: versions of a path, and places of a content."""

import os
import shutil

import pytest

from hashtrail.analysis import disk_check
from hashtrail.analysis.file_history import (
    CHANGED,
    GONE,
    IN_MANIFEST,
    LAST_SEEN,
    SAME_FILE,
    THERE,
    UNREADABLE,
    PlacesNow,
    describe_copies,
    describe_sightings,
    doubts_about_sightings,
    resolve_content_hash,
    sightings_of_content,
    versions_of_file,
)
from hashtrail.catalog.roots import require_root
from hashtrail.errors import HashtrailError
from hashtrail.importing.manifest import import_manifests
from hashtrail.remote.helper import InodeNumbers
from hashtrail.scan.results import ScanCancelled

from helpers import FIXED_MTIME, OddStat, scan_tree, set_mtime, sha256, unplug, write_files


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
    assert describe_copies(sightings_of_content(db, sha256("pixels"))) == "test:a/photo.jpg, test:b/copy.jpg"
    assert sightings_of_content(db, sha256("never seen")) == []
    assert describe_sightings([]) == "The catalog has never seen this content."
    assert describe_copies(sightings_of_content(db, sha256("never seen"))) == "none"


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_places_are_looked_at_right_now(db, tmp_path):
    """Somebody might delete a file because it is said to be in another place, too."""
    for name in ("changed", "deleted", "locked", "whole-folder-gone", "mnt/unplugged", "laptop"):
        write_files(tmp_path / name, {"photo.jpg": "pixels"})
        scan_tree(db, tmp_path / name, name.rpartition("/")[2])
    write_files(tmp_path / "linked", {"sub/photo.jpg": "pixels"})
    scan_tree(db, tmp_path / "linked", "linked")
    (tmp_path / "list.sha256").write_text(f"{sha256('pixels').hex()}  photo.jpg\n")
    import_manifests(db, "imported", [tmp_path / "list.sha256"], ".")

    (tmp_path / "changed/photo.jpg").write_text("PIXELS")
    (tmp_path / "deleted/photo.jpg").unlink()
    (tmp_path / "locked/photo.jpg").chmod(0)
    scan_tree(db, tmp_path / "locked", "locked", verify=True)
    shutil.rmtree(tmp_path / "whole-folder-gone")
    unplug(tmp_path / "mnt/unplugged")
    shutil.rmtree(tmp_path / "linked/sub")
    (tmp_path / "linked/sub").symlink_to(tmp_path / "laptop")  # there is such a file behind it, but it isn't this one

    sightings = sightings_of_content(db, sha256("pixels"))
    assert {sighting.location.root_name: sighting.state for sighting in sightings} == {
        "changed": CHANGED,
        "deleted": CHANGED,
        "whole-folder-gone": CHANGED,
        "linked": CHANGED,
        "locked": UNREADABLE,
        "unplugged": LAST_SEEN,
        "imported": IN_MANIFEST,
        "laptop": THERE,
    }
    assert describe_sightings(sightings) == (
        "This content is in 4 places now (1 of them only according to the last scan, 1 of them only according to an "
        "imported manifest, 1 of them can't be read), and was in 4 other places before."
    )
    assert describe_copies(sightings_of_content(db, sha256("pixels"))) == (
        "imported:photo.jpg (in a manifest), laptop:photo.jpg, unplugged:photo.jpg (there at the last scan)"
    )
    with pytest.raises(ScanCancelled):
        sightings_of_content(db, sha256("pixels"), should_stop=lambda: True)


def test_many_contents_are_looked_up_with_what_is_known_already(db, tmp_path):
    """Another program can add a root in the meantime. It has a copy, but this answer is about the moment before that."""
    write_files(tmp_path, {"usb/a.jpg": "pixels", "nas/b.jpg": "pixels"})
    scan_tree(db, tmp_path / "usb", "usb")
    places = PlacesNow(db)
    scan_tree(db, tmp_path / "nas", "nas")
    assert describe_copies(sightings_of_content(db, sha256("pixels"), places=places)) == "usb:a.jpg"
    assert describe_copies(sightings_of_content(db, sha256("pixels"))) == "nas:b.jpg, usb:a.jpg"


def test_one_file_that_is_reached_in_two_ways_is_one_place(db, tmp_path):
    """Before somebody deletes a single file, they look here where the others are. If that is the same one, both are gone."""
    write_files(tmp_path, {"nas/x": "x", "photos/a.jpg": "pixels", "usb/b.jpg": "pixels"})
    scan_tree(db, tmp_path / "photos", "photos")
    (tmp_path / "photos").rename(tmp_path / "nas/photos")
    (tmp_path / "photos").symlink_to(tmp_path / "nas/photos")  # so that programs still find it
    for name in ("nas", "usb"):
        scan_tree(db, tmp_path / name, name)
    sightings = sightings_of_content(db, sha256("pixels"))
    assert {sighting.location.label: sighting.state for sighting in sightings} == {
        "nas:photos/a.jpg": THERE,
        "photos:a.jpg": SAME_FILE,
        "usb:b.jpg": THERE,
    }
    assert describe_sightings(sightings) == (
        "This content is in 2 places now. 1 more is no copy, but the same file, reached in another way."
    )
    assert describe_copies(sightings_of_content(db, sha256("pixels"))) == "nas:photos/a.jpg, usb:b.jpg"
    os.link(tmp_path / "usb/b.jpg", tmp_path / "usb/c.jpg")  # another name of a file is a place, too: the content stays there
    scan_tree(db, tmp_path / "usb", "usb")
    assert "in 3 places now" in describe_sightings(sightings_of_content(db, sha256("pixels")))


@pytest.mark.parametrize("are_different", [True, False])
def test_share_that_is_mounted_twice_is_one_place(db, tmp_path, monkeypatch, are_different):
    """The system gives the two places different numbers, but the file has the same one. The same goes for a cloned disk."""
    for name in ("pool", "pool-1"):
        write_files(tmp_path / name, {"a.jpg": "pixels"})
    monkeypatch.setattr(InodeNumbers, "unique", lambda self, info, folder: 7)
    for name in ("pool", "pool-1"):
        scan_tree(db, tmp_path / name, name)
    monkeypatch.setattr(disk_check, "details_of", lambda place: OddStat(os.lstat(place), st_dev=place.parent.name, st_ino=7))
    monkeypatch.setattr(disk_check, "are_different_disks", lambda one, other: are_different)
    states = [sighting.state for sighting in sightings_of_content(db, sha256("pixels"))]
    assert states == ([THERE, THERE] if are_different else [THERE, SAME_FILE])


def test_doubt_if_a_place_cannot_be_looked_at_and_may_be_the_same_folder(db, tmp_path):
    write_files(tmp_path / "share", {"a.jpg": "pixels", "b.jpg": "b"})
    scan_tree(db, tmp_path / "share", "nas")
    db.execute("UPDATE root SET path = '/Volumes/nas'")
    db.commit()
    scan_tree(db, tmp_path / "share", "nas 1")
    [doubt] = doubts_about_sightings(db, sightings_of_content(db, sha256("pixels")))
    assert doubt.startswith("nas and nas 1 look like the same folder, reached in two ways.")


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


def test_beginning_of_a_hash_is_enough_if_it_is_clear(db, tmp_path, monkeypatch):
    write_files(tmp_path / "tree", {"a.txt": "alpha", "b.txt": "bravo"})
    scan_tree(db, tmp_path / "tree")
    whole = sha256("alpha").hex()
    assert resolve_content_hash(db, whole[:8]) == resolve_content_hash(db, f" {whole[:13].upper()} ") == sha256("alpha")
    # Another content that begins in the same way.
    db.execute("INSERT INTO content (sha256, size) VALUES (?, 5)", (bytes.fromhex(whole[:10] + "0" * 54),))
    assert resolve_content_hash(db, whole[:20]) == resolve_content_hash(db, whole) == sha256("alpha")
    with pytest.raises(HashtrailError, match="2 contents have a hash that begins with .* Please give more of its digits"):
        resolve_content_hash(db, whole[:8])
    with pytest.raises(HashtrailError, match="knows no content whose SHA-256 begins with 00000000.$"):
        resolve_content_hash(db, "00000000")
    with pytest.raises(HashtrailError, match="such as MD5 and SHA-1"):
        resolve_content_hash(db, "0" * 40)
    # A file with such a name comes first.
    write_files(tmp_path / "here", {whole[:8]: "charlie"})
    monkeypatch.chdir(tmp_path / "here")
    assert resolve_content_hash(db, whole[:8]) == sha256("charlie")


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_file_that_cannot_be_read_has_no_hash(db, tmp_path):
    """"No other place has this content" would be a wrong answer: nobody knows the content."""
    write_files(tmp_path, {"locked.txt": "alpha"})
    (tmp_path / "locked.txt").chmod(0)
    with pytest.raises(HashtrailError, match="locked.txt can't be read: Permission denied."):
        resolve_content_hash(db, str(tmp_path / "locked.txt"))


def test_reading_a_big_file_can_be_stopped(db, tmp_path):
    write_files(tmp_path, {"film.mp4": "x" * 3_000_000})
    chunks = []
    with pytest.raises(ScanCancelled):
        resolve_content_hash(db, str(tmp_path / "film.mp4"), should_stop=lambda: chunks.append(1) or len(chunks) == 2)
    assert len(chunks) == 2  # of 3
