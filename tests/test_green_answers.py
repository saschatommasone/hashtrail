"""Is good news always true? For every question that hashtrail answers with "all is well", not only for the check of a folder.

Each test makes a small world of a few disks at random, and lets things happen: files are changed, moved, deleted and copied, disks can't read them
anymore, or change them silently, scans are stopped or refused, disks are unplugged. Then every question is asked. Whenever the answer is good, and no
doubt is mentioned, it is compared with what is really on the disks. (test_traps.py does the same for the check of a folder, with links, inode
numbers and disks that change places.)

What nobody can know is left out: changes since the last scan, if the answer is about the last scans, and damage since the last verify.
"""

import os
import random
import shutil
from collections import Counter
from contextlib import closing, suppress
from pathlib import Path

import pytest

from hashtrail.analysis import disk_risks, synced_folders
from hashtrail.analysis.backup_checks import files_without_copy_in_other_roots, find_lost_contents
from hashtrail.analysis.blind_spots import doubts_about_backups, doubts_about_copies, doubts_about_losses, doubts_about_whole_folders
from hashtrail.analysis.cleanup import plan_cleanup
from hashtrail.analysis.comparing import compare_folders
from hashtrail.analysis.copying import plan_copying
from hashtrail.analysis.coverage import check_coverage, check_outside_folder
from hashtrail.analysis.damage import find_damaged_files
from hashtrail.analysis.discarding import mark_as_discarded, plan_discarding
from hashtrail.analysis.disk_risks import doubts_about_risks, doubts_about_same_disk, what_if_disks_die
from hashtrail.analysis.duplicates import find_duplicates
from hashtrail.analysis.file_history import THERE, sightings_of_content
from hashtrail.analysis.outside import read_outside_folder
from hashtrail.analysis.retiring import plan_retiring
from hashtrail.analysis.similar_folders import find_similar_folders
from hashtrail.catalog.database import open_catalog
from hashtrail.catalog.roots import get_root, list_roots
from hashtrail.errors import HashtrailError
from hashtrail.importing.manifest import import_manifests
from hashtrail.mounted_disks import DiskBehind
from hashtrail.scan.excludes import ExcludeRules, can_be_gone_tomorrow
from hashtrail.scan.results import ScanCancelled
from hashtrail.scan.scanner import scan_address

from helpers import FIXED_MTIME, let_days_pass, sha256

SEEDS = range(32)
TESTS = 8  # that share them
ROOTS = ("laptop", "nas", "usb", "imac")  # the last one is another computer, on a network disk
FOLDERS = ("", "a", "a/b", "c", "Dropbox", ".cache")
NAMES = ("1", "2", "3", "4", "x.raw")
TEXTS = tuple(f"text {number}" for number in range(9))  # all with the same size, so that it gives no hints
CONTAINERS = tuple(text.ljust(512) for text in TEXTS)  # as big as the container of an encrypted disk can be (see touched_files.py)

pytestmark = pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")


class World:
    """Some roots, what is really in them, and what can happen to them. Every method that begins with "event_" is an event."""

    def __init__(self, db, top: Path, seed: int):
        self.db, self.top, self.rng = db, top, random.Random(seed)
        # If somebody changes a container and it keeps its date, the new content is what matters. Another file is just damaged then.
        self.are_containers = seed % 2 == 1
        self.texts = CONTAINERS if self.are_containers else TEXTS
        self.roots = ROOTS[: self.rng.randint(2, 4)]
        self.disk_of = {name: self.rng.choice([name, name, "big disk"]) for name in self.roots}
        self.unplugged: set[str] = set()
        self.not_seen: set[str] = set()  # roots that were changed since their last scan (also if that was stopped: then hashtrail has to say so)
        self.damaged: dict[Path, str] = {}  # files that are not as they were saved -> what should be in them
        self.unreadable: dict[Path, str] = {}  # files that the disk can't read anymore -> what is in them
        self.unnoticed: dict[Path, str] = {}  # those of both kinds that no verify has seen yet. An ordinary scan doesn't read unchanged files
        self.discarded: set[bytes] = set()  # nobody has to miss these contents, but no answer may be good because of that without saying so
        self.unknowable: set[Path] = set()  # those that can't be read, and were moved before anybody has tried: a scan recognises them by their number
        self.good: Counter[str] = Counter()  # how often the answers to each question were good, so that they were compared with the truth
        self.saved: set[str] = set()  # the contents that somebody has saved. The others are only damage, and nobody misses them
        self.history: list[str] = []
        self._last_date = FIXED_MTIME
        for name in self.roots:
            self.place_of(name).mkdir(parents=True)
            for _ in range(self.rng.randint(1, 5)):
                self.write(self.some_place(name))
        for name in self.roots:
            if self.rng.random() < 0.6:
                self.copy_all_to(name)
            self.scan(name, "complete" if self.rng.random() < 0.8 else "")

    # --- what is really there ------------------------------------------------------------------

    def place_of(self, root: str) -> Path:
        """An unplugged disk is somewhere else, but it still has its files."""
        return self.top / ("drawer" if root in self.unplugged else "disks") / root

    def files(self, root: str) -> list[Path]:
        return sorted(path for path in self.place_of(root).rglob("*") if path.is_file())

    def connected(self) -> list[str]:
        return [name for name in self.roots if name not in self.unplugged]

    def real(self, root: str, folder: str = "") -> dict[str, str]:
        """{path in the root: its content} for all files in the folder, without clutter, also if the disk can't read them anymore."""
        paths = {file.relative_to(self.place_of(root)).as_posix(): file for file in self.files(root)}
        clutter = ExcludeRules()
        return {
            path: self.unreadable.get(file) or file.read_text()
            for path, file in paths.items()
            if (not folder or path.startswith(f"{folder}/")) and not clutter.matches_any_part(path)
        }

    def that_matter(self, root: str, folder: str = "") -> dict[str, str]:
        """The same, without those that nobody would miss: the disk has damaged them."""
        return {path: text for path, text in self.real(root, folder).items() if self.are_containers or self.place_of(root) / path not in self.damaged}

    def that_last(self, root: str, without: str | None = None) -> set[str]:
        """The contents in a root that somebody can rely on: not what can't be read, not what is in a cache, and not what is in the folder `without`."""
        return {
            text
            for path, text in self.real(root).items()
            if (self.place_of(root) / path not in self.unreadable or self.place_of(root) / path in self.unknowable)
            and not can_be_gone_tomorrow(path)
            and (without is None or (without and not path.startswith(f"{without}/")))
        }

    # --- what can happen -----------------------------------------------------------------------

    def happen(self) -> None:
        event = self.rng.choice(EVENTS)
        self.history.append(event)
        let_days_pass(self.db, 1)  # so that everybody can see whether a file was touched before or after a scan
        with suppress(IndexError, ValueError, FileExistsError, IsADirectoryError, NotADirectoryError):  # it isn't possible, e.g. because there are no files
            getattr(self, event)()

    def some_place(self, root: str) -> Path:
        return self.place_of(root) / self.rng.choice(FOLDERS) / self.rng.choice(NAMES)

    def some_file(self) -> tuple[str, Path]:
        root = self.rng.choice(self.connected())
        return root, self.rng.choice(self.files(root))

    def write(self, file: Path, text: str = "") -> None:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.unlink(missing_ok=True)
        file.write_text(text := text or self.rng.choice(self.texts))
        self.saved.add(text)
        self._last_date += 1
        os.utime(file, (self._last_date, self._last_date))
        self._forget(file)
        self.not_seen.add(file.relative_to(self.top).parts[1])

    def _forget(self, file: Path) -> None:
        for files in (self.damaged, self.unreadable, self.unnoticed):
            files.pop(file, None)
        self.unknowable.discard(file)

    def _rename(self, old: Path, new: Path) -> None:
        old.rename(new)
        for files in (self.damaged, self.unreadable, self.unnoticed):
            for file in [file for file in files if file.is_relative_to(old)]:
                files[new / file.relative_to(old)] = files.pop(file)
        self.unknowable = {file for file in self.unknowable if not file.is_relative_to(old)} | {file for file in self.unnoticed if file.is_relative_to(new)}

    def copy_all_to(self, target: str) -> None:
        source = self.rng.choice([name for name in self.connected() if name != target])
        for file in self.files(source):
            if file not in self.unreadable:
                self.write(self.place_of(target) / file.relative_to(self.place_of(source)), file.read_text())

    def event_new_file(self) -> None:
        self.write(self.some_place(self.rng.choice(self.connected())))

    def event_copy(self) -> None:
        self.copy_all_to(self.rng.choice(self.connected()))

    def event_delete(self) -> None:
        root, file = self.some_file()
        file.unlink()
        self._forget(file)
        self.not_seen.add(root)

    def event_move_folder(self) -> None:
        root = self.rng.choice(self.connected())
        folder = self.place_of(root) / self.rng.choice(FOLDERS[1:])
        target = self.place_of(root) / self.rng.choice(["a", "c", "moved"])
        if folder.is_dir() and not target.exists() and not target.is_relative_to(folder):
            self._rename(folder, target)
            self.not_seen.add(root)

    def event_disk_cannot_read_a_file_anymore(self) -> None:
        """An ordinary scan can't notice that: it doesn't read unchanged files."""
        root, file = self.some_file()
        if file not in self.unreadable:
            self.unreadable[file] = self.unnoticed[file] = file.read_text()
        file.chmod(0)
        self.scan(root, self.rng.choice(["verify", "verify", "complete"]), str(file.parent) if self.rng.random() < 0.3 else "")

    def event_disk_can_read_it_again(self) -> None:
        file = self.rng.choice(sorted(file for file in self.unreadable if file.exists()))
        file.chmod(0o600)
        del self.unreadable[file]
        if file not in self.damaged:
            self.unnoticed.pop(file, None)

    def event_damage(self) -> None:
        """The disk changes a file, without a new date. Or a program does, as with the containers of encrypted disks."""
        root, file = self.some_file()
        self.scan(root, "complete")  # if no scan has ever seen the good file, nobody can know that it is damaged
        let_days_pass(self.db, 1)  # the catalog has whole seconds, so nobody can see that a file was touched right after it was read
        if file not in self.unreadable:
            details = file.stat()
            self.damaged[file] = self.unnoticed[file] = self.damaged.get(file) or file.read_text()
            file.write_text(self.rng.choice([text for text in self.texts if text != self.damaged[file]]))
            os.utime(file, ns=(details.st_atime_ns, details.st_mtime_ns))
            if self.rng.random() < 0.7:
                self.scan(root, "verify")

    def event_unplug(self) -> None:
        root = self.rng.choice(self.connected())
        if root not in self.not_seen:
            (self.top / "drawer").mkdir(exist_ok=True)
            source = self.place_of(root)
            self.unplugged.add(root)
            self._rename(source, self.place_of(root))

    def event_plug_in(self) -> None:
        root = self.rng.choice(sorted(self.unplugged))
        source = self.place_of(root)
        self.unplugged.discard(root)
        self._rename(source, self.place_of(root))

    def event_scan(self) -> None:
        self.scan(self.rng.choice(self.connected()))

    def event_choose_names_to_skip(self) -> None:
        root = self.rng.choice(self.connected())
        self.scan(root, "complete", also_exclude=["*.raw"])

    def event_import_a_list(self) -> None:
        source = self.rng.choice(self.roots)
        lines = [f"{sha256(text).hex()}  /old/{path}" for path, text in self.real(source).items()]
        (self.top / "list").write_text("".join(f"{line}\n" for line in lines) or "x")
        with suppress(HashtrailError):
            import_manifests(self.db, "old list", [self.top / "list"], "/old")

    def event_something_is_discarded_on_purpose(self) -> None:
        """Maybe it is still there, and maybe it is saved again later."""
        root, folder = self.rng.choice(self.names_in_catalog()), self.rng.choice(FOLDERS)
        with suppress(HashtrailError):
            plan = plan_discarding(self.db, f"{root}:{folder}")
            mark_as_discarded(self.db, plan)
            self.discarded |= {content.sha256 for content in plan.contents}

    def event_a_long_time_passes(self) -> None:
        let_days_pass(self.db, self.rng.choice([30, 100, 400]))

    def scan(self, root: str, how: str = "", folder: str = "", **options) -> None:
        """`how`: "complete", "verify" or "stopped"; "" is any of them."""
        how = how or self.rng.choice(["complete", "complete", "verify", "stopped"])
        moments_left = iter(range(self.rng.randint(1, 40) if how == "stopped" else 10**6))
        self.history.append(f"{how} scan of {root}")
        try:
            scan_address(
                self.db,
                folder or str(self.place_of(root)),
                root_name=root,
                verify=how == "verify",
                jobs=1,
                allow_mass_removal=self.rng.random() < 0.7,
                should_stop=lambda: next(moments_left, None) is None,
                **options,
            )
            if how == "verify":
                for file in [file for file in self.unnoticed if file.is_relative_to(folder or self.place_of(root))]:
                    del self.unnoticed[file]
                    self.unknowable.discard(file)
        except (ScanCancelled, HashtrailError):
            self.history.append("(it was not finished)")
        if not folder:
            self.not_seen.discard(root)

    # --- is it true? ---------------------------------------------------------------------------

    def names_in_catalog(self) -> list[str]:
        return [name for name in self.roots if get_root(self.db, name) is not None]

    def folders(self, root: str) -> list[str]:
        """Those that the catalog knows."""
        rows = self.db.execute("SELECT f.path FROM folder AS f JOIN root AS r ON r.id = f.root_id WHERE r.name = ? ORDER BY f.path", (root,))
        return [path for (path,) in rows]

    def assert_that_last_elsewhere(self, root: str, folder: str, without_disk: bool = False) -> None:
        """Everything in the folder must also be in a place where it stays if this folder is deleted."""
        elsewhere: set[str] = set() if without_disk else self.that_last(root, without=folder)
        for other in self.connected():
            if other != root and not (without_disk and self.disk_of[other] == self.disk_of[root]):
                elsewhere |= self.that_last(other)
        for path, text in self.that_matter(root, folder).items():
            assert text in elsewhere, f"{root}:{path} ({text}) is nowhere else"


EVENTS = [name for name in dir(World) if name.startswith("event_")]


def check_folders(world: World) -> None:
    """Can I delete a folder? What has to be copied first? What could go, because a copy stays?"""
    for name in world.connected():
        root = get_root(world.db, name)
        for folder in world.folders(name) if root else []:
            with suppress(HashtrailError):  # there are no files in it
                report = check_coverage(world.db, root, folder)
                if report.tone == "good":
                    world.good["can a folder be deleted"] += 1
                    world.assert_that_last_elsewhere(name, folder)
                target = world.top / "disks" / world.rng.choice([other for other in world.connected() if other != name] or [""])
                plan = plan_copying(world.db, root, folder, target)
                if plan.tone == "good" and not plan.files:
                    world.good["nothing to copy"] += 1
                    world.assert_that_last_elsewhere(name, folder)
            with suppress(HashtrailError):
                for file in plan_cleanup(world.db, root, folder).files:
                    world.good["file that could go"] += 1
                    assert file.file_on_disk != file.stays_on_disk and file.stays_on_disk.is_file()


def check_whole_session(world: World) -> None:
    """Somebody asks about one folder after the other, and then deletes all for which the answer was good. The window remembers what it has said."""
    folders = [(name, folder) for name in world.connected() if get_root(world.db, name) for folder in world.folders(name)]
    world.rng.shuffle(folders)
    could_go, good = [], []
    before = set().union(*(world.that_last(name) & set(world.that_matter(name).values()) for name in world.connected()))
    for name, folder in folders:
        with suppress(HashtrailError):
            report = check_coverage(world.db, get_root(world.db, name), folder, could_go=could_go)
            if report.is_covered:
                could_go.append(report.folder)
            if report.tone == "good":
                good.append((name, folder))
    world.good["several folders one after the other"] += len(good) > 1
    for name, folder in good:
        place = world.place_of(name) / folder
        if place.exists():
            shutil.move(place, world.top / f"deleted {name} {folder.replace('/', ' ')}")
            place.mkdir(parents=True)
    left = set().union(*(world.that_last(name) for name in world.connected()))
    assert before <= left, f"after deleting {good}, these are gone: {before - left}"


def check_card(world: World) -> None:
    """A folder that isn't in the catalog."""
    card = world.top / "card"
    for text in world.rng.sample(world.texts, 3):
        (card / "DCIM").mkdir(parents=True, exist_ok=True)
        (card / "DCIM" / text.strip()).write_text(text)
        report = check_outside_folder(world.db, read_outside_folder(world.db, card.resolve()))
        if report.tone == "good":
            world.good["memory card"] += 1
            assert {file.read_text() for file in card.rglob("text*")} <= set().union(*(world.that_last(name) for name in world.connected()))


def check_backups(world: World) -> None:
    """Which files of a root are in no other one?"""
    for name in world.names_in_catalog():
        root = get_root(world.db, name)
        for others in ([], [world.rng.choice([other for other in world.names_in_catalog() if other != name] or [name])]):
            files = files_without_copy_in_other_roots(world.db, root, others)
            doubts = doubts_about_same_disk(world.db, root, others) + doubts_about_backups(world.db, root, others)
            if files or doubts:
                continue
            world.good["every file has a backup"] += 1
            counted = [other for other in others or world.roots if world.disk_of[other] != world.disk_of[name]]
            contents = set().union(*(world.that_last(other) for other in counted))
            for path, text in world.real(name).items():
                assert text in contents, f"{name}:{path} ({text}) has no backup in {others or 'any root'}"


def check_losses(world: World) -> None:
    """Is anything gone that was there once?"""
    if any(not content.is_discarded for content in find_lost_contents(world.db, include_changed=True)) or doubts_about_losses(world.db):
        return
    world.good["nothing is lost"] += 1
    rows = world.db.execute(
        """
        SELECT DISTINCT c.sha256, f.path
        FROM file_version AS v JOIN folder AS f ON f.id = v.folder_id JOIN content AS c ON c.id = v.content_id
        WHERE v.mtime_ns IS NOT NULL
        """
    )
    ever_seen = {content for content, folder in rows if not can_be_gone_tomorrow(folder)} & {sha256(text) for text in world.saved}
    left = {sha256(text) for name in world.roots for text in world.that_last(name)}
    gone = {text for text in world.texts if sha256(text) in ever_seen - left - world.discarded}
    assert not gone, f"{gone} is lost"


def check_disks(world: World) -> None:
    """What would be gone if a disk broke?"""
    risks = what_if_disks_die(world.db)
    if len(risks) > 1 and not doubts_about_risks(world.db, risks) and not any(risk.only_here for risk in risks):
        world.good["whichever disk breaks"] += 1
        for name in world.names_in_catalog():
            others = [other for other in world.roots if world.disk_of[other] != world.disk_of[name]]
            contents = set().union(*(world.that_last(other) for other in others))
            assert world.that_last(name) <= contents, f"{world.that_last(name) - contents} is only on the disk of {name}"
    for risk in risks:
        with suppress(HashtrailError):
            plan = plan_retiring(world.db, risk.name)
            if plan.tone == "good":
                world.good["disk can go"] += 1
                for name in risk.roots:
                    world.assert_that_last_elsewhere(name, "", without_disk=True)


def check_two_folders(world: World) -> None:
    """Are two folders the same? Is all of one also in the other?"""
    folders = [(name, folder) for name in world.names_in_catalog() for folder in world.folders(name)]

    def really_in(name: str, folder: str) -> dict[str, str]:
        return {path.removeprefix(f"{folder}/"): text for path, text in world.real(name, folder).items()}

    for (name_a, folder_a), (name_b, folder_b) in zip(folders, world.rng.sample(folders, len(folders)), strict=True):
        with suppress(HashtrailError):
            comparison = compare_folders(world.db, get_root(world.db, name_a), folder_a, get_root(world.db, name_b), folder_b)
            if comparison.doubts:
                continue
            in_a, in_b = really_in(name_a, folder_a), really_in(name_b, folder_b)
            places = f"{name_a}:{folder_a} and {name_b}:{folder_b}"
            if comparison.are_same:
                world.good["two folders are the same"] += 1
                assert in_a == in_b, f"{places} are not the same: {in_a}, {in_b}"
            if not comparison.contents_only_in_a:
                world.good["all of one folder is in the other"] += 1
                assert set(in_a.values()) <= set(in_b.values()), f"not all of the first one is in the second one: {places}, {in_a}, {in_b}"
    if not doubts_about_whole_folders(world.db):
        for pair in find_similar_folders(world.db, min_common=1):
            if pair.a_in_b == 1 and "imported list" not in pair.relation:
                world.good["similar folders"] += 1
                in_a, in_b = (really_in(place.root_name, place.path) for place in (pair.folder_a, pair.folder_b))
                assert set(in_a.values()) <= set(in_b.values()), f"{pair.folder_a.label}, {pair.folder_b.label}"


def check_damage(world: World) -> None:
    if find_damaged_files(world.db).tone == "good":
        world.good["no damaged files"] += 1
        assert not world.damaged, f"these files are damaged: {world.damaged}"


def check_places(world: World) -> None:
    """Where else is this file? Which files exist more than once?"""
    for text in world.texts:
        there = [it.location for it in sightings_of_content(world.db, sha256(text), read_again=True) if it.state == THERE]
        assert {place.disk_path.read_text() for place in there} <= {text}
        in_dropbox_there = {place.path for place in there if place.root_name == "imac" and place.path.startswith("Dropbox/")}
        assert not in_dropbox_there & {place.path for place in there if place.root_name != "imac"}, f"what is deleted here is deleted there, too: {there}"
    if not doubts_about_copies(world.db):
        for group in find_duplicates(world.db):
            world.good["duplicates"] += 1
            for place in group.locations:
                if not place.only_in_manifest and not place.is_unreadable:
                    assert sha256(world.real(place.root_name)[place.path]) == group.sha256, place.label


@pytest.mark.parametrize("part", range(TESTS))
def test_good_news_is_always_true(tmp_path, monkeypatch, part):
    good = sum((run_world(tmp_path / str(seed), monkeypatch, seed).good for seed in SEEDS[part::TESTS]), Counter())
    assert len(good) > 3, good  # of about 14 kinds. If hashtrail always had a doubt, this test would say nothing


def run_world(top: Path, monkeypatch, seed: int, events: int = 0) -> World:
    top.mkdir()
    with closing(open_catalog(top / "catalog.db")) as db:
        world = World.__new__(World)
        monkeypatch.setattr(disk_risks, "_disk_behind_root", lambda root: DiskBehind(world.disk_of.get(root.name, root.name), world.disk_of.get(root.name, root.name)))
        monkeypatch.setattr(synced_folders, "is_on_network_disk", lambda folder: folder.name == "imac")
        monkeypatch.setattr("hashtrail.analysis.retiring.volumes_on", lambda disk: [])
        monkeypatch.setattr("hashtrail.analysis.retiring.volumes_not_mounted_on", lambda disk: [])
        world.__init__(db, top, seed)
        try:
            for _ in range(events or world.rng.randint(2, 9)):
                world.happen()
                check_folders(world) if world.rng.random() < 0.2 else None
            check_folders(world)  # it looks at the disks, so it also has to notice what has happened since the last scan
            check_card(world)
            check_places_now = world.not_seen.isdisjoint(world.unplugged)
            if world.rng.random() < 0.3:  # else, there would nearly always be a doubt about damage
                for name in world.connected():
                    world.scan(name, "verify")
            for name in sorted(world.not_seen):
                world.scan(name)
            if check_places_now and not world.unnoticed:
                for check in (check_backups, check_losses, check_disks, check_two_folders, check_damage, check_places):
                    check(world)
            check_whole_session(world)
        except AssertionError as error:
            raise AssertionError(f"seed {seed}: {error}\nWhat has happened: {', '.join(world.history)}") from error
        finally:
            for file in top.rglob("*"):
                if file.is_file() and not os.access(file, os.R_OK):
                    file.chmod(0o600)
    return world
