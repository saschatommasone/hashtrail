"""The key promise of the catalog, tested with random changes.

After every scan the catalog must equal the disk, and every earlier state must still be
readable, no matter what happened in between: files and folders added, edited, moved,
swapped, hard-linked, replaced by each other, with all sorts of names. The same must hold if the
root itself changes: if it is extended to a bigger folder or found in another place, and if scans
are stopped at any moment. And on disks that give the inode numbers of deleted files to new ones.
"""

import contextlib
import os
import random
import shutil
import sqlite3
from pathlib import Path

import pytest

from hashtrail.analysis.changes import ADDED, MOVED, REMOVED, changes_between
from hashtrail.catalog.database import open_catalog
from hashtrail.catalog.files import CatalogFile, current_files_by_folder
from hashtrail.catalog.roots import require_root
from hashtrail.paths import join
from hashtrail.scan.results import ScanCancelled

from helpers import FIXED_MTIME, catalog_state, disk_state, scan_tree, sha256, simulate_inodes, write_files

NAMES = ["a", "b", "Übung", "naïve [x]", "c d", "-dash", "e.txt", "back\\slash", "new\nline", "%_", "ß", "日本", "'q\"", "#x"]


@pytest.mark.parametrize("seed", range(25))
def test_catalog_equals_the_disk_after_random_changes(db, tmp_path, seed):
    rng = random.Random(seed)
    top = tmp_path / "tree"
    top.mkdir()
    history: list[tuple[int, dict[str, bytes]]] = []  # (scan id, how the disk looked then)

    for _ in range(6):
        for _ in range(rng.randint(1, 12)):
            change_something(rng, top)
        result = scan_tree(
            db, top, allow_mass_removal=True, use_default_excludes=False, verify=rng.random() < 0.25, jobs=rng.choice([1, 4])
        )
        on_disk = disk_state(top)
        assert catalog_state(db, "test") == on_disk

        history.append((result.scan_id, on_disk))
        for scan_id, state in history:
            assert catalog_state(db, "test", after_scan=scan_id) == state

        # Applying the reported changes to an earlier state must lead to the state now.
        old_scan_id, old_state = rng.choice(history)
        changes = changes_between(db, require_root(db, "test").id, old_scan_id, result.scan_id)
        gone = {change.old_path or change.path for change in changes if change.kind in (REMOVED, MOVED)}
        new = {change.path for change in changes if change.kind in (ADDED, MOVED)}
        assert (old_state.keys() - gone) | new == on_disk.keys()


def change_something(rng: random.Random, top: Path) -> None:
    folders = [Path(folder) for folder, _, _ in os.walk(top)]
    files = [Path(folder) / name for folder, _, names in os.walk(top) for name in names]
    new_place = rng.choice(folders) / rng.choice(NAMES)
    actions = ["add", "add in new folder", "add empty", "add copy"]
    if files:
        actions += ["edit", "delete", "move", "touch", "hard link", "symbolic link", "swap", "file becomes folder"]
    if len(folders) > 1:
        actions += ["move folder", "delete folder"]
    action = rng.choice(actions)
    try:
        if action == "add":
            new_place.write_bytes(rng.randbytes(rng.randint(1, 200)))
        elif action == "add in new folder":
            new_place.mkdir()
            (new_place / rng.choice(NAMES)).write_bytes(rng.randbytes(5))
        elif action == "add empty":
            new_place.write_bytes(b"")
        elif action == "add copy":
            new_place.write_bytes(b"always the same")
        elif action == "edit":
            rng.choice(files).write_bytes(rng.randbytes(rng.randint(0, 50)))
        elif action == "delete":
            rng.choice(files).unlink()
        elif action == "move":
            rng.choice(files).rename(new_place)
        elif action == "touch":
            os.utime(rng.choice(files), ns=(1, rng.randint(1, 10**18)))
        elif action == "hard link":
            os.link(rng.choice(files), new_place)
        elif action == "symbolic link":
            os.symlink(rng.choice(files), new_place)
        elif action == "swap":
            first, second = rng.choice(files), rng.choice(files)
            temporary = first.with_name("temporary")
            first.rename(temporary)
            second.rename(first)
            temporary.rename(second)
        elif action == "file becomes folder":
            path = rng.choice(files)
            path.unlink()
            path.mkdir()
            (path / "inner").write_bytes(b"inner")
        elif action == "move folder":
            rng.choice(folders[1:]).rename(new_place)
        elif action == "delete folder":
            shutil.rmtree(rng.choice(folders[1:]))
    except OSError:
        pass  # e.g. a folder can't be moved into itself: then nothing changes this time


@pytest.mark.parametrize("seed", range(60))
def test_catalog_equals_the_disk_while_the_root_changes(db, tmp_path, seed, monkeypatch):
    rng = random.Random(seed)
    disk = ReusingDisk(rng) if seed % 2 else None
    if disk:
        simulate_inodes(monkeypatch, disk.number_of)
    world = tmp_path.resolve() / "world"
    place = Path("Photos/Photos/a")  # of the root in the world; folders of the same name are easily mixed up
    # Files that never change: so it stands out if others are replaced (see has_reliable_inodes in recorder.py).
    write_files(world / place / "stable", {f"{number}.txt": f"stable {number}" for number in range(70)})
    history: list[tuple[int, dict[str, bytes]]] = []

    for step in range(7):
        for _ in range(rng.randint(1, 9)):
            change_without_new_times(rng, world, keep=world / "Photos/Photos/a/stable")
            if disk:
                disk.notice_changes(world)
        if disk and history:
            disk.avoid_invisible_changes(db, world / place)
        options = {"allow_mass_removal": True, "allow_relocation": True, "use_default_excludes": False}
        new_place, action = place, rng.choice(["scan", "verify", "extend", "extend", "stop", "move"])
        if action == "move":
            world = world.rename(tmp_path.resolve() / f"world {step}")
        elif action in ("extend", "stop"):  # a scan that is stopped may be the one that extends the root
            new_place = rng.choice([place, *place.parents])
        top = world / new_place
        if action == "stop":
            moments_left = iter(range(rng.randint(0, 40)))
            with contextlib.suppress(ScanCancelled):
                scan_tree(db, top, should_stop=lambda: next(moments_left, None) is None, **options)
        result = scan_tree(db, top, verify=action == "verify", **options)

        # If the root was extended, its paths are longer now, also those of the past.
        former_folder = "" if new_place == place else f"{place.relative_to(new_place)}/"
        history = [(scan_id, {former_folder + path: content for path, content in state.items()}) for scan_id, state in history]
        place = new_place
        history.append((result.scan_id, disk_state(top)))
        assert catalog_state(db, "test") == disk_state(top)
        assert require_root(db, "test").path == top
        for scan_id, state in history:
            assert catalog_state(db, "test", after_scan=scan_id) == state


@pytest.mark.parametrize("part", range(6))
def test_file_that_is_found_in_a_new_place_is_not_listed_where_it_is_gone(tmp_path, monkeypatch, part):
    """Not even if only a part of the root is scanned, or if the scan is stopped: else, it would look like two copies."""
    found_elsewhere = 0
    for seed in range(part, 60, 6):
        with contextlib.closing(open_catalog(tmp_path / f"{seed}.db")) as db, monkeypatch.context() as patch:
            found_elsewhere += move_files_and_scan_parts(db, tmp_path.resolve() / f"world {seed}", random.Random(seed), patch)
    assert found_elsewhere >= 4  # else, this test would say nothing


def move_files_and_scan_parts(db: sqlite3.Connection, world: Path, rng: random.Random, monkeypatch) -> int:
    """Returns how many files were found in a new place."""
    disk = ReusingDisk(rng) if rng.random() < 0.5 else None
    if disk:
        simulate_inodes(monkeypatch, disk.number_of)
    write_files(world / "stable", {f"{number}.txt": f"stable {number}" for number in range(12)})
    found_elsewhere = 0
    for step in range(8):
        for _ in range(rng.randint(1, 6)):
            change_without_new_times(rng, world, keep=world / "stable")
            if disk:
                disk.notice_changes(world)
        known = current_versions(db) if step else {}
        part = rng.choice([Path(folder) for folder, _, _ in os.walk(world)]) if step else world
        moments_left = iter(range(rng.choice([10, 30, 10_000, 10_000]) if step else 10_000))
        with contextlib.suppress(ScanCancelled):
            scan_tree(db, part, allow_mass_removal=True, use_default_excludes=False, should_stop=lambda: next(moments_left, None) is None)
        listed = current_versions(db)
        for path in listed.keys() - known.keys():
            identity = listed[path].inode, listed[path].mtime_ns, listed[path].sha256
            for other, version in listed.items():
                if other != path and (version.inode, version.mtime_ns, version.sha256) == identity:
                    assert (world / other).is_file(), f"after step {step}, {path} is still listed as {other}, too"
            found_elsewhere += any(identity == (version.inode, version.mtime_ns, version.sha256) for version in known.values())
    return found_elsewhere


def change_without_new_times(rng: random.Random, top: Path, keep: Path) -> None:
    """Like change_something, but many files have the same size and time, so that these can't tell them apart."""
    folders = [Path(folder) for folder, _, _ in os.walk(top) if not Path(folder).is_relative_to(keep)]
    files = [folder / name for folder in folders for name in os.listdir(folder) if (folder / name).is_file()]
    new_place = rng.choice(folders) / rng.choice(["a", "b", "Photos", "x y"])
    actions = ["add"] * 4 + ["add in new folder"] * 2 + ["delete", "move", "replace", "copy", "restore", "move folder", "hard link"]
    action = rng.choice(actions)
    try:
        if action == "add" and not new_place.exists():
            write_files(new_place.parent, {new_place.name: rng.randbytes(2)})
            if rng.random() < 0.5:
                give_unique_time(rng, new_place)
        elif action == "add in new folder":
            new_place.mkdir()
            write_files(new_place, {rng.choice(["a", "b", "Photos"]): rng.randbytes(2)})
        elif files and action == "delete":
            rng.choice(files).unlink()
        elif files and action == "move":
            rng.choice(files).rename(new_place)
        elif files and action == "replace":  # a new file, but with the old name and size, and maybe the old time
            write_files(top.parent, {"new file": rng.randbytes(2)})
            (top.parent / "new file").rename(rng.choice(files))
        elif files and action == "copy" and not new_place.exists():
            shutil.copy2(rng.choice(files), new_place)
        elif action == "restore":  # everything in a folder is replaced with copies, in another place if possible
            folder = rng.choice(folders)
            if not keep.is_relative_to(folder):
                shutil.copytree(folder, top.parent / "backup", copy_function=shutil.copy2)
                shutil.rmtree(folder)
                shutil.copytree(top.parent / "backup", folder if new_place.exists() else new_place, copy_function=shutil.copy2)
        elif files and action == "hard link":
            os.link(rng.choice(files), new_place)
        elif action == "move folder":
            folder = rng.choice(folders)
            if not keep.is_relative_to(folder):
                folder.rename(new_place)
    except OSError:
        pass  # e.g. there is a folder with this name already: then nothing changes this time
    finally:
        shutil.rmtree(top.parent / "backup", ignore_errors=True)


def give_unique_time(rng: random.Random, path: Path) -> None:
    """To the nanosecond, so that no other content will ever have it."""
    os.utime(path, ns=(FIXED_MTIME * 10**9 + rng.getrandbits(50),) * 2)


class ReusingDisk:
    """Gives inode numbers like FAT, ext4 and ZFS: a new file often gets the number of a deleted one."""

    def __init__(self, rng: random.Random):
        self._rng = rng
        self._numbers: dict[int, int] = {}  # real inode -> number
        self._free_numbers: list[int] = []
        self._highest_number = 100

    def number_of(self, inode: int) -> int:
        return self._numbers[inode]

    def notice_changes(self, world: Path) -> None:
        inodes = {path.stat().st_ino for path in world.rglob("*") if path.is_file()}
        for inode in sorted(self._numbers.keys() - inodes):
            self._free_numbers.append(self._numbers.pop(inode))
        for inode in sorted(inodes - self._numbers.keys()):
            self._numbers[inode] = self._free_number()

    def _free_number(self) -> int:
        if self._free_numbers:
            return self._free_numbers.pop(self._rng.randrange(len(self._free_numbers)))
        self._highest_number += 1
        return self._highest_number

    def avoid_invisible_changes(self, db: sqlite3.Connection, top: Path) -> None:
        """Give files other numbers if they seem to be the same as at the last scan, but aren't.

        If path, size, time and number are the same, no scan can notice the change (only a verify can).
        """
        for path, version in current_versions(db).items():
            file = top / path
            if file.is_file():
                details = file.stat()
                seen = (details.st_size, details.st_mtime_ns, self._numbers[details.st_ino])
                if seen == (version.size, version.mtime_ns, version.inode) and sha256(file.read_bytes()) != version.sha256:
                    self._highest_number += 1
                    self._numbers[details.st_ino] = self._highest_number


def current_versions(db: sqlite3.Connection) -> dict[str, CatalogFile]:
    files_by_folder = current_files_by_folder(db, require_root(db, "test").id, "")
    return {join(folder, name): file for folder, files in files_by_folder.items() for name, file in files.items()}
