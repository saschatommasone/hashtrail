"""Every answer that comes from the catalog, compared with plain Python that looks at the rows one by one.

test_against_brute_force.py does that with real folders. Here, the catalogs are made up, row by row. So they also have what real folders on
one disk never have together: imported lists, sizes that nobody knows, files that can't be read, recycle bins, numbers of files that are
negative (see `to_sqlite_integer`) or that several files have, disks with several roots, marks, scans that were stopped, and names that
mean something in SQL.

Nothing here may use a query of hashtrail to find out what is right.
"""

import json
import random
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from itertools import combinations

import pytest

from hashtrail.analysis import blind_spots, coverage, disk_risks, duplicates, wasted_space
from hashtrail.analysis.backup_checks import CHANGED, DAMAGED, DELETED, files_without_copy_in_other_roots, find_lost_contents
from hashtrail.analysis.changes import changes_between
from hashtrail.analysis.comparing import compare_folders
from hashtrail.analysis.coverage import check_coverage
from hashtrail.analysis.discarding import plan_discarding
from hashtrail.analysis.file_history import latest_hash_of_file, sightings_of_content, versions_of_file
from hashtrail.analysis.file_search import FileQuery, find_files
from hashtrail.analysis.rebuilding import folder_states
from hashtrail.analysis.similar_folders import find_similar_folders
from hashtrail.catalog import files as catalog_files
from hashtrail.catalog import lookalikes, scans
from hashtrail.catalog.discards import discarded_content_ids, discarded_hashes, list_discards
from hashtrail.catalog.files import damaged_versions, find_same_file, names_of_same_files, sha256_before_damage
from hashtrail.catalog.lookalikes import find_lookalike_pairs, find_lookalike_roots
from hashtrail.catalog.roots import extend_root, forget_root, require_root, root_summaries
from hashtrail.catalog.scans import last_verify_of_root, unfinished_parts
from hashtrail.catalog.unreadable import SAME_NAME_REASON, count_unreadable, known_but_unreadable, list_unreadable, unreadable_version_ids
from hashtrail.errors import HashtrailError
from hashtrail.export import snapshot_files
from hashtrail.mounted_disks import DiskBehind
from hashtrail.paths import is_within, join
from hashtrail.scan.excludes import can_be_gone_tomorrow
from hashtrail.timestamps import to_utc_text

from helpers import sha256

SEEDS = range(40)  # each one is another catalog

# "-" and "." are sorted before "/", and "0" right after it. "%" and "_" mean something in LIKE.
FOLDERS = ["", "a", "a/b", "a/b/c", "a/bc", "a b", "a-", "a.", "a0", "A", "a%", "a_", "%", "ü", "ü/a", "a/#recycle", "a/#recycle/b", "it's"]
NAMES = ["x", "X", "b", "c", "%", "_", "x y", "ü", "it's", '"', "1"]
TIMES = [10**18, 10**18 + 1, 10**18 + 5000, 2 * 10**18, -(10**18)]
NUMBERS = [None, 1, 2, 3, 4, 5, -1, -2, -3, 2**62]
REASONS = ["Permission denied", "Permission denied", "only in the cloud", SAME_NAME_REASON]
EMPTY = 1  # the id of the content of an empty file


@dataclass(eq=False)
class Version:
    """A row of `file_version`."""

    id: int
    root: str
    folder: str
    name: str
    content: int
    mtime: int | None
    inode: int | None
    links: int | None
    added: int
    removed: int | None = None

    @property
    def path(self) -> str:
        return join(self.folder, self.name)

    @property
    def label(self) -> str:
        return f"{self.root}:{self.path}"


@dataclass
class Scan:
    id: int
    root: str
    subtree: str
    kind: str
    status: str
    started_at: str
    silent_changes: int = 0


@dataclass
class World:
    """What is in the catalog."""

    seed: int
    db: object
    imported: set[str] = field(default_factory=set)
    disk_of: dict[str, int] = field(default_factory=dict)  # root -> number of its disk
    versions: list[Version] = field(default_factory=list)
    scans: list[Scan] = field(default_factory=list)
    sizes: dict[int, int | None] = field(default_factory=dict)
    unreadable: dict[tuple[str, str], str] = field(default_factory=dict)
    marks: list[tuple[int, set[int], bool]] = field(default_factory=list)  # (number, contents, does it still count?)

    @property
    def roots(self) -> list[str]:
        return sorted(self.disk_of)

    @property
    def now(self) -> list[Version]:
        return [version for version in self.versions if version.removed is None]

    @property
    def discarded(self) -> set[int]:
        return {content for _, contents, counts in self.marks if counts for content in contents}

    def after(self, scan_id: int, root: str) -> dict[str, Version]:
        """The files of a root right after a scan."""
        return {it.path: it for it in self.versions if it.root == root and it.added <= scan_id and (it.removed is None or it.removed > scan_id)}

    def is_unreadable(self, version: Version) -> bool:
        return any(
            root == version.root and is_within(version.path, path) and reason != SAME_NAME_REASON for (root, path), reason in self.unreadable.items()
        )

    def scan(self, scan_id: int) -> Scan:
        return next(scan for scan in self.scans if scan.id == scan_id)

    def folders(self) -> list[tuple[str, str]]:
        """All folders with files, and those above them."""
        found = set()
        for version in self.now:
            path = version.folder
            found |= {(version.root, path), (version.root, "")}
            while path:
                found.add((version.root, path))
                path = path.rpartition("/")[0]
        return sorted(found)


def content_hash(content: int) -> bytes:
    return sha256("" if content == EMPTY else f"content {content}")


def make_world(db, seed: int) -> World:
    rng = random.Random(seed)
    world = World(seed, db)
    names = ["one", "two", "three", "o'ne", "%"][: rng.randint(2, 5)]
    world.disk_of = {name: rng.randint(1, 3) for name in names}
    world.imported = {name for name in names[1:] if rng.random() < 0.2}
    scan_count = rng.randint(3, 10)
    scan_id = 0
    for number in range(scan_count):
        scan_id += rng.randint(1, 3)
        started_at = to_utc_text(datetime.now(timezone.utc) - timedelta(days=40 * (scan_count - number)))
        _scan_something(rng, world, scan_id, started_at)
    seen_on_disk = {version.content for version in world.versions if version.mtime is not None}
    world.sizes = {content: rng.choice([5, 5, 5, 1, 700, 10**6]) if content in seen_on_disk or rng.random() < 0.3 else None for content in _contents_of(world)}
    world.sizes[EMPTY] = 0
    for scan in world.scans:
        scan.silent_changes = _count_silent_changes(world, scan)
    for version in rng.sample(world.now, min(len(world.now), rng.randint(0, 3))):
        path = version.path if rng.random() < 0.7 else version.folder
        if path:
            world.unreadable[version.root, path] = rng.choice(REASONS)
    contents = sorted(set(world.sizes) - {EMPTY})
    for number in range(1, rng.choice([0, 0, 1, 3]) + 1):
        world.marks.append((number, set(rng.sample(contents, min(len(contents), rng.randint(1, 3)))), rng.random() < 0.7))
    _write(world)
    return world


def _contents_of(world: World) -> set[int]:
    return {version.content for version in world.versions} | {EMPTY}


def _scan_something(rng: random.Random, world: World, scan_id: int, started_at: str) -> None:
    root = rng.choice(list(world.disk_of))
    kind = "import" if root in world.imported or rng.random() < 0.05 else rng.choice(["scan", "scan", "verify"])
    scan = Scan(scan_id, root, rng.choice(["", "", "", *FOLDERS]), kind, rng.choice(["complete"] * 4 + ["aborted"]), started_at)
    world.scans.append(scan)

    def add(folder: str, name: str, content: int, like: Version | None = None) -> None:
        if any(it.root == root and (it.folder, it.name) == (folder, name) for it in world.now):
            return
        mtime, inode, links = rng.choice(TIMES), rng.choice(NUMBERS), rng.choice([1, 1, 1, 2])
        if like is not None and like.mtime is not None:
            mtime, inode, links = like.mtime, like.inode, like.links
        if kind == "import":
            mtime = inode = links = None
        world.versions.append(Version(len(world.versions) + 1, root, folder, name, content, mtime, inode, links, scan_id))

    def some_content() -> int:
        return rng.choice([EMPTY, *range(2, 16)])

    for version in [it for it in world.now if it.root == root and is_within(it.folder, scan.subtree)]:
        what = rng.random()
        if what < 0.7 or (scan.status == "aborted" and what < 0.8):
            continue
        version.removed = scan_id
        if what < 0.8:  # deleted
            continue
        if what < 0.87:  # moved, and maybe damaged on the way, or by the way
            is_damaged = kind == "verify" and rng.random() < 0.4
            add(rng.choice(FOLDERS), rng.choice([version.name, rng.choice(NAMES)]), some_content() if is_damaged else version.content, like=version)
        elif what < 0.93:  # damaged
            add(version.folder, version.name, some_content(), like=version)
        else:  # saved
            add(version.folder, version.name, some_content())
        if world.now and world.versions[-1].added == scan_id and (last := world.versions[-1]).content == version.content and last.path == version.path:
            world.versions.pop()  # no scan stores the same content in the same place once more
            version.removed = None
    inside = [folder for folder in FOLDERS if is_within(folder, scan.subtree)]
    for _ in range(rng.randint(0, 8)):
        like = rng.choice(world.now) if world.now and rng.random() < 0.5 else None  # a copy, a hard link, or the same file in another root
        add(rng.choice(inside), rng.choice(NAMES), like.content if like else some_content(), like if rng.random() < 0.5 else None)


def _count_silent_changes(world: World, scan: Scan) -> int:
    """How many files such a scan would have reported: another content, although size and time are the same."""

    def is_damaged(new: Version, old: Version) -> bool:
        if old.removed != scan.id or old.root != new.root or old.name != new.name or old.content == new.content:
            return False
        if new.mtime is None or old.mtime != new.mtime or world.sizes[old.content] != world.sizes[new.content]:
            return False
        is_same_one = old.inode == new.inode
        return (scan.kind == "verify" or is_same_one) if old.folder == new.folder else (scan.kind == "verify" and is_same_one and new.inode is not None)

    new_ones = [it for it in world.versions if it.added == scan.id]
    return sum(any(is_damaged(new, old) for old in world.versions) for new in new_ones)


def _write(world: World) -> None:
    """The rows, as they are: no function of hashtrail helps."""
    db = world.db
    root_ids = {name: number for number, name in enumerate(world.disk_of, start=1)}
    for name, number in root_ids.items():  # on other machines: then nothing is ever looked at
        host = None if name in world.imported else f"ssh://machine{number}"
        db.execute("INSERT INTO root (id, name, path, host, created_at) VALUES (?, ?, ?, ?, '')", (number, name, f"/folder{number}", host))
    db.execute("UPDATE used_scan_ids SET highest = ?", (max(scan.id for scan in world.scans),))
    for scan in world.scans:
        stats = json.dumps({"silent_changes": scan.silent_changes})
        row = (scan.id, root_ids[scan.root], scan.subtree, scan.kind, "", scan.status, scan.started_at, scan.started_at, stats)
        db.execute("INSERT INTO scan (id, root_id, subtree, kind, source, status, started_at, finished_at, stats) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", row)
    db.executemany("INSERT INTO content (id, sha256, size) VALUES (?, ?, ?)", ((it, content_hash(it), size) for it, size in world.sizes.items()))
    folder_ids = {}
    for version in world.versions:
        key = version.root, version.folder
        if key not in folder_ids:
            folder_ids[key] = db.execute("INSERT INTO folder (root_id, path) VALUES (?, ?)", (root_ids[version.root], version.folder)).lastrowid
        row = (version.id, folder_ids[key], version.name, version.content, version.mtime, version.inode, version.links, version.added, version.removed)
        db.execute("INSERT INTO file_version VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", row)
    for (root, path), reason in world.unreadable.items():
        db.execute("INSERT INTO unreadable VALUES (?, ?, ?)", (root_ids[root], path, reason))
    for number, contents, counts in world.marks:
        db.execute("INSERT INTO discard VALUES (?, '2026-01-01T00:00:00+00:00', 'test', NULL, ?)", (number, None if counts else "2026-01-02T00:00:00+00:00"))
        db.executemany("INSERT INTO discarded_content VALUES (?, ?, ?, '')", ((number, content_hash(it), world.sizes[it]) for it in contents))
    db.commit()


@pytest.fixture(params=SEEDS)
def world(request, db, monkeypatch) -> World:
    world = make_world(db, request.param)
    pretend_disks(world, monkeypatch)
    # Made-up roots seldom have nearly all files in common.
    monkeypatch.setattr(lookalikes, "MIN_SHARED_FRACTION", [lookalikes.MIN_SHARED_FRACTION, 0.6, 0.3][world.seed % 3])
    return world


def pretend_disks(world: World, monkeypatch) -> None:
    """Some roots are on one disk."""

    def first_roots_on_same_disks(db) -> dict[int, int]:
        ids = {name: require_root(db, name).id for name in world.roots}
        return {number: min(ids[other] for other in ids if world.disk_of[other] == world.disk_of[name]) for name, number in ids.items()}

    for module in (duplicates, wasted_space, blind_spots):
        monkeypatch.setattr(module, "first_roots_on_same_disks", first_roots_on_same_disks)
    monkeypatch.setattr(disk_risks, "_disk_behind_root", lambda root: DiskBehind(f"disk {world.disk_of[root.name]}", f"disk {world.disk_of[root.name]}"))


# --- what counts as a copy ----------------------------------------------------------------


def one_file(version: Version, disk: object) -> object:
    """What makes it itself: names with the same number on one disk are one file."""
    return ("version", version.id) if version.inode is None else (disk, version.inode)


def is_in_bin(version: Version) -> bool:
    return can_be_gone_tomorrow(version.folder)


def similar_roots(world: World, root: str) -> set[str]:
    """Roots that seem to be the same folder: nearly all files that the smaller one has are the same (number, content and time)."""

    def filled(name: str) -> list[Version]:
        return [it for it in world.now if it.root == name and world.sizes[it.content] != 0]

    def is_same(one: Version, other: Version) -> bool:
        if None in (one.inode, other.inode, one.mtime, other.mtime):
            return False
        return (one.inode, one.content, one.mtime // 1000) == (other.inode, other.content, other.mtime // 1000)

    found = set()
    for other in set(world.roots) - {root}:
        # Of one file with many names, only as many count as both have.
        shared = min(sum(any(is_same(it, one) for one in filled(there)) for it in filled(here)) for here, there in ((root, other), (other, root)))
        if shared and shared >= lookalikes.MIN_SHARED_FRACTION * min(len(filled(root)), len(filled(other))):
            found.add(other)
    return found


def is_real_copy(world: World, copy: Version, version: Version, same_folder: Collection[str]) -> bool:
    """A copy in another root, if the user hasn't named that root."""
    if copy.root in same_folder or copy.mtime is None or world.is_unreadable(copy) or is_in_bin(copy):
        return False
    return copy.inode is None or copy.inode != version.inode


def others_of(world: World, root: str) -> list[str]:
    return [name for name in world.roots if name != root]


def copies_of(world: World, version: Version) -> Iterator[Version]:
    return (it for it in world.now if it.content == version.content and it is not version)


def labels(files: Iterable) -> list[str]:
    return sorted(file.location.label for file in files)


# --- the tests ----------------------------------------------------------------------------


def test_duplicates(world):
    for root_names in ((), tuple(world.roots[:2]), (world.roots[0],)):
        for min_size in (1, 6, 0):
            for across_roots in (False, True):
                expected = {}
                for content in world.sizes:
                    size = world.sizes[content]
                    files = [it for it in world.now if it.content == content and (not root_names or it.root in root_names)]
                    copies = {one_file(it, world.disk_of[it.root]) for it in files}
                    if (size is None or size >= min_size) and len(copies) > 1 and (not across_roots or len({it.root for it in files}) > 1):
                        expected[content_hash(content)] = len(copies), len({it.root for it in files}), sorted(it.label for it in files), size
                options = {"root_names": root_names, "min_size": min_size, "across_roots": across_roots}
                groups = duplicates.find_duplicates(world.db, **options, limit=None)
                assert {it.sha256: (it.copies, it.root_count, sorted(place.label for place in it.locations), it.size) for it in groups} == expected
                wasted = [group.wasted_bytes or 0 for group in groups]
                assert wasted == sorted(wasted, reverse=True)
                assert duplicates.find_duplicates(world.db, **options, limit=2) == groups[:2]
                summary = duplicates.summarize_duplicates(world.db, **options)
                assert (summary.groups, summary.wasted_bytes) == (len(expected), sum(wasted))
                empty = [it for it in world.now if it.content == EMPTY and (not root_names or it.root in root_names)]
                has_several = len({it.root for it in empty} if across_roots else empty) > 1
                assert summary.empty_files == (len(empty) if has_several and min_size == 1 else 0)
                for group in groups:
                    for place in group.locations:
                        [version] = [it for it in world.now if it.label == place.label]
                        assert (place.only_in_manifest, place.is_unreadable) == (version.mtime is None, world.is_unreadable(version))


def test_wasted_space(world):
    for root_names in ((), tuple(world.roots[:2])):
        for across_roots in (False, True):
            measured, to_look_at = {}, wasted_space.measure_waste(world.db, root_names=root_names, across_roots=across_roots)
            while to_look_at:
                folder = to_look_at.pop()
                measured[folder.location.root_name, folder.location.path] = folder.wasted_files, folder.wasted_bytes, folder.total_bytes
                to_look_at += folder.subfolders
            there = [it for it in world.now if it.mtime is not None and (not root_names or it.root in root_names)]
            for root, path in world.folders():
                if root_names and root not in root_names:
                    continue
                here = [it for it in there if it.root == root and is_within(it.folder, path)]
                count = size = 0
                for content in {it.content for it in here if world.sizes[it.content]}:
                    copies = defaultdict(list)
                    for it in there:
                        if it.content == content:
                            copies[one_file(it, world.disk_of[it.root])].append(it)
                    if across_roots and len({it.root for names in copies.values() for it in names}) < 2:
                        continue
                    could_go = min(sum(all(it in here for it in names) for names in copies.values()), len(copies) - 1)
                    count += could_go
                    size += could_go * world.sizes[content]
                assert measured[root, path] == (count, size, sum(world.sizes[it.content] for it in here)), (root, path, across_roots)


def test_files_without_a_copy_in_other_roots(world):
    for name in world.roots:
        root, same_folder = require_root(world.db, name), similar_roots(world, name)
        assert set(find_lookalike_roots(world.db, root)) == same_folder
        for others in ((), tuple(it for it in world.roots if it != name)[:1], tuple(world.roots)):
            for only_real_copies in (False, True):
                for also_discarded in (False, True):

                    def is_backed_up(version: Version) -> bool:
                        copies = [it for it in copies_of(world, version) if it.root != name and (not others or it.root in others)]
                        if others and not only_real_copies:  # the user has named them
                            return any(not world.is_unreadable(it) and not is_in_bin(it) for it in copies)
                        return any(is_real_copy(world, it, version, same_folder) for it in copies)

                    expected = [
                        version.label
                        for version in world.now
                        if version.root == name and world.sizes[version.content] != 0 and not is_backed_up(version)
                        and (also_discarded or version.content not in world.discarded)
                    ]  # fmt: skip
                    options = {"only_real_copies": only_real_copies, "also_discarded": also_discarded}
                    files = files_without_copy_in_other_roots(world.db, root, others, **options)
                    assert labels(files) == sorted(expected)
                    assert [file.size or 0 for file in files] == sorted((file.size or 0 for file in files), reverse=True)
        for other in others_of(world, name):  # examples of files that both have
            both = lookalikes._some_shared_files(world.db, root, require_root(world.db, other))
            files = [[it for it in world.now if it.root == one and it.inode is not None and world.sizes[it.content] != 0] for one in (name, other)]
            same = {(it.path, its.path) for it in files[0] for its in files[1] if (it.inode, it.content, it.mtime // 1000) == (its.inode, its.content, its.mtime // 1000)}
            assert set(both) == same or len(both) == lookalikes.FILES_TO_LOOK_AT
    pairs = {tuple(sorted((name, other))) for name in world.roots for other in similar_roots(world, name)}
    assert find_lookalike_pairs(world.db) == sorted(pairs)


def test_folders_that_could_be_deleted(world):
    for name, folder in world.folders():
        root, same_folder = require_root(world.db, name), similar_roots(world, name)
        inside = [it for it in world.now if it.root == name and is_within(it.folder, folder)]
        for copy_roots, without_roots in (((), ()), (tuple(world.roots[:2]), ()), ((), (world.roots[-1],))):

            def has_copy(version: Version) -> bool:
                for copy in copies_of(world, version):
                    if copy in inside or copy.root in without_roots or (copy_roots and copy.root not in copy_roots):
                        continue
                    if world.is_unreadable(copy) or is_in_bin(copy):
                        continue
                    if copy.root == name and copy.inode is not None and copy.inode == version.inode and version.links == 1:
                        continue  # it was moved, and is listed in both places
                    if copy_roots or (copy.root == name and copy.mtime is not None) or (copy.root != name and is_real_copy(world, copy, version, same_folder)):
                        return True
                return False

            alone = [it for it in inside if world.sizes[it.content] != 0 and not has_copy(it)]
            report = check_coverage(world.db, root, folder, copy_roots, look_at_disks=False, without_roots=without_roots)
            assert labels(report.uncovered) == sorted(it.label for it in alone if it.content not in world.discarded)
            assert labels(report.discarded) == sorted(it.label for it in alone if it.content in world.discarded)
            assert (report.file_count, report.total_bytes) == (len(inside), sum(world.sizes[it.content] or 0 for it in inside))
            not_read = {path for root_name, path in world.unreadable if root_name == name and (is_within(path, folder) or is_within(folder, path))}
            assert {it.path for it in report.unreadable} == not_read
            has_seen_all = any(it.root == name and it.status == "complete" and is_within(folder, it.subtree) for it in world.scans)
            assert report.may_have_more_files == (not has_seen_all)
            covered = sum(world.sizes[it.content] != 0 for it in inside) - len(alone)
            assert sum(place.file_count for place in report.copy_places) == covered
            assert report.is_covered == (not report.uncovered and not not_read and has_seen_all)
            assert report.tone != "good"  # nobody has looked at a disk


def before_damage(world: World, version: Version) -> int:
    """The content that a file had before the first change that nobody has saved (see `sha256_before_damage`)."""

    def is_same_time(one: Version, other: Version) -> bool:
        return one.mtime is not None and one.mtime == other.mtime

    while version.mtime is not None:
        is_verify = world.scan(version.added).kind == "verify"
        earlier = [it for it in world.versions if it is not version and it.removed is not None]
        former = next((it for it in earlier if (it.root, it.path, it.removed) == (version.root, version.path, version.added)), None)
        if former is not None:
            if not is_same_time(former, version) or world.sizes[former.content] != world.sizes[version.content]:
                break
            if not is_verify and former.inode != version.inode:
                break
            version = former
            continue
        # Mostly, the same number says more than the same name.
        same = [it for it in world.versions if it.content == version.content and is_same_time(it, version) and it.added < version.added]
        same = [it for it in same if it.name == version.name or (it.inode is not None and it.inode == version.inode and it.root == version.root)]
        if same:
            version = max(same, key=lambda it: (it.inode is not None and it.inode == version.inode, it.added, -it.id))
            continue
        moved = [
            it
            for it in earlier
            if is_verify and version.inode and it.inode == version.inode and is_same_time(it, version) and it.name == version.name
            and it.root == version.root and it.removed == version.added and it.content != version.content
            and world.sizes[it.content] == world.sizes[version.content]
        ]  # fmt: skip
        if not moved:
            break
        version = moved[0]
    return version.content


def test_damaged_files(world):
    expected = {it.id: content_hash(before_damage(world, it)) for it in world.now}
    assert {it.id: sha256_before_damage(world.db, it.id) for it in world.now} == expected
    found = {it.version_id: it.intact_sha256 for it in damaged_versions(world.db)}
    assert found == {it.id: expected[it.id] for it in world.now if expected[it.id] != content_hash(it.content)}


def test_lost_contents(world):
    there = {it.content for it in world.now if it.mtime is not None}
    for root_names in ((), (world.roots[0],)):
        gone = defaultdict(list)
        for version in world.versions:
            if version.removed is not None and version.content not in there and world.sizes[version.content] != 0:
                if not root_names or version.root in root_names:
                    gone[content_hash(version.content)].append(version)

        def how(version: Version) -> str:
            newer = [it for it in world.versions if (it.root, it.path, it.added) == (version.root, version.path, version.removed)]
            if not newer:
                return DELETED
            scan = world.scan(version.removed)
            was_saved = newer[0].mtime is None or newer[0].mtime != version.mtime or world.sizes[newer[0].content] != world.sizes[version.content]
            if was_saved or (scan.kind != "verify" and newer[0].inode != version.inode) or before_damage(world, version) != version.content:
                return CHANGED
            return DAMAGED

        found = find_lost_contents(world.db, root_names, include_changed=True)
        everything = {it.sha256: it for it in found}
        assert everything.keys() == gone.keys() and len(found) == len(gone)
        for sha, lost in everything.items():
            last = max(it.removed for it in gone[sha])
            [place] = [it for it in gone[sha] if (it.label, world.scan(it.removed).started_at) == (lost.last_location.label, lost.gone_since)]
            assert place.removed == last or lost.how == DAMAGED
            assert lost.is_discarded == (sha in map(content_hash, world.discarded))
            ways = {how(it) for it in gone[sha]}
            assert lost.how in ways
            # A file that is gone, or damaged, is only left out if somebody has changed another one after that.
            assert lost.how != CHANGED or (DAMAGED not in ways and DELETED not in {how(it) for it in gone[sha] if it.removed == last})
        without_changed = {it.sha256 for it in find_lost_contents(world.db, root_names)}
        assert without_changed == {sha for sha, lost in everything.items() if lost.how != CHANGED}


def test_what_is_only_on_one_disk(world):
    pairs = {tuple(sorted((name, other))) for name in world.roots for other in similar_roots(world, name)}
    disk_of = {name: disk for name, disk in world.disk_of.items() if name not in world.imported}
    for one, other in sorted(pairs):  # they are on one disk, whatever it seems to be
        if one in disk_of and other in disk_of:
            disk_of = {name: disk_of[one] if disk == disk_of[other] else disk for name, disk in disk_of.items()}
    counts = [
        it for it in world.now
        if it.root in disk_of and it.mtime is not None and world.sizes[it.content] != 0 and not world.is_unreadable(it) and not is_in_bin(it)
    ]  # fmt: skip
    disks_with = defaultdict(set)
    for version in counts:
        disks_with[version.content].add(disk_of[version.root])
    risks = disk_risks.what_if_disks_die(world.db)
    assert sorted(name for risk in risks for name in risk.roots) == sorted(disk_of)
    for risk in risks:
        disk = disk_of[risk.roots[0]]
        only_here = {content for content, disks in disks_with.items() if disks == {disk} and content not in world.discarded}
        assert {disk_of[name] for name in risk.roots} == {disk}
        assert (risk.contents, risk.only_here) == (sum(disk in disks for disks in disks_with.values()), len(only_here))
        assert risk.only_here_bytes == sum(world.sizes[content] or 0 for content in only_here)
        # Whatever has such a content, also what doesn't count itself, e.g. in a recycle bin.
        expected = sorted(it.label for it in world.now if it.content in only_here and it.root in risk.roots)
        files = disk_risks.files_only_on(world.db, risk.name)
        assert labels(files) == expected
        assert [file.size or 0 for file in files] == sorted((file.size or 0 for file in files), reverse=True)
        assert disk_risks.files_only_on(world.db, risk.name, limit=2) == files[:2]


def contents_in(world: World, folder: tuple[str, str]) -> set[int]:
    return {it.content for it in world.now if it.root == folder[0] and is_within(it.folder, folder[1]) and world.sizes[it.content] != 0}


def holds_too(folder: tuple[str, str], shown: tuple[str, str], common: set[int], contents: dict[tuple[str, str], set[int]]) -> bool:
    if folder[0] != shown[0] or not (is_within(folder[1], shown[1]) or is_within(shown[1], folder[1])):
        return False
    return common <= contents[folder if is_within(folder[1], shown[1]) else shown]


@pytest.mark.parametrize("max_folders", [1, 2, 4, 1000])
def test_similar_folders(world, max_folders):
    """However many folders have a content: what is said about two folders has to be true. And without a limit, all of them are found."""
    for by_bytes in (False, True):

        def amount(contents: set[int]) -> int:
            return sum(world.sizes[it] or 0 for it in contents) if by_bytes else len(contents)

        pairs = find_similar_folders(world.db, max_folders=max_folders, by_bytes=by_bytes, min_overlap=0.5, min_common=1, include_nested=True)
        for pair in pairs:
            in_a, in_b = (contents_in(world, (folder.root_name, folder.path)) for folder in (pair.folder_a, pair.folder_b))
            assert pair.common_files == len(in_a & in_b)
            assert pair.common_bytes == sum(world.sizes[it] or 0 for it in in_a & in_b)
            assert pair.a_in_b == pytest.approx(amount(in_a & in_b) / amount(in_a))
            assert pair.b_in_a == pytest.approx(amount(in_a & in_b) / amount(in_b))
            assert pair.jaccard == pytest.approx(amount(in_a & in_b) / amount(in_a | in_b))
            assert pair.a_in_b >= 0.5
            for folder in (pair.folder_a, pair.folder_b):
                is_listed = any(it.mtime is None for it in world.now if it.root == folder.root_name and is_within(it.folder, folder.path))
                assert folder.only_in_manifest == is_listed
            assert (pair.only_in_a, pair.only_in_b) == (len(in_a - in_b), len(in_b - in_a))
            assert pair.relation.startswith("same contents") == (in_a == in_b)
            assert pair.relation.startswith("all of A is also in B") == (in_a < in_b)
        if max_folders < 1000 or by_bytes:
            continue
        shown = [{(folder.root_name, folder.path) for folder in (pair.folder_a, pair.folder_b)} for pair in pairs]
        contents = {folder: contents_in(world, folder) for folder in world.folders()}
        for one, other in combinations(contents, 2):
            common = contents[one] & contents[other]
            is_inside = one[0] == other[0] and (is_within(one[1], other[1]) or is_within(other[1], one[1]))
            if is_inside or len(common) < 0.5 * min(len(contents[one]), len(contents[other])) or not common:
                continue
            # They can be shown with the names of folders above or below them, if these have the same in common.
            assert any(all(any(holds_too(folder, it, common, contents) for it in pair) for folder in (one, other)) for pair in shown), (one, other)


def test_comparing_two_folders(world):
    folders = world.folders()
    for one, other in random.Random(world.seed).sample(list(combinations(folders, 2)), min(30, len(folders) * (len(folders) - 1) // 2)):
        if one[0] == other[0] and (is_within(one[1], other[1]) or is_within(other[1], one[1])):
            continue
        in_a, in_b = (
            {it.path[len(path) :].lstrip("/"): it.content for it in world.now if it.root == name and is_within(it.folder, path)} for name, path in (one, other)
        )
        if not in_a or not in_b:
            continue
        found = compare_folders(world.db, require_root(world.db, one[0]), one[1], require_root(world.db, other[0]), other[1])
        assert found.same_count == len(in_a.items() & in_b.items())
        assert found.contents_only_in_a == len(set(in_a.values()) - set(in_b.values()) - {EMPTY})
        assert found.contents_only_in_b == len(set(in_b.values()) - set(in_a.values()) - {EMPTY})
        assert found.are_same == (in_a == in_b)
        for kind, mine, others in (("only in A", in_a, in_b), ("only in B", in_b, in_a)):
            listed = {it.path_a if kind == "only in A" else it.path_b for it in found.differences if it.belongs_to(kind)}
            assert {path for path in listed if mine[path] != EMPTY} == {
                path for path, content in mine.items() if content != EMPTY and content not in others.values()
            }


def test_history_of_files_and_folders(world):
    for name in world.roots:
        root = require_root(world.db, name)
        scan_ids = [scan.id for scan in world.scans if scan.root == name]
        for scan_id in scan_ids:
            files = {path: content_hash(it.content) for path, it in world.after(scan_id, name).items()}
            assert dict(snapshot_files(world.db, root, scan_id)) == files
        assert dict(snapshot_files(world.db, root)) == {it.path: content_hash(it.content) for it in world.now if it.root == name}
        for before, after in combinations([0, *scan_ids], 2):
            check_changes(world, root, before, after)
        for folder in {it.folder for it in world.versions if it.root == name} | {""}:
            inside = [it for it in world.versions if it.root == name and is_within(it.folder, folder)]
            if not inside:
                with pytest.raises(HashtrailError):
                    folder_states(world.db, root, folder)
                continue
            for state in folder_states(world.db, root, folder):
                there = [it for it in world.after(state.scan_id, name).values() if is_within(it.folder, folder)]
                assert (state.files, state.bytes) == (len(there), sum(world.sizes[it.content] or 0 for it in there))
            assert {state.scan_id for state in folder_states(world.db, root, folder)} == {it.added for it in inside} | {it.removed for it in inside} - {None}
        for path in {it.path for it in world.versions if it.root == name}:
            versions = sorted((it for it in world.versions if it.root == name and it.path == path), key=lambda it: it.added)
            assert [(it.sha256, it.added_in_scan, it.removed_in_scan) for it in versions_of_file(world.db, root.id, path)] == [
                (content_hash(it.content), it.added, it.removed) for it in versions
            ]
            assert latest_hash_of_file(world.db, root.id, path) == content_hash(versions[-1].content)


def check_changes(world: World, root, before: int, after: int) -> None:
    old, new = ({path: it.content for path, it in world.after(scan_id, root.name).items()} for scan_id in (before, after))
    changes = changes_between(world.db, root.id, before, after)
    assert {it.path for it in changes if it.kind == "modified"} == {path for path in old.keys() & new.keys() if old[path] != new[path]}
    assert {it.path for it in changes if it.kind in ("added", "moved")} == new.keys() - old.keys()
    assert {it.path for it in changes if it.kind == "removed"} | {it.old_path for it in changes if it.kind == "moved"} == old.keys() - new.keys()
    assert all(old[it.old_path] == new[it.path] for it in changes if it.kind == "moved")


def test_places_of_a_content(world):
    for content in world.sizes:
        sightings = sightings_of_content(world.db, content_hash(content))
        found = [(it.location.label, it.removed_at is None, it.location.only_in_manifest) for it in sightings]
        assert sorted(found) == sorted((it.label, it.removed is None, it.mtime is None) for it in world.versions if it.content == content)
        assert [is_there for _, is_there, _ in found] == sorted((is_there for _, is_there, _ in found), reverse=True)  # the current places first


def test_what_could_not_be_read(world):
    not_read = {it.id for it in world.now if world.is_unreadable(it)}
    assert unreadable_version_ids(world.db) == not_read
    counts = count_unreadable(world.db)
    for name in world.roots:
        root = require_root(world.db, name)
        for folder in FOLDERS:
            expected = sorted(path for other, path in world.unreadable if other == name and (is_within(path, folder) or is_within(folder, path)))
            assert sorted(it.path for it in list_unreadable(world.db, root.id, folder)) == expected
        problems = {path for (other, path), reason in world.unreadable.items() if other == name and not reason.startswith("only in the cloud")}
        in_cloud = sum(other == name for other, _ in world.unreadable) - len(problems)
        assert (counts[root.id]["unreadable"], counts[root.id]["only_in_cloud"]) == (len(problems), in_cloud)
        known = {it.id for it in world.now if it.root == name and any(is_within(it.path, path) for path in problems)}
        assert known_but_unreadable(world.db, root.id) == known


def test_files_of_a_folder(world):
    for name in world.roots:
        root_id = require_root(world.db, name).id
        files = [it for it in world.now if it.root == name]
        assert catalog_files.current_file_count_by_folder(world.db, root_id) == Counter(it.folder for it in files)
        for folder in FOLDERS:
            here, below = [it for it in files if it.folder == folder], [it for it in files if is_within(it.folder, folder)]
            assert catalog_files.count_current_files(world.db, root_id, folder) == len(below)
            assert sorted(catalog_files.current_version_ids_in_folder(world.db, root_id, folder)) == sorted(it.id for it in here)
            by_folder = catalog_files.current_files_by_folder(world.db, root_id, folder)
            found = {join(path, name): file for path, its in by_folder.items() for name, file in its.items()}
            assert {path: (it.version_id, it.content_id, it.size, it.mtime_ns, it.inode, it.links) for path, it in found.items()} == {
                it.path: (it.id, it.content, world.sizes[it.content], it.mtime, it.inode, it.links) for it in below
            }
            folder_id = catalog_files.find_folder_id(world.db, root_id, folder)
            its = {} if folder_id is None else catalog_files.current_files_in_folder(world.db, folder_id)
            assert {file.version_id for file in its.values()} == {it.id for it in here}


def test_which_scan(world):
    """The last one, the one before, and the one at a certain time."""
    assert scans.highest_scan_id(world.db) == max(it.id for it in world.scans)
    for name in world.roots:
        root_id, mine = require_root(world.db, name).id, [it for it in world.scans if it.root == name]
        assert scans.latest_scan_id(world.db, root_id) == max((it.id for it in mine), default=None)
        for only_complete in (False, True):
            counted = [it for it in mine if it.status == "complete" or not only_complete]
            assert scans.latest_scan_start(world.db, root_id, only_complete) == max((it.started_at for it in counted), default=None)
            whole = scans.last_scan_of_whole_root(world.db, root_id, only_complete)
            assert (whole["id"] if whole else None) == max((it.id for it in counted if it.subtree == "" and it.kind != "import"), default=None)
        for scan in mine:
            assert scans.previous_scan_id(world.db, root_id, scan.id) == max((it.id for it in mine if it.id < scan.id), default=0)
            assert scans.resolve_scan_reference(world.db, root_id, scan.started_at) == scan.id
            assert scans.resolve_scan_reference(world.db, root_id, str(scan.id)) == scan.id


def test_roots_and_scans(world):
    assert [summary["name"] for summary in root_summaries(world.db)] == world.roots  # also those without files
    for summary in root_summaries(world.db):
        name = summary["name"]
        files, scans = [it for it in world.now if it.root == name], [it for it in world.scans if it.root == name]
        assert (summary["files"], summary["bytes"] or 0) == (len(files), sum(world.sizes[it.content] or 0 for it in files))
        complete = [it for it in scans if it.status == "complete"]
        last = max(complete, key=lambda it: (it.subtree == "", it.id), default=None)
        assert summary["last_scan"] == (last.started_at if last else None)

        def was_seen_since(scan: Scan) -> bool:
            return any(is_within(scan.subtree, it.subtree) and it.id > scan.id for it in complete)

        open_parts = {it.subtree for it in scans if it.status != "complete" and not was_seen_since(it)}
        assert summary["is_finished"] == bool(scans and not open_parts)
        parts = unfinished_parts(world.db, summary["id"])
        assert set(parts) == ({part for part in open_parts if not any(part != other and is_within(part, other) for other in open_parts)} if scans else {""})

        verifies = [it for it in complete if it.kind == "verify"]
        moments = [
            max((it.started_at for it in verifies if is_within(file.folder, it.subtree)), default="") for file in files if world.sizes[file.content] != 0
        ]
        whole = max((it for it in verifies if it.subtree == ""), key=lambda it: it.id, default=None)
        if whole is not None and whole is max(verifies, key=lambda it: it.id):
            moments = [whole.started_at]
        assert last_verify_of_root(world.db, summary["id"]) == (min(moments, default="") or None if verifies else None)


def test_marks(world):
    assert set(discarded_content_ids(world.db)) == world.discarded
    first_mark = {content: min(number for number, contents, counts in world.marks if counts and content in contents) for content in world.discarded}
    assert discarded_hashes(world.db) == {content_hash(content): number for content, number in first_mark.items()}
    there = {it.content for it in world.now if it.mtime is not None}
    expected = [(number, len(contents), sum(world.sizes[it] or 0 for it in contents), len(contents & there)) for number, contents, counts in world.marks if counts]
    assert [(it.id, it.contents, it.bytes, it.still_there) for it in list_discards(world.db)] == expected[::-1]


def test_plan_for_a_mark(world):
    """What is marked for a folder: what is only there, or was seen there last."""
    for name, folder in world.folders():
        if not folder:
            continue
        inside = [it for it in world.now if it.root == name and is_within(it.path, folder) and world.sizes[it.content] != 0]
        elsewhere = {it.content for it in world.now if it.mtime is not None and not (it.root == name and is_within(it.path, folder))}
        only_there = {content_hash(it.content) for it in inside if it.content not in elsewhere}
        lost = {
            it.sha256
            for it in find_lost_contents(world.db, include_changed=True)  # has a test of its own
            if it.last_location.root_name == name and is_within(it.last_location.path, folder)
        }
        plan, marked = plan_discarding(world.db, f"{name}:{folder}"), set(map(content_hash, world.discarded))
        assert {it.sha256 for it in plan.contents} == (only_there | lost) - marked
        assert plan.elsewhere == len({it.content for it in inside} & elsewhere)
        there = {content_hash(it.content) for it in inside if it.mtime is not None}
        assert plan.still_there == len({it.sha256 for it in plan.contents} & there)
    for content in set(world.sizes) - world.discarded - {EMPTY}:
        plan = plan_discarding(world.db, content_hash(content).hex())
        assert [it.sha256 for it in plan.contents] == [content_hash(content)]

        def how_good(place: Version) -> tuple:  # where it is now, on a disk rather than in a list, and the last one that is gone
            return place.removed is None, place.mtime is not None, place.removed or 0

        places = [it for it in world.versions if it.content == content]
        assert not places or plan.contents[0].place in {it.label for it in places if how_good(it) == max(map(how_good, places))}
        assert plan.still_there == any(it.content == content and it.mtime is not None for it in world.now)


def test_same_file_under_other_names(world):
    for name in world.roots:
        root = require_root(world.db, name)
        mine = [it for it in world.now if it.root == name]
        pairs = {
            (one.id, other.id)
            for one in mine
            for other in mine
            if one is not other and None not in (one.inode, one.mtime) and (one.inode, one.mtime, one.content) == (other.inode, other.mtime, other.content)
        }
        assert set(names_of_same_files(world.db, root.id)) == pairs
        for version in mine:
            if version.inode is not None:
                size = world.sizes[version.content]
                found = {it.version_id for it in find_same_file(world.db, root.id, version.inode, size, version.mtime)}
                assert found == {it.id for it in mine if (it.inode, it.mtime, world.sizes[it.content]) == (version.inode, version.mtime, size)}
        ever = [it for it in world.versions if it.root == name and it.mtime is not None]
        contents_with, contents_at = defaultdict(set), defaultdict(set)
        for version in ever:
            contents_with[world.sizes[version.content], version.mtime].add(version.content)
            contents_at[version.mtime].add(version.content)
        several = {key for key, contents in contents_with.items() if len(contents) > 1}
        assert catalog_files.sizes_and_times_of_several_contents(world.db, root.id) == several
        assert catalog_files.times_of_many_contents(world.db, root.id, 3) == {time for time, contents in contents_at.items() if len(contents) >= 3}


def test_searching_for_a_hash(world):
    for content in world.sizes:
        for also_gone in (False, True):
            last_of = {(it.root, it.path): it for it in sorted(world.versions, key=lambda it: it.added)}
            expected = [it for it in last_of.values() if it.content == content and (also_gone or it.removed is None)]
            result = find_files(world.db, FileQuery(words=content_hash(content).hex(), also_gone=also_gone))
            assert labels(result.files) == sorted(it.label for it in expected)


def test_files_that_were_moved_to_another_root(world):
    last_scan = {
        name: max((it.id for it in world.scans if (it.root, it.subtree, it.status) == (name, "", "complete") and it.kind != "import"), default=0)
        for name in world.roots
    }
    expected = Counter()
    for file in world.now:
        for other in world.now:
            is_same = file.inode is not None and None not in (file.mtime, other.mtime)
            is_same = is_same and (file.inode, file.content, file.mtime) == (other.inode, other.content, other.mtime)
            is_on_same_disk = file.root != other.root and world.disk_of[file.root] == world.disk_of[other.root]
            if is_same and is_on_same_disk and other.links == 1 and other.added > last_scan[file.root]:
                expected[file.root, other.root] += 1
    sentences = blind_spots._files_moved_to_other_roots(world.db, [require_root(world.db, name) for name in world.roots])
    assert len(sentences) == len(expected)
    for (name, other), count in expected.items():
        assert any(it.startswith(f"{count} file") and f"moved to {other} after {name} was" in it for it in sentences)


def test_shares_that_are_reached_in_two_ways(world):
    """Nearly all files are in the same places. One root can also be a subfolder of the other one."""

    def is_same(one: Version, other: Version) -> bool:
        if one.content != other.content or None in (one.mtime, other.mtime) or abs(one.mtime - other.mtime) > 2 * 10**9:
            return False
        return one.path == other.path or one.path.endswith(f"/{other.path}") or other.path.endswith(f"/{one.path}")

    for name in world.roots:
        others = [other for other in world.roots if other != name]
        mine, expected = [it for it in world.now if it.root == name and world.sizes[it.content] != 0], []
        for other in others:
            there = [it for it in world.now if it.root == other and world.sizes[it.content] != 0]
            shared = min(sum(any(is_same(one, it) for it in there) for one in mine), sum(any(is_same(one, it) for it in mine) for one in there))
            if shared and shared >= lookalikes.MIN_SHARED_FRACTION * min(len(mine), len(there)):
                expected.append(other)
        roots = {other: require_root(world.db, other) for other in world.roots}
        assert lookalikes._roots_with_same_places(world.db, roots[name], [roots[other] for other in others]) == expected


def test_doubts_about_lost_contents(world):
    """What is only left where it doesn't last, can't be read anymore, or is only known from a list."""
    bins = [row[0] for row in world.db.execute("SELECT id FROM folder WHERE path LIKE '%#recycle%'")]
    counted = [it for it in world.now if it.mtime is not None and world.sizes[it.content] != 0]
    for root_names in ((), (world.roots[0],)):
        only_left_there = defaultdict(list)
        for content in {it.content for it in counted if is_in_bin(it) and not world.is_unreadable(it)}:
            if any(it.content == content and not is_in_bin(it) and not world.is_unreadable(it) for it in counted):
                continue
            before = [it for it in world.versions if it.content == content and not is_in_bin(it) and (it.removed is not None or world.is_unreadable(it))]
            last = max((it.removed or 10**9 for it in before), default=0)
            only_left_there[content] = [it for it in before if (it.removed or 10**9) == last]
        sentence = blind_spots._contents_only_left_in(world.db, bins, "HERE", root_names)
        # If it has disappeared from several places at once, any of them can be the example, and only that one is compared with the names.
        certain = sum(all(not root_names or it.root in root_names for it in files) for files in only_left_there.values() if files)
        possible = sum(any(not root_names or it.root in root_names for it in files) for files in only_left_there.values())
        assert certain <= int(sentence.partition(" ")[0].replace(",", "") if sentence else 0) <= possible

        not_read = [it for it in world.now if world.is_unreadable(it) and world.sizes[it.content] and (not root_names or it.root in root_names)]
        not_read = [it for it in not_read if not any(other.content == it.content and not world.is_unreadable(other) for other in counted)]
        sentence = blind_spots._contents_not_readable_anymore(world.db, root_names)
        assert int(sentence.partition(" ")[0] if sentence else 0) == len(not_read)

        listed = {it.content for it in world.now if it.mtime is None and world.sizes[it.content] != 0 and (not root_names or it.root in root_names)}
        there = {it.content for it in world.now if it.mtime is not None}
        gone = {it.content for it in world.versions if it.removed is not None and (not root_names or it.root in root_names)}
        sentence = blind_spots._contents_only_in_lists(world.db, root_names)
        assert int(sentence.partition(" ")[0] if sentence else 0) == len(listed - there - gone - world.discarded)
        # Whatever a root or a list has, or had: it is still there, or somebody hears of it.
        everything = {content_hash(it.content) for it in world.versions if world.sizes[it.content] != 0 and (not root_names or it.root in root_names)}
        lost = {it.sha256 for it in find_lost_contents(world.db, root_names, include_changed=True)}
        assert everything == {*map(content_hash, there | (listed - there - gone))} & everything | lost


def test_removing_and_extending_roots(world):
    """The other roots stay as they are, and so does the history of a root that begins further up now."""
    name, *others = world.roots
    before = {scan.id: world.after(scan.id, name) for scan in world.scans if scan.root == name}
    root = extend_root(world.db, require_root(world.db, name), require_root(world.db, name).path.parent, "ssh://machine", "a")
    for scan_id, files in before.items():
        assert dict(snapshot_files(world.db, root, scan_id)) == {f"a/{path}": content_hash(it.content) for path, it in files.items()}
    assert {it.path for it in list_unreadable(world.db, root.id)} == {f"a/{path}" for other, path in world.unreadable if other == name}
    subtrees = world.db.execute("SELECT id, subtree FROM scan WHERE root_id = ?", (root.id,)).fetchall()
    assert dict(map(tuple, subtrees)) == {it.id: f"a/{it.subtree}".rstrip("/") for it in world.scans if it.root == name}

    forget_root(world.db, root)
    for other in others:
        for scan in world.scans:
            if scan.root == other:
                files = {path: content_hash(it.content) for path, it in world.after(scan.id, other).items()}
                assert dict(snapshot_files(world.db, require_root(world.db, other), scan.id)) == files
    left = {it.content for it in world.versions if it.root != name}
    assert {row[0] for row in world.db.execute("SELECT id FROM content")} == left
    assert set(discarded_hashes(world.db)) == set(map(content_hash, world.discarded))  # the marks stay
    assert world.db.execute("PRAGMA foreign_key_check").fetchall() == []

    # The log still refers to the scans of the root that was removed.
    assert scans.start_scan(world.db, require_root(world.db, others[0]).id, "", "scan", "", "2099-01-01T00:00:00+00:00") > max(it.id for it in world.scans)


def test_contents_that_exist_thousands_of_times(db, monkeypatch):
    """Such as licences, icons and thumbnails. Some of these questions took minutes, or never ended, because each file was compared with each other one.

    What is counted here are the steps of SQLite, and the copies that are looked at. So it doesn't matter how fast the computer is.
    """
    count = 3000
    started_at = to_utc_text(datetime.now(timezone.utc))
    world = World(0, db, disk_of={"one": 1, "two": 2}, sizes={EMPTY: 0, 2: 5, 3: 5, 4: 5})
    world.scans = [Scan(1, "one", "", "scan", "complete", started_at), Scan(2, "two", "", "scan", "complete", started_at), Scan(3, "one", "", "verify", "complete", started_at, 1)]
    for number in range(count):
        for root, folder, content, removed in (("one", f"a/{number}", 2, None), ("one", f"#recycle/{number}", 2, None), ("two", f"{number}", 3, None), ("one", f"gone/{number}", 4, 3)):
            scan_id = 1 if root == "one" else 2
            world.versions.append(Version(len(world.versions) + 1, root, folder, "x", content, TIMES[0], len(world.versions) + 1, 1, scan_id, removed))
    world.versions.append(Version(len(world.versions) + 1, "one", "a/0", "y", 3, TIMES[0], 10**6, 1, 1, 3))
    world.versions.append(Version(len(world.versions) + 1, "one", "a/0", "y", 2, TIMES[0], 10**6, 1, 3))
    world.unreadable = {("two", str(number)): REASONS[0] for number in range(count)}
    _write(world)
    pretend_disks(world, monkeypatch)
    one, two = require_root(db, "one"), require_root(db, "two")

    steps = looked_at = 0

    def count_steps() -> int:
        nonlocal steps
        steps += 1
        return steps > 200 * count  # then the question fails: "interrupted"

    def count_copies(finder, *arguments):
        nonlocal looked_at
        looked_at += 1
        assert looked_at < 10 * count
        return why_not_counted(finder, *arguments)

    why_not_counted = coverage._CopyFinder._why_not_counted
    monkeypatch.setattr(coverage._CopyFinder, "_why_not_counted", count_copies)
    db.set_progress_handler(count_steps, 10)  # so there can be 2,000 steps for each file
    everything = {
        "without copy": lambda: files_without_copy_in_other_roots(db, one),
        "without copy in a named root": lambda: files_without_copy_in_other_roots(db, one, ["two"]),
        "same folder": lambda: find_lookalike_roots(db, one) + find_lookalike_roots(db, two),
        "same folders": lambda: find_lookalike_pairs(db),
        "same places": lambda: lookalikes._roots_with_same_places(db, one, [two]),
        "same names": lambda: list(names_of_same_files(db, one.id)),
        "lost": lambda: find_lost_contents(db, include_changed=True),
        "may be lost": lambda: blind_spots.doubts_about_losses(db),
        "damaged": lambda: damaged_versions(db),
        "can be deleted": lambda: check_coverage(db, one, "a", look_at_disks=False),
        "duplicates": lambda: duplicates.find_duplicates(db),
        "waste": lambda: wasted_space.find_wasteful_folders(db),
        "disks": lambda: disk_risks.what_if_disks_die(db),
        "similar folders": lambda: find_similar_folders(db),
        "discarded": lambda: plan_discarding(db, "one:a"),
        "roots": lambda: root_summaries(db),
    }
    for question, ask in everything.items():
        steps = looked_at = 0
        assert ask() is not None, question
