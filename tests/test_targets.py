"""Tests for deciding which root a scanned folder belongs to."""

import shutil
from pathlib import Path, PurePosixPath

import pytest

from hashtrail.catalog.roots import create_root, list_roots
from hashtrail.catalog.scans import list_scans, start_scan
from hashtrail.errors import HashtrailError
from hashtrail.scan.scanner import scan_address
from hashtrail.scan.targets import address_to_scan, path_as_on_disk, resolve_location, resolve_scan_target

from helpers import catalog_state, ignores_case, two_ways_to_write, write_files


def test_new_folder_becomes_a_root_named_after_it(db, tmp_path):
    folder = tmp_path / "Photos"
    folder.mkdir()
    target = resolve_scan_target(db, folder)
    assert (target.root.name, target.subtree, target.folder) == ("Photos", "", folder.resolve())


def test_folder_inside_a_root_scans_that_part(db, tmp_path):
    (tmp_path / "pool/a/b").mkdir(parents=True)
    resolve_scan_target(db, tmp_path / "pool", "pool")
    target = resolve_scan_target(db, tmp_path / "pool/a/b")
    assert (target.root.name, target.subtree) == ("pool", "a/b")
    assert target.folder == (tmp_path / "pool/a/b").resolve()


def test_folder_with_an_umlaut_is_found_by_its_typed_name(db, tmp_path):
    from_finder, typed = two_ways_to_write("Bücher")
    write_files(tmp_path / from_finder, {"a.txt": "a", "b.txt": "b"})
    scan_address(db, str(tmp_path / from_finder))
    for stored_name in (typed, from_finder):  # the second one: as older versions stored it
        db.execute("UPDATE root SET name = ?", (stored_name,))
        assert address_to_scan(db, typed) == str((tmp_path / from_finder).resolve())
        assert resolve_location(db, f"{typed}:a.txt")[0].name == stored_name
        assert scan_address(db, str(tmp_path / from_finder), root_name=typed).stats.unchanged == 2
    assert len(catalog_state(db, stored_name)) == 2
    shutil.rmtree(tmp_path / from_finder)
    scan_address(db, str(tmp_path / from_finder), root_name=typed, allow_mass_removal=True)
    assert len(list_roots(db)) == 1 and not catalog_state(db, stored_name)


def test_roots_must_not_overlap(db, tmp_path):
    # A file in two roots would count as its own backup.
    (tmp_path / "outer/inner").mkdir(parents=True)
    resolve_scan_target(db, tmp_path / "outer/inner", "inner")
    with pytest.raises(HashtrailError, match="contains root 'inner'.* --root inner --moved"):
        resolve_scan_target(db, tmp_path / "outer", "outer")
    (tmp_path / "outer/other").mkdir()
    resolve_scan_target(db, tmp_path / "outer/other", "other")  # now two are in the way, and only one can grow
    for name in ("outer", "inner"):
        with pytest.raises(HashtrailError, match="first remove '.*hashtrail forget"):
            resolve_scan_target(db, tmp_path / "outer", name, allow_relocation=True)

    (tmp_path / "pool/photos").mkdir(parents=True)
    resolve_scan_target(db, tmp_path / "pool", "pool")
    with pytest.raises(HashtrailError, match="already part of root 'pool'"):
        resolve_scan_target(db, tmp_path / "pool/photos", "photos")
    # Moving a root can't make it overlap either.
    with pytest.raises(HashtrailError, match="already part of root 'pool'"):
        resolve_scan_target(db, tmp_path / "pool/photos", "inner", allow_relocation=True)


def test_moving_a_root_to_its_own_parent_folder_is_fine(db, tmp_path):
    (tmp_path / "disk/data").mkdir(parents=True)
    resolve_scan_target(db, tmp_path / "disk/data", "disk")
    target = resolve_scan_target(db, tmp_path / "disk", "disk", allow_relocation=True)
    assert target.root.path == (tmp_path / "disk").resolve()


def test_imported_roots_are_not_mistaken_for_local_folders(db, tmp_path):
    # A manifest with the prefix "/" says nothing about this computer's folders.
    create_root(db, "old-nas", Path("/"), host=None)
    folder = tmp_path / "Photos"
    folder.mkdir()
    assert resolve_scan_target(db, folder).root.name == "Photos"
    # The imported root can be continued with a real folder, if the user says so.
    with pytest.raises(HashtrailError, match="was imported"):
        resolve_scan_target(db, tmp_path, "old-nas")


def test_folder_names_with_a_colon_get_a_usable_root_name(db, tmp_path):
    folder = tmp_path / "Backup 12:30"
    folder.mkdir()
    assert resolve_scan_target(db, folder).root.name == "Backup 12-30"


def test_path_that_is_no_valid_text(db):
    """On Linux, names are just bytes. Old disks and NAS boxes have names such as "B\\xfccher". Below a root, that is no problem."""
    odd = "B\udcfccher"
    for folder, host in ((Path("/mnt", odd), None), (PurePosixPath("/volume1", odd), "ssh://nas")):
        with pytest.raises(HashtrailError, match="isn't valid UTF-8, as on old disks. Scan a folder above it"):
            resolve_scan_target(db, folder, host=host)
    assert resolve_scan_target(db, Path("/mnt")).root.name == "mnt"
    target = resolve_scan_target(db, Path("/mnt", odd, "2019"))
    assert (target.root.name, target.subtree) == ("mnt", "B\\udcfccher/2019")
    start_scan(db, target.root.id, target.subtree, "scan", str(target.folder), "2026-01-01T00:00:00+00:00")
    assert list_scans(db)[0]["source"].endswith("/B\\udcfccher/2019")


def test_locations_can_be_written_as_paths(db, tmp_path):
    folder = tmp_path / "pool"
    (folder / "Photos").mkdir(parents=True)
    resolve_scan_target(db, folder, "pool")
    for text in ("pool:Photos/2019", "pool:/Photos/2019/", "pool:Photos//./2019", str(folder / "Photos/2019")):
        root, path = resolve_location(db, text)
        assert (root.name, path) == ("pool", "Photos/2019")
    assert resolve_location(db, "pool")[1] == resolve_location(db, "pool:")[1] == ""  # all of it
    with pytest.raises(HashtrailError, match="Did you mean 'pool'"):
        resolve_location(db, "pol:Photos")
    with pytest.raises(HashtrailError, match="not in any scanned folder"):
        resolve_location(db, str(tmp_path / "elsewhere"))


def test_root_in_a_new_place_needs_confirmation(db, tmp_path):
    (tmp_path / "old").mkdir()
    (tmp_path / "new").mkdir()
    resolve_scan_target(db, tmp_path / "old", "disk")
    with pytest.raises(HashtrailError, match="--moved"):
        resolve_scan_target(db, tmp_path / "new", "disk")

    target = resolve_scan_target(db, tmp_path / "new", "disk", allow_relocation=True)
    assert (target.root.path, target.subtree) == ((tmp_path / "new").resolve(), "")


def test_name_of_another_root_is_not_reused(db, tmp_path):
    (tmp_path / "x/data").mkdir(parents=True)
    (tmp_path / "y/data").mkdir(parents=True)
    resolve_scan_target(db, tmp_path / "x/data")
    with pytest.raises(HashtrailError, match="already is a root(.|\n)*--root y-data"):  # suggests a free name
        resolve_scan_target(db, tmp_path / "y/data")


def test_folder_typed_in_another_case_is_the_same_folder(db, tmp_path):
    if not ignores_case(tmp_path):
        pytest.skip("this disk tells upper and lower case apart")
    write_files(tmp_path / "Pool", {"Photos/a.jpg": "a"})
    scan_address(db, str(tmp_path / "Pool"))
    # Recorded as another root, or as another folder, each file would count as its own backup.
    scan_address(db, str(tmp_path / "pool"))
    scan_address(db, address_to_scan(db, "Pool:photos"))
    assert [root.name for root in list_roots(db)] == ["Pool"]
    assert catalog_state(db, "Pool").keys() == {"Photos/a.jpg"}


def test_root_whose_folder_was_renamed_to_another_case_is_still_found(db, tmp_path):
    if not ignores_case(tmp_path):
        pytest.skip("this disk tells upper and lower case apart")
    (tmp_path / "pool/sub").mkdir(parents=True)
    resolve_scan_target(db, tmp_path / "pool", "pool")
    (tmp_path / "pool").rename(tmp_path / "Pool")
    target = resolve_scan_target(db, tmp_path / "Pool/sub")
    assert (target.root.name, target.subtree) == ("pool", "sub")


def test_path_as_on_disk_keeps_what_does_not_exist(tmp_path):
    (tmp_path / "Photos").mkdir()
    assert path_as_on_disk(tmp_path / "Photos/Gone/a.jpg") == tmp_path.resolve() / "Photos/Gone/a.jpg"
