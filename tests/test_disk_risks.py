"""Tests of what would be lost if a disk broke: which roots are on one disk, and what exists only there."""

import json
import os
import plistlib
import random
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hashtrail import mounted_disks
from hashtrail.analysis import disk_risks
from hashtrail.analysis.backup_checks import files_without_copy_in_other_roots
from hashtrail.analysis.disk_risks import (
    describe_risks,
    doubts_about_risks,
    doubts_about_same_disk,
    files_only_on,
    what_if_disks_die,
)
from hashtrail.catalog.roots import require_root
from hashtrail.cli import app
from hashtrail.errors import HashtrailError
from hashtrail.importing.manifest import import_manifests
from hashtrail.mounted_disks import DiskBehind, disk_behind, machine_name, volumes_not_mounted_on, volumes_on
from hashtrail.timestamps import format_day

from helpers import let_days_pass, scan_tree, sha256, unplug, write_files

MOUNTS = [
    ("/dev/disk3s1s1", "/", "apfs"),
    ("/dev/disk3s5", "/System/Volumes/Data", "apfs"),
    ("/dev/disk5s1", "/Volumes/usb", "apfs"),
    ("/dev/disk5s2", "/Volumes/usb too", "apfs"),
    ("/dev/disk4s3", "/Volumes/second part", "exfat"),
    ("/dev/disk6s1", "/Volumes/stick", "msdos"),
    ("//me@NAS._smb._tcp.local/photos", "/Volumes/photos", "smbfs"),
    ("//me@nas.local/music", "/Volumes/music", "smbfs"),
    ("other:/export", "/Volumes/nfs", "nfs"),
    ("com.apple.TimeMachine.2026-12-24-120000.backup@/dev/disk5s2", "/Volumes/.timemachine/1/2026-12-24-120000.backup", "apfs"),
    ("com.apple.TimeMachine.2026-12-24-120000.local@/dev/disk3s5", "/Volumes/com.apple.TimeMachine.localsnapshots/today", "apfs"),
    ("/dev/disk8s1", "/Volumes/image on usb", "hfs"),
    ("/dev/disk10s1", "/Volumes/image on the nas", "apfs"),
    ("/dev/disk12s1", "/Volumes/image in an image", "hfs"),
    ("/dev/disk14s1", "/Volumes/image on this computer", "hfs"),
]
IMAGES = {
    "disk8": Path("/Volumes/usb/old/all.dmg"),
    "disk9": Path("/Volumes/photos/all.sparsebundle"),
    "disk12": Path("/Volumes/image on usb/inner.dmg"),
    "disk14": Path("/Users/me/x.dmg"),
}


@pytest.fixture
def mounts(monkeypatch):
    monkeypatch.setattr(mounted_disks, "_ask_for_disks", lambda: MOUNTS)
    monkeypatch.setattr(mounted_disks, "SECONDS_TO_REMEMBER", 0)
    monkeypatch.setattr(mounted_disks, "_physical_disks_of_containers", lambda: {"disk3": "disk0", "disk5": "disk4", "disk10": "disk9"})
    monkeypatch.setattr(mounted_disks, "_files_of_images", lambda: IMAGES)
    monkeypatch.setattr(mounted_disks.sys, "platform", "darwin")
    monkeypatch.setattr(os.path, "realpath", str)


def test_which_folders_are_on_one_disk(mounts):
    def key(folder: str, is_there: bool = True) -> str:
        return disk_behind(Path(folder), is_there).key

    assert key("/Users/me") == key("/System/Volumes/Data/x") and disk_behind(Path("/Users/me"), True).is_this_computer
    assert key("/Volumes/usb/a") == key("/Volumes/usb too/b") == key("/Volumes/second part") == "disk:disk4"  # three volumes of one disk
    assert key("/Volumes/stick") == "disk:disk6" and disk_behind(Path("/Volumes/stick/x"), True).name == "stick"
    assert key("/Volumes/photos/x") == key("/Volumes/music") == "machine:nas" != key("/Volumes/nfs")
    # Not connected: only the name tells.
    assert key("/Volumes/old/a", False) == key("/Volumes/old/b", False) == "volume:/Volumes/old" and disk_behind(Path("/Volumes/old/a"), False).name == "old"
    assert key("/media/me/old/a", False) == "volume:/media/me/old" and key("/mnt/old/a", False) == "volume:/mnt/old"
    assert key("/Volumes/usb/folder that is gone", False) == "disk:disk4"  # its disk is there
    assert key("/data/mounted here/x", False) == "path:/data/mounted here/x"  # not on this computer: else, it would be there


def test_volumes_that_only_look_like_disks(mounts):
    """What Time Machine has saved, and what is in a disk image, is gone together with the disk that it is on."""

    def disk(folder: str, is_there: bool = True) -> DiskBehind:
        return disk_behind(Path(folder), is_there)

    assert disk("/Volumes/.timemachine/1/2026-12-24-120000.backup/x").key == disk("/Volumes/usb").key
    assert disk("/Volumes/com.apple.TimeMachine.localsnapshots/today/x").is_this_computer
    for folder in ("/Volumes/image on usb/x", "/Volumes/image in an image/x"):
        assert disk(folder) == disk("/Volumes/usb") and disk(folder, is_there=False) == disk("/Volumes/usb")
    assert disk("/Volumes/image on the nas/x") == disk("/Volumes/photos")
    assert disk("/Volumes/image on this computer/x") == disk("/Volumes/image on this computer/gone", False) == disk("/Users/me")


def test_volumes_on_one_disk(mounts):
    names = ["second part", "usb", "usb too"]
    images = ["image in an image", "image on usb"]
    saved = Path("/Volumes/.timemachine/1/2026-12-24-120000.backup")
    assert volumes_on(disk_behind(Path("/Volumes/usb"), True)) == [saved, *(Path("/Volumes") / name for name in [*images, *names])]
    assert volumes_on(disk_behind(Path("/Volumes/music"), True)) == [Path(f"/Volumes/{name}") for name in ("image on the nas", "music", "photos")]


def test_volumes_that_are_not_mounted_on_a_mac(monkeypatch):
    """As `diskutil list -plist` describes them. Only those with a "MountPoint" can be looked at."""
    monkeypatch.setattr(mounted_disks.sys, "platform", "darwin")
    disks = [
        {
            "DeviceIdentifier": "disk4",
            "Content": "GUID_partition_scheme",
            "Partitions": [
                {"Content": "EFI", "DeviceIdentifier": "disk4s1", "Size": 209715200, "VolumeName": "EFI"},
                {"Content": "Microsoft Basic Data", "DeviceIdentifier": "disk4s2", "Size": 10**9, "VolumeName": "DATA", "MountPoint": "/Volumes/DATA"},
                {"Content": "Apple_APFS", "DeviceIdentifier": "disk4s3", "Size": 10**9},
                {"Content": "Linux Filesystem", "DeviceIdentifier": "disk4s4", "Size": 5 * 10**11},
                {"Content": "Microsoft Basic Data", "DeviceIdentifier": "disk4s5", "Size": 2 * 10**9, "VolumeName": "ejected"},
            ],
        },
        {
            "DeviceIdentifier": "disk5",
            "APFSPhysicalStores": [{"DeviceIdentifier": "disk4s3"}],
            "APFSVolumes": [
                {"DeviceIdentifier": "disk5s1", "Size": 10**9, "CapacityInUse": 3 * 10**8, "VolumeName": "locked"},
                {"DeviceIdentifier": "disk5s2", "Size": 10**9, "CapacityInUse": 10**8, "VolumeName": "open", "MountPoint": "/Volumes/open"},
                {"DeviceIdentifier": "disk5s3", "Size": 10**9, "CapacityInUse": 10**8, "VolumeName": "Preboot"},
            ],
            "Partitions": [],
        },
        {"DeviceIdentifier": "disk6", "Content": "GUID_partition_scheme", "Partitions": [{"DeviceIdentifier": "disk6s1", "Size": 1, "VolumeName": "of another disk"}]},
    ]
    monkeypatch.setattr(mounted_disks, "_all_disks_of_a_mac", lambda: disks)
    assert volumes_not_mounted_on(DiskBehind("disk:disk4", "x")) == ["Linux Filesystem (500.0 GB)", "ejected (2.0 GB)", "locked (300.0 MB)"]
    assert volumes_not_mounted_on(DiskBehind("machine:nas", "nas")) == volumes_not_mounted_on(DiskBehind("volume:/Volumes/old", "old")) == []


def test_volumes_that_are_not_mounted_on_linux(tmp_path, monkeypatch):
    monkeypatch.setattr(mounted_disks.sys, "platform", "linux")
    monkeypatch.setattr(mounted_disks, "_LINUX_DEVICES", tmp_path / "block")
    monkeypatch.setattr(mounted_disks, "_LINUX_DETAILS", tmp_path / "udev")
    monkeypatch.setattr(mounted_disks, "_mounts", lambda: [("/dev/sdb2", "/media/me/DATA", "exfat"), ("//nas/photos", "/mnt/nas", "cifs")])
    parts = {
        "sdb1": "E:ID_FS_TYPE=vfat\nE:ID_PART_ENTRY_TYPE=C12A7328-F81F-11D2-BA4B-00A0C93EC93B\n",
        "sdb2": "E:ID_FS_TYPE=exfat\nE:ID_FS_LABEL=DATA\n",
        "sdb3": "E:ID_FS_TYPE=ext4\nE:ID_FS_LABEL=old home\n",
        "sdb4": "E:ID_FS_TYPE=crypto_LUKS\n",
        "sdb5": "E:ID_FS_TYPE=crypto_LUKS\n",
        "sdb6": "E:ID_FS_TYPE=swap\n",
    }
    for number, (name, details) in enumerate(parts.items(), start=1):
        files = {"partition": str(number), "dev": f"8:{number}\n", "size": "2000000\n"}
        write_files(tmp_path / "block/sdb" / name, files)
        write_files(tmp_path / "udev", {f"b8:{number}": f"S:disk/by-id/x\n{details}"})
        (tmp_path / "block/sdb" / name / "holders").mkdir()
    (tmp_path / "block/sdb/sdb5/holders/dm-0").touch()  # it was opened
    assert volumes_not_mounted_on(DiskBehind("disk:sdb", "x")) == ["old home (1.0 GB)", "crypto_LUKS (1.0 GB)"]


def test_names_of_machines():
    addresses = ["//me@NAS._smb._tcp.local/photos", "//nas.local/x", "nas:/volume1", "ssh://me@nas:22", "me@nas:/x", "smb://NAS/x"]
    assert {machine_name(address) for address in addresses} == {"nas"}
    assert machine_name("ssh://[fe80::1]:22") == "[fe80::1]" and machine_name("//DOMAIN;me@10.0.0.9/x") == "10.0.0.9"
    for odd in ("", "//", "//me@[bad/x", "ssh://[]", "//%20]x//", ":", "@", "ssh://nas[me@]"):  # nobody can know what is mounted somewhere
        assert isinstance(machine_name(odd), str)


def test_answer_of_diskutil(monkeypatch):
    disks = [
        {"DeviceIdentifier": "disk0", "Partitions": [{"DeviceIdentifier": "disk0s2"}]},
        {"DeviceIdentifier": "disk3", "APFSPhysicalStores": [{"DeviceIdentifier": "disk0s2"}], "APFSVolumes": []},
    ]
    monkeypatch.setattr(subprocess, "run", lambda command, **options: subprocess.CompletedProcess(command, 0, stdout=plistlib.dumps({"AllDisksAndPartitions": disks})))
    assert mounted_disks._ask_diskutil(-1) == disks
    monkeypatch.setattr(subprocess, "run", lambda command, **options: subprocess.CompletedProcess(command, 0, stdout=b"Unable to run"))
    assert mounted_disks._ask_diskutil(-2) == [] and mounted_disks._ask_hdiutil(-2) == {}
    monkeypatch.setattr(mounted_disks, "_all_disks_of_a_mac", lambda: disks)
    assert mounted_disks._physical_disks_of_containers() == {"disk3": "disk0"}


def test_disk_images_of_a_mac(monkeypatch):
    images = [
        {"image-path": "/Users/me/x.dmg", "system-entities": [{"dev-entry": "/dev/disk8"}, {"dev-entry": "/dev/disk8s1", "mount-point": "/Volumes/x"}]},
        {"image-path": "/Volumes/usb/y.sparsebundle", "system-entities": [{"content-hint": "nothing"}, {"dev-entry": "/dev/disk10s2"}]},
    ]
    monkeypatch.setattr(subprocess, "run", lambda command, **options: subprocess.CompletedProcess(command, 0, stdout=plistlib.dumps({"images": images})))
    assert mounted_disks._ask_hdiutil(-3) == {"disk8": Path("/Users/me/x.dmg"), "disk10": Path("/Volumes/usb/y.sparsebundle")}


def test_disks_of_linux(monkeypatch, tmp_path):
    devices = tmp_path / "devices"
    for disk in ("sda/sda1", "sda/sda2", "nvme0n1/nvme0n1p1", "dm-0/slaves"):
        (devices / disk).mkdir(parents=True)
        if "/s" not in disk[3:] or disk.startswith("sda"):
            (devices / disk / "partition").write_text("1")
    (tmp_path / "class").mkdir()
    for place in ("sda", "sda/sda1", "sda/sda2", "nvme0n1", "nvme0n1/nvme0n1p1", "dm-0"):
        (tmp_path / "class" / place.split("/")[-1]).symlink_to(devices / place)
    (devices / "dm-0/slaves/sda2").symlink_to(devices / "sda/sda2")
    monkeypatch.setattr(mounted_disks, "_LINUX_DEVICES", tmp_path / "class")
    monkeypatch.setattr(mounted_disks.sys, "platform", "linux")
    (devices / "loop0/loop0p1").mkdir(parents=True)
    (devices / "loop0/loop0p1/partition").write_text("1")
    (devices / "loop0/loop").mkdir()
    (devices / "loop0/loop/backing_file").write_text("/mnt/usb/all of it.img\n")
    for place in ("loop0", "loop0/loop0p1"):
        (tmp_path / "class" / place.split("/")[-1]).symlink_to(devices / place)
    assert mounted_disks._image_file("/dev/loop0p1") == mounted_disks._image_file("/dev/loop0") == Path("/mnt/usb/all of it.img")
    assert mounted_disks._image_file("/dev/sda1") is mounted_disks._image_file("tank/photos") is mounted_disks._image_file("//me@nas/x") is None
    names = {device: mounted_disks._physical_disk(device) for device in ("/dev/sda1", "/dev/dm-0", "/dev/nvme0n1p1", "/dev/sda", "tank/photos")}
    assert names == {"/dev/sda1": "sda", "/dev/dm-0": "sda", "/dev/nvme0n1p1": "nvme0n1", "/dev/sda": "sda", "tank/photos": "tank"}


# --- what would be lost ------------------------------------------------------------------------


@pytest.fixture
def on_disk(monkeypatch) -> dict[str, str]:
    """root name -> name of the disk that it is said to be on. The others are on a disk of their own."""
    disks: dict[str, str] = {}

    def behind(root) -> DiskBehind:
        name = disks.get(root.name, f"disk of {root.name}")
        return DiskBehind(name, name, is_machine=name.startswith("nas"))

    monkeypatch.setattr(disk_risks, "_disk_behind_root", behind)
    return disks


def scan(db, tmp_path: Path, **roots: dict[str, str]) -> None:
    for name, files in roots.items():
        write_files(tmp_path / name, files)
        scan_tree(db, tmp_path / name, name)


def losses(db) -> dict[str, tuple[int, int]]:
    return {risk.name: (risk.only_here, risk.only_here_bytes) for risk in what_if_disks_die(db)}


def test_copy_on_the_same_disk_is_no_backup(db, tmp_path, on_disk):
    on_disk.update(photos="nas", copy="nas")
    scan(db, tmp_path, photos={"a": "aa", "b": "bbb", "empty": ""}, copy={"a": "aa", "twice": "aa"}, usb={"b": "bbb", "c": "c"})
    assert losses(db) == {"nas": (1, 2), "disk of usb": (1, 1)}
    assert [file.location.label for file in files_only_on(db, "nas")] == ["photos:a", "copy:a", "copy:twice"]
    assert len(files_only_on(db, "nas", limit=2)) == 2
    risks = what_if_disks_die(db)
    assert describe_risks(risks) == "2 disks hold something that exists nowhere else. The most is on nas: 1 content (2 B)."
    assert (risks[0].roots, risks[0].contents, risks[0].is_connected) == (("copy", "photos"), 2, True) and doubts_about_risks(db, risks) == []
    with pytest.raises(HashtrailError, match="no disk named 'x'. There is: disk of usb, nas"):
        files_only_on(db, "x")
    on_disk.update(photos="nas", copy="nas 2")
    assert losses(db) == {"nas 2": (0, 0), "nas": (0, 0), "disk of usb": (1, 1)}
    assert "one and the same machine under two names" in doubts_about_risks(db, what_if_disks_die(db))[0]


def test_files_whose_only_backup_is_on_the_same_disk(db, tmp_path, on_disk):
    """"Files without backup" counts a copy in any other root. But if that is on the same disk, it isn't good news."""
    on_disk.update(photos="nas", copy="nas", music="nas")
    scan(db, tmp_path, photos={"a": "aa", "b": "bbb", "c": "c", "empty": ""}, copy={"a": "aa", "c": "c"}, music={"x": "x"}, usb={"b": "bbb", "x": "x"})
    photos = require_root(db, "photos")
    assert files_without_copy_in_other_roots(db, photos) == []
    [doubt] = doubts_about_same_disk(db, photos)
    assert doubt.startswith("2 files of photos only have copies on the same machine (nas), in copy, music. If that breaks, both are gone.")
    assert doubts_about_same_disk(db, photos, ["copy"])[0].startswith("2 files of photos only have copies on the same machine (nas), in copy. ")
    assert doubts_about_same_disk(db, photos, ["usb"]) == []  # nas doesn't matter for this answer
    assert doubts_about_same_disk(db, require_root(db, "usb")) == doubts_about_same_disk(db, require_root(db, "music")) == []
    on_disk.update(photos="disk 1", copy="disk 1")
    write_files(tmp_path / "usb", {"c": "c"})
    scan_tree(db, tmp_path / "usb", "usb")
    assert doubts_about_same_disk(db, photos)[0].startswith("1 file of photos only has a copy on the same disk, in copy.")
    write_files(tmp_path / "usb", {"a": "aa"})
    scan_tree(db, tmp_path / "usb", "usb")
    assert doubts_about_same_disk(db, photos) == []


def test_disks_that_nobody_has_scanned_for_a_long_time(db, tmp_path, on_disk):
    """After two years in a drawer, nobody knows whether everything is still there."""
    scan(db, tmp_path, a={"1": "1"}, b={"1": "1"})
    let_days_pass(db, 800)
    scan_tree(db, tmp_path / "b", "b")
    risks = what_if_disks_die(db)
    day = format_day((datetime.now(timezone.utc) - timedelta(days=800)).isoformat())  # the local date. The catalog has UTC, so the day can be another one
    assert {risk.name: format_day(risk.last_scan) == day for risk in risks} == {"disk of a": True, "disk of b": False}
    assert describe_risks(risks).startswith("Whichever disk breaks")
    assert doubts_about_risks(db, risks) == [
        f"No scan has looked at all of this for a long time: a (last scan {day}). Nobody knows what is new, changed or gone there."
    ]
    # Of the roots on a disk, the one counts whose last scan was the longest time ago. A scan of a part is better than nothing.
    on_disk.update(a="x", b="x")
    assert [format_day(risk.last_scan) for risk in what_if_disks_die(db)] == [day]
    db.execute("UPDATE scan SET subtree = 'part' WHERE root_id = (SELECT id FROM root WHERE name = 'a')")
    assert [format_day(risk.last_scan) for risk in what_if_disks_die(db)] == [day]
    db.execute("UPDATE scan SET status = 'cancelled' WHERE root_id = (SELECT id FROM root WHERE name = 'a')")
    assert [risk.last_scan for risk in what_if_disks_die(db)] == [None]


def test_what_does_not_count_as_a_copy(db, tmp_path, on_disk):
    scan(db, tmp_path, a={name: name for name in "1234"}, b={"@Recycle/2": "2"}, c={"3": "3"})
    db.execute("UPDATE root SET excludes = '{}'")
    (tmp_path / "list").write_text(f"{sha256('1').hex()}  /old/1\n")
    import_manifests(db, "old", [tmp_path / "list"], "/old")
    db.execute("INSERT INTO unreadable SELECT id, '3', 'broken' FROM root WHERE name = 'c'")
    assert losses(db)["disk of a"] == (4, 4) and "old" not in str(what_if_disks_die(db))


def test_what_could_not_be_read_may_be_only_there(db, tmp_path, on_disk):
    scan(db, tmp_path, a={"1": "1"}, b={"1": "1"})
    risks = what_if_disks_die(db)
    assert describe_risks(risks).startswith("Whichever disk breaks") and doubts_about_risks(db, risks) == []
    db.executemany("INSERT INTO unreadable SELECT id, ?, ? FROM root WHERE name = 'a'", [("2", "Input/output error"), ("3", "only in the cloud, not on this Mac")])
    [doubt] = doubts_about_risks(db, risks)  # what is only in the cloud isn't gone with the disk
    assert doubt.startswith("1 file or folder of a could not be read") and doubts_about_risks(db, risks, "disk of a") == [doubt]
    assert doubts_about_risks(db, risks, "disk of b") == []


def test_only_one_disk_and_none(db, tmp_path):
    assert describe_risks(what_if_disks_die(db)) == "Nothing was scanned yet."
    with pytest.raises(HashtrailError, match="Nothing was scanned yet"):
        files_only_on(db, "x")
    scan(db, tmp_path, a={"1": "1"}, b={"1": "1"})  # really on one disk
    [risk] = what_if_disks_die(db)
    assert set(risk.roots) == {"a", "b"} and "If that breaks, all of it is gone." in describe_risks([risk])


def test_same_folder_reached_in_two_ways_is_one_disk(db, tmp_path, on_disk, monkeypatch):
    scan(db, tmp_path, ssh={"1": "1"}, share={"1": "1"}, usb={"2": "2"})
    monkeypatch.setattr(disk_risks, "find_lookalike_pairs", lambda db: [("share", "ssh")])
    assert {risk.roots for risk in what_if_disks_die(db)} == {("share", "ssh"), ("usb",)}
    assert losses(db)["disk of share"] == (1, 1)


def test_disks_that_are_not_connected(db, tmp_path, on_disk):
    (tmp_path / "disks").mkdir()
    write_files(tmp_path / "disks/usb", {"1": "1", "2": "2"})
    scan_tree(db, tmp_path / "disks/usb", "usb")
    scan(db, tmp_path, a={"1": "1"})
    unplug(tmp_path / "disks/usb")
    risks = what_if_disks_die(db)
    assert losses(db)["disk of usb"] == (1, 1) and [risk.is_connected for risk in risks if risk.name == "disk of usb"] == [False]
    assert "not connected, so nobody can tell" in doubts_about_risks(db, risks)[0]


@pytest.mark.parametrize("seed", range(20))
def test_against_breaking_each_disk(db, tmp_path, on_disk, seed):
    """Let each disk break, and see what is really gone."""
    rng = random.Random(seed)
    names = "abcdef"[: rng.randint(2, 6)]
    files = {name: {str(number): f"content {rng.randrange(15)}" for number in range(rng.randint(1, 9))} for name in names}
    on_disk.update({name: rng.choice(["x", "y", "z"]) for name in names})
    scan(db, tmp_path, **files)
    for risk in what_if_disks_die(db):
        left = {text for name in names if on_disk[name] != risk.name for text in files[name].values()}
        gone = {text for name in names if on_disk[name] == risk.name for text in files[name].values()} - left
        assert (risk.only_here, risk.only_here_bytes) == (len(gone), sum(map(len, gone)))
        listed = {file.location.label for file in files_only_on(db, risk.name)}
        assert listed == {f"{name}:{path}" for name in names if on_disk[name] == risk.name for path, text in files[name].items() if text in gone}


def test_command(tmp_path, on_disk):
    def run(*arguments):
        result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), *arguments], env={"COLUMNS": "250"})
        assert result.exit_code == 0, result.output
        return result.stdout

    for name, files in {"a": {"1": "1", "2": "2"}, "b": {"1": "1"}}.items():
        write_files(tmp_path / name, files)
        run("scan", str(tmp_path / name))
    assert "1 disk holds something that exists nowhere else" in run("disks") and "hashtrail disks 'disk of a'" in run("disks")
    assert {row["disk"]: row["only_there"] for row in json.loads(run("disks", "-f", "json"))} == {"disk of a": 1, "disk of b": 0}
    assert "a:2" in run("disks", "disk of a") and "Everything that was scanned on disk of b also exists" in run("disks", "disk of b")
