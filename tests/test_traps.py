"""Is a green answer true, whatever has happened to the disks since the last scan?

test_against_brute_force.py compares the answers right after a scan. Here, something happens after that: a link is left where a
folder was, files change places, a disk appears under the name of another one, a scan is stopped, or a new file gets the inode
number of a deleted one. Then every folder of every root is checked. If hashtrail says that it can be deleted, everything in it
must really be somewhere else, too. Every file that could go must have a copy that stays. And if a content is said to be in
several places now, these must be several files.
"""

import os
import random
import shutil
from collections.abc import Iterable
from contextlib import closing, suppress
from pathlib import Path

import pytest

from hashtrail.analysis.cleanup import plan_cleanup
from hashtrail.analysis.coverage import check_coverage
from hashtrail.analysis.file_history import THERE, sightings_of_content
from hashtrail.catalog.database import open_catalog
from hashtrail.catalog.roots import Root, list_roots
from hashtrail.errors import HashtrailError
from hashtrail.scan.scanner import scan_address

from helpers import FIXED_MTIME, sha256, simulate_inodes

# Each one is another small world. The last ones are there for a reason:
# - 742 and 1252: a file that was moved, and is still found through a link in its old place, would count as its own copy if nobody
#   looked for links.
# - 15467 and 17387: two copies in the list of files that could go once vouched for each other. Now, two checks prevent that, so the
#   test only fails if both are broken: `_roots_behind_a_link` in lookalikes.py and `sort_out_copies_that_go` in cleanup.py.
SEEDS = [*range(124), 742, 1252, 15467, 17387]
TESTS = 8  # that share them
NAMES = ("1", "2", "3", "new")

# What a disk does with inode numbers: they stay, like on a Mac. A new file gets the one of a deleted file, like on FAT. All are
# others after it was mounted again, like on some network disks. Or it has none.
KINDS_OF_NUMBERS = ("fixed", "reused", "others after mounting", "none")


class World:
    """Two disks with files, some of them twice, and what can happen to them. Every method that begins with "event_" is an event."""

    def __init__(self, db, top: Path, seed: int):
        self.db, self.rng = db, random.Random(seed)
        self.disks, self.drawer = [top / "disks/one", top / "disks/two"], top / "drawer"  # where unplugged disks are
        for folder in (*self.disks, self.drawer):
            folder.mkdir(parents=True)
        self.numbers = KINDS_OF_NUMBERS[seed % len(KINDS_OF_NUMBERS)]
        # Like photos of a burst: all files have the same size and date. Only the inode numbers can tell then who is who.
        self.is_burst = self.numbers in ("fixed", "reused") and self.rng.random() < 0.5
        self.history: list[str] = []
        self._number_of: dict[int, int] = {}  # for "reused": real number -> the lowest one that was free
        self._mounted, self._last_date, self._name = 0, FIXED_MTIME, 0
        for _ in range(self.rng.randint(2, 8)):
            self.write(self.disks[0] / self.rng.choice(["", "a", "a/b", "c"]) / self.some_name())
        shutil.copytree(self.disks[0], self.disks[1], dirs_exist_ok=True)

    # --- what there is -------------------------------------------------------------------------

    def folders(self) -> list[Path]:
        """On the connected disks, without those that are reached through a link."""
        disks = [disk for disk in self.disks if disk.is_dir() and not disk.is_symlink()]
        return disks + [path for disk in disks for path in sorted(disk.rglob("*")) if path.is_dir() and not path.is_symlink()]

    def files(self, everywhere: bool = False) -> list[Path]:
        places = [*self.disks, self.drawer] if everywhere else self.disks
        found = [path for place in places if not place.is_symlink() for path in sorted(place.rglob("*"))]
        return [path for path in found if path.is_file() and not path.is_symlink()]

    def some_folder(self) -> Path:
        return self.rng.choice(self.folders() or [self.disks[0]])

    def some_name(self) -> str:
        """If all files have the same date, a new one in the place of another one could not be told apart. So it gets a new name."""
        self._name += 1
        return f"photo {self._name}" if self.is_burst else self.rng.choice(NAMES)

    def inode_of(self, real_number: int) -> int:
        """What the disk says about a file, instead of its real number."""
        if self.numbers == "fixed":
            return real_number
        if self.numbers == "none":
            return 0
        if self.numbers == "others after mounting":
            return real_number * 1000 + self._mounted
        taken = set(self._number_of.values())
        return self._number_of.setdefault(real_number, next(number for number in range(10, 10_000) if number not in taken))

    # --- what can happen -----------------------------------------------------------------------

    def happen(self, event: str = "") -> None:
        """One event, by default any."""
        event = event or self.rng.choice(EVENTS)
        self.history.append(event)
        with suppress(OSError, IndexError, ValueError):  # it isn't possible, e.g. because there are no files
            getattr(self, event)()

    def write(self, file: Path) -> None:
        file.parent.mkdir(parents=True, exist_ok=True)
        if file.is_symlink() or file.is_dir():
            return
        file.write_text(f"text {self.rng.randrange(8)}")
        self._last_date += 0 if self.is_burst else 1
        os.utime(file, (self._last_date, self._last_date))

    def event_new_file(self) -> None:
        self.write(self.some_folder() / self.some_name())

    def event_edit(self) -> None:
        if not self.is_burst:  # without another date, only a verify can notice it
            self.write(self.rng.choice(self.files()))

    def event_delete(self) -> None:
        self.rng.choice(self.files()).unlink()

    def event_new_file_gets_the_number_of_a_deleted_one(self) -> None:
        self.event_delete()
        self.event_new_file()
        self.event_scan()

    def event_another_file_with_the_same_date_in_its_place(self) -> None:
        if self.numbers == "fixed":
            file, new_file = self.rng.choice(self.files()), self.drawer / "for a moment"
            date = file.stat().st_mtime_ns
            new_file.write_text(f"text {self.rng.randrange(8)}")  # before the old one is gone. Else, it gets its number on Linux
            os.utime(new_file, ns=(date, date))
            new_file.replace(file)

    def event_move(self) -> None:
        self._move_to_free_place(self.rng.choice(self.files()))

    def event_hard_link(self) -> None:
        os.link(self.rng.choice(self.files()), self.some_folder() / self.some_name())

    def event_two_files_change_places(self) -> None:
        one, other = self.rng.sample(self.files(), 2)
        one.rename(self.drawer / "for a moment")
        other.rename(one)
        (self.drawer / "for a moment").rename(other)

    def event_copy_folder(self) -> None:
        source, target = self.some_folder(), self.some_folder() / self.some_name()
        if not target.is_relative_to(source) and not target.is_symlink():
            shutil.copytree(source, target, symlinks=True, dirs_exist_ok=True)

    def event_move_folder_and_leave_a_link(self) -> None:
        """Only the new place is scanned after that. So the catalog says that the files are in both."""
        folder = self.rng.choice([folder for folder in self.folders() if folder not in self.disks])
        new_place = self._move_to_free_place(folder)
        folder.symlink_to(new_place)
        self._scan(new_place.parent, steps=10_000)

    def event_move_root_and_leave_a_link(self) -> None:
        folder = self.rng.choice([root.path for root in list_roots(self.db) if root.path not in self.disks])
        if not folder.is_symlink():
            folder.symlink_to(self._move_to_free_place(folder))
            self.event_scan()

    def event_link_instead_of_a_folder(self) -> None:
        folder, target = self.rng.choice([folder for folder in self.folders() if folder not in self.disks]), self.some_folder()
        if not target.is_relative_to(folder):
            shutil.rmtree(folder)
            folder.symlink_to(target)

    def event_link_instead_of_a_file(self) -> None:
        file, target = self.rng.sample(self.files(), 2)
        file.unlink()
        file.symlink_to(target)

    def event_disk_appears_under_the_name_of_the_other_one(self) -> None:
        one, other = self.rng.sample(self.disks, 2)
        other.rename(self.drawer / f"{other.name} {len(self.history)}")
        one.rename(other)
        self._mounted += 1

    def event_unplug(self) -> None:
        disk = self.rng.choice(self.disks)
        disk.rename(self.drawer / f"{disk.name} {len(self.history)}")
        self._mounted += 1

    def event_scan(self) -> None:
        self._forget_free_numbers()
        for disk in self.rng.sample(self.disks, 2):
            parts = [folder for folder in self.folders() if folder.is_relative_to(disk)]
            for part in [disk] if self.rng.random() < 0.6 else self.rng.sample(parts, min(2, len(parts))):
                self._scan(part, steps=self.rng.choice([3, 8, 15, 10_000, 10_000, 10_000]))

    def _scan(self, folder: Path, steps: int) -> None:
        """It is stopped after so many steps."""
        left = iter(range(steps))
        with suppress(HashtrailError):  # e.g. the folder contains another root, or many files are gone
            scan_address(self.db, str(folder), allow_mass_removal=True, should_stop=lambda: next(left, None) is None)

    def _move_to_free_place(self, path: Path) -> Path:
        place = self.some_folder() / self.some_name()
        if os.path.lexists(place) or place.is_relative_to(path):
            raise FileExistsError(place)
        return path.rename(place)

    def _forget_free_numbers(self) -> None:
        in_use = {file.stat().st_ino for file in self.files(everywhere=True)}
        self._number_of = {real: number for real, number in self._number_of.items() if real in in_use}


EVENTS = [name for name in dir(World) if name.startswith("event_")]


def folders_in_catalog(db, root: Root) -> set[str]:
    """All folders of a root that hold files, or once did, and those above them."""
    folders = {""}
    for (path,) in db.execute("SELECT path FROM folder WHERE root_id = ?", (root.id,)):
        while path:
            folders.add(path)
            path = path.rpartition("/")[0]
    return folders


def contents(files: Iterable[Path]) -> set[str]:
    return {file.read_text() for file in files}


@pytest.mark.parametrize("part", range(TESTS))
def test_every_green_answer_is_true(tmp_path, monkeypatch, part):
    green_answers = files_that_could_go = 0
    for seed in SEEDS[part::TESTS]:
        with closing(open_catalog(tmp_path / f"catalog {seed}.db")) as db, monkeypatch.context() as patch:
            world = World(db, tmp_path / str(seed), seed)
            simulate_inodes(patch, world.inode_of)
            world.event_scan()
            world.happen(EVENTS[seed // len(KINDS_OF_NUMBERS) % len(EVENTS)])  # each one on each kind of disk
            for _ in range(world.rng.randint(0, 3)):
                world.happen()
            real_place = {file: Path(os.path.realpath(file)) for file in world.files(everywhere=True)}
            for text in contents(real_place):
                places = [place.location.disk_path for place in sightings_of_content(db, sha256(text)) if place.state == THERE]
                is_true = contents(places) <= {text} and len(set(map(os.path.realpath, places))) == len(places)
                assert is_true, f"seed {seed}, {text} is not in {places} ({world.numbers} numbers), after {world.history}"
            for root in list_roots(db):
                for folder in sorted(folders_in_catalog(db, root)):
                    where = f"seed {seed}, {root.name}:{folder} ({world.numbers} numbers), after {world.history}"
                    with suppress(HashtrailError):  # e.g. it doesn't exist anymore
                        if check_coverage(db, root, folder).tone == "good":
                            green_answers += 1
                            top = Path(os.path.realpath(root.path / folder))
                            inside = {file for file, place in real_place.items() if place.is_relative_to(top)}
                            assert contents(inside) <= contents(real_place.keys() - inside), where
                    with suppress(HashtrailError):
                        plan = plan_cleanup(db, root, folder, also_inside=True)
                        files_that_could_go += len(plan.files)
                        gone = {Path(os.path.realpath(file.file_on_disk)) for file in plan.files}
                        assert contents(real_place) == contents(file for file, place in real_place.items() if place not in gone), where
    assert green_answers >= 10 and files_that_could_go >= 30  # else, this test would say nothing
