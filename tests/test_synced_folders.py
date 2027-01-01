"""Folders that a cloud keeps the same on several computers, such as Dropbox: what is deleted in one place is deleted in all of them."""

import pytest

from hashtrail.analysis import synced_folders
from hashtrail.analysis.backup_checks import files_without_copy_in_other_roots
from hashtrail.analysis.blind_spots import doubts_about_backups
from hashtrail.analysis.cleanup import plan_cleanup
from hashtrail.analysis.coverage import check_coverage
from hashtrail.analysis.file_history import IN_SAME_CLOUD, THERE, describe_copies, describe_sightings, sightings_of_content
from hashtrail.analysis.synced_folders import SyncedFolders, place_in_cloud
from hashtrail.catalog.roots import require_root

from helpers import scan_tree, sha256, write_files


@pytest.fixture
def imac(monkeypatch) -> None:
    """The root "imac" is on a network disk, so it is another computer. The others are here."""
    monkeypatch.setattr(synced_folders, "is_on_network_disk", lambda folder: folder.name == "imac")


def scan(db, tmp_path, **roots: dict[str, str]) -> None:
    for name, files in roots.items():
        write_files(tmp_path / name, files)
        scan_tree(db, tmp_path / name, name)


def test_which_folders_look_like_a_cloud():
    same_places = [
        ("Dropbox", ["/Users/me/Dropbox/a/b", "/home/me/dropbox/a/b", "/Users/me/Library/CloudStorage/Dropbox/a/b", "/Users/me/Dropbox (Personal)/a/b"]),
        ("iCloud Drive", ["/Users/me/Library/Mobile Documents/com~apple~CloudDocs/a/b", "/mnt/c/Users/me/iCloudDrive/a/b"]),
        ("OneDrive", ["/Users/me/OneDrive/a/b", "/Users/me/Library/CloudStorage/OneDrive-Personal/a/b", "/x/OneDrive - Company/a/b"]),
        ("Google Drive", ["/Users/me/Library/CloudStorage/GoogleDrive-me@example.com/My Drive/a/b", "/x/Google Drive/a/b", "/x/Google Drive/My Drive/a/b"]),
        ("Nextcloud", ["/Users/me/Nextcloud/a/b", "/srv/nextcloud/data/me/files/a/b"]),
        ("Synology Drive", ["/Users/me/SynologyDrive/a/b", "/volume1/homes/me/Drive/a/b"]),
        ("Qsync", ["/Users/me/Qsync/a/b", "/share/homes/me/.Qsync/a/b"]),
    ]
    for cloud, folders in same_places:
        assert {folder: place_in_cloud(folder) for folder in folders} == dict.fromkeys(folders, (cloud, "a/b"))
        assert place_in_cloud(folders[0].removesuffix("/a/b")) == (cloud, "")
    for folder in ("/Users/me/Photos", "/Users/me/Dropbox old", "/Users/me/my Dropbox/a", "/Users/me/Box/a", "/Users/me/Drive/a", "/Users/me/Mobile Documents/a"):
        assert place_in_cloud(folder) is None


def test_same_folder_in_dropbox_is_no_copy_that_lasts(db, tmp_path, imac):
    """The answer was good. But as soon as the user deletes the folder on the laptop, Dropbox deletes it on the iMac."""
    files = {"Dropbox/Photos/1.jpg": "1", "Dropbox/Photos/2.jpg": "2", "Dropbox/top.txt": "3"}
    scan(db, tmp_path, laptop=files, imac=files)
    laptop = require_root(db, "laptop")
    report = check_coverage(db, laptop, "Dropbox/Photos")
    assert (report.tone, report.is_covered) == ("neutral", True)
    assert report.verdict == "Everything in laptop:Dropbox/Photos (2 files, 2 B) also exists somewhere else, but maybe not for long!"
    [doubt] = report.doubts
    assert doubt.startswith("2 files in imac are in the same place of Dropbox.") and "these are no copies" in doubt and doubt in report.remarks
    assert "3 files in imac" in check_coverage(db, laptop, "").doubts[0]
    assert not any("have to stay" in remark for remark in report.remarks)
    # With another copy, all is well.
    scan(db, tmp_path, usb={"1": "1"})
    assert check_coverage(db, laptop, "Dropbox/Photos").doubts[0].startswith("1 file in imac is in the same place of Dropbox.")
    scan(db, tmp_path, usb={"2": "2"})
    assert check_coverage(db, laptop, "Dropbox/Photos").tone == "good"
    # If the disk of the laptop breaks, nothing is deleted. So for that, the iMac has a backup.
    assert files_without_copy_in_other_roots(db, laptop, ["imac"]) == []


def test_other_places_in_a_cloud_are_copies(db, tmp_path, imac):
    scan(
        db,
        tmp_path,
        laptop={"Dropbox/new/1": "1", "Dropbox/old/1": "1", "Dropbox/2": "2", "Dropbox/3": "3", "Dropbox/4": "4"},
        usb={"Dropbox/2": "2"},  # copied to a disk of this computer: there, no Dropbox is running for it
        imac={"Dropbox/other/3": "3", "OneDrive/4": "4"},
    )
    assert check_coverage(db, require_root(db, "laptop"), "Dropbox/old").tone == "good"
    assert check_coverage(db, require_root(db, "laptop"), "Dropbox/new").tone == "good"
    (tmp_path / "laptop/Dropbox/old/1").unlink()
    (tmp_path / "laptop/Dropbox/new/1").unlink()
    scan_tree(db, tmp_path / "laptop", "laptop")
    assert check_coverage(db, require_root(db, "laptop"), "").tone == "good"
    # Two computers over SSH: the name of the host tells.
    scan(db, tmp_path, a={"Dropbox/5": "5"}, b={"Dropbox/5": "5"})
    a, b = (next(iter(sighting.location for sighting in sightings_of_content(db, sha256("5")) if sighting.location.root_name == name)) for name in "ab")
    assert SyncedFolders(db).cloud_of_both(a, b) == ""
    db.execute("UPDATE root SET host = 'ssh://' || name WHERE name IN ('a', 'b')")
    assert SyncedFolders(db).cloud_of_both(a, b) == "Dropbox"
    db.execute("UPDATE root SET host = 'ssh://same' WHERE name IN ('a', 'b')")
    assert SyncedFolders(db).cloud_of_both(a, b) == ""


def test_cleaning_up_leaves_them_alone(db, tmp_path, imac):
    files = {"Dropbox/Photos/1.jpg": "1", "Dropbox/Photos/2.jpg": "2"}
    scan(db, tmp_path, laptop=files, imac=files, usb={"1.jpg": "1"})
    plan = plan_cleanup(db, require_root(db, "laptop"), "Dropbox/Photos")
    assert [(file.file.label, file.stays.label) for file in plan.files] == [("laptop:Dropbox/Photos/1.jpg", "usb:1.jpg")]
    [left] = plan.left_alone
    assert left.location.label == "laptop:Dropbox/Photos/2.jpg" and "is in the same place of Dropbox, so it may be deleted there, too" in left.note


def test_links_to_documents_are_no_documents(db, tmp_path):
    """A .gdoc of Google Drive only says where the document is. Whoever deletes it there has a copy of the link on the NAS, and nothing else."""
    files = {"Google Drive/Thesis.gdoc": "link", "Google Drive/Table.GSHEET": "", "Google Drive/photo.jpg": "photo", "Dropbox/Notes.paper": "notes"}
    scan(db, tmp_path, laptop=files | {"a.gpx": "track"}, nas={"copy/Thesis.gdoc": "link", "copy/photo.jpg": "photo", "copy/notes": "notes", "copy/a.gpx": "track"})
    laptop, nas = require_root(db, "laptop"), require_root(db, "nas")
    report = check_coverage(db, laptop, "Google Drive")
    assert report.tone == "bad" and "some of its files can't be read" in report.verdict and report.uncovered == []
    assert [problem.path for problem in report.unreadable] == ["Google Drive/Table.GSHEET", "Google Drive/Thesis.gdoc"]
    assert "it is only a link to a document that is online, and that is gone, too, if you delete the link" in report.remarks[1]
    assert check_coverage(db, nas, "copy").tone == "good"  # there, it is a dead link anyway
    [doubt] = doubts_about_backups(db, laptop)
    assert doubt.startswith("3 files of laptop are only links to documents that are online, e.g. laptop:Dropbox/Notes.paper. A copy of such a file is no backup")
    assert doubts_about_backups(db, nas) == []
    plan = plan_cleanup(db, laptop, "")
    assert {file.file.label for file in plan.files} == {"laptop:Google Drive/photo.jpg", "laptop:a.gpx"}
    assert {(file.location.label, file.note) for file in plan.left_alone} == {
        (f"laptop:{name}", "it is only a link to a document that is online, and that would be gone, too") for name in ("Google Drive/Thesis.gdoc", "Dropbox/Notes.paper")
    }


def test_where_else_is_this_file(db, tmp_path, imac):
    scan(db, tmp_path, laptop={"Dropbox/1": "1"}, imac={"Dropbox/1": "1"}, usb={"1": "1"})
    sightings = sightings_of_content(db, sha256("1"))
    assert {it.location.root_name: it.state for it in sightings} == {"laptop": IN_SAME_CLOUD, "imac": IN_SAME_CLOUD, "usb": THERE}
    assert "2 of them in the same place of a cloud, so if you delete one, the others may be gone, too" in describe_sightings(sightings)
    assert describe_copies(sightings_of_content(db, sha256("1"))) == "imac:Dropbox/1, laptop:Dropbox/1, usb:1"
