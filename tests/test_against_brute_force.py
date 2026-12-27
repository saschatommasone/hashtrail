"""The answers of all analyses, compared with a simple and slow calculation from the files themselves.

Random changes are made to three folder trees, which are scanned again after that. Then every
question is answered twice: by hashtrail from its catalog, and here by looking at every file (or
every pair of folders) that ever was on the disk. Both must agree.
"""

import os
import random
import shutil
from itertools import combinations, product
from pathlib import Path

import pytest

from hashtrail.analysis.backup_checks import files_without_copy_in_other_roots, find_lost_contents
from hashtrail.analysis.coverage import check_coverage
from hashtrail.analysis.duplicates import find_duplicates
from hashtrail.analysis.file_history import THERE, sightings_of_content
from hashtrail.analysis.similar_folders import find_similar_folders
from hashtrail.analysis.wasted_space import measure_waste
from hashtrail.catalog.roots import require_root
from hashtrail.paths import is_within

from helpers import scan_tree, sha256

NAMES = ["a", "b", "c", "ü", "x y", "%", "_"]
TEXTS = ["", "x", *(f"content {number}" * (number + 1) for number in range(40))]

# Each one makes other random changes. The last ones once showed that similar folders were left out.
SEEDS = [*range(20), 65, 91, 119, 141, 142]

Place = tuple[str, str]  # (root, path) of a file or folder
Disk = dict[Place, tuple[bytes, int]]  # every file with its hash and its inode number


@pytest.fixture(params=SEEDS)
def disks(request, db, tmp_path):
    """After some random changes and scans: (what is on the disks now, what was there after each scan)."""
    rng = random.Random(request.param)
    states: list[Disk] = []
    for _ in range(4):
        for root in ("one", "two", "three"):
            (tmp_path / root).mkdir(exist_ok=True)
            for _ in range(rng.randint(4, 16)):
                change_something(rng, tmp_path / root)
            scan_tree(db, tmp_path / root, root, allow_mass_removal=True, use_default_excludes=False)
            states.append(look_at(tmp_path))
    return states[-1], states


def change_something(rng: random.Random, top: Path) -> None:
    folders = [Path(folder) for folder, _, _ in os.walk(top)]
    files = [Path(folder) / name for folder, _, names in os.walk(top) for name in names]
    source, new_place = rng.choice(folders), rng.choice(folders) / rng.choice(NAMES)
    # Many copies of folders, which then change a little: that's what similar folders are.
    actions = ["add"] * 5 + ["copy folder"] * 3 + ["add in new folder"] * 2 + ["delete", "move", "link", "delete folder"]
    action = rng.choice(actions)
    try:
        if action == "add":
            new_place.write_text(rng.choice(TEXTS))
        elif action == "add in new folder":
            new_place.mkdir()
            (new_place / rng.choice(NAMES)).write_text(rng.choice(TEXTS))
        elif action == "copy folder" and source != top and not new_place.is_relative_to(source):
            shutil.copytree(source, new_place)
        elif action == "delete folder" and source != top:
            shutil.rmtree(source)
        elif files and action == "delete":
            rng.choice(files).unlink()
        elif files and action == "move":
            rng.choice(files).rename(new_place)
        elif files and action == "link":
            os.link(rng.choice(files), new_place)
    except OSError:
        pass  # e.g. there is a folder with this name already: then nothing changes this time


def look_at(top: Path) -> Disk:
    disk = {}
    for root in ("one", "two", "three"):
        for folder, _, names in os.walk(top / root):
            for path in (Path(folder) / name for name in names):
                disk[root, str(path.relative_to(top / root))] = sha256(path.read_bytes()), path.stat().st_ino
    return disk


def is_in(place: Place, folder: Place) -> bool:
    return place[0] == folder[0] and is_within(place[1], folder[1])


def label(place: Place) -> str:
    return f"{place[0]}:{place[1] or '/'}"


def folders_of(disk: Disk) -> set[Place]:
    """All folders that hold files, also if those are only in subfolders."""
    folders = set()
    for root, path in disk:
        while path:
            path = path.rpartition("/")[0]
            folders.add((root, path))
    return folders


EMPTY = sha256("")


def test_backup_checks(db, disks):
    now, _ = disks
    for folder in folders_of(now):
        contents_outside = {content for place, (content, _) in now.items() if not is_in(place, folder)}
        expected = {
            label(place)
            for place, (content, _) in now.items()
            if is_in(place, folder) and content != EMPTY and content not in contents_outside
        }
        for look_at_disks in (True, False):
            report = check_coverage(db, require_root(db, folder[0]), folder[1], look_at_disks=look_at_disks)
            assert {file.location.label for file in report.uncovered} == expected
            assert report.is_covered == (not expected)

    for root in {root for root, _ in now}:
        contents_elsewhere = {content for (other, _), (content, _) in now.items() if other != root}
        expected = {
            label(place)
            for place, (content, _) in now.items()
            if place[0] == root and content != EMPTY and content not in contents_elsewhere
        }
        files = files_without_copy_in_other_roots(db, require_root(db, root))
        assert {file.location.label for file in files} == expected


def test_lost_files_and_places_of_a_content(db, disks):
    now, states = disks
    contents_now = {content for content, _ in now.values()}
    contents_ever = {content for state in states for content, _ in state.values()}
    lost = {content.sha256 for content in find_lost_contents(db, include_changed=True)}
    assert lost == contents_ever - contents_now - {EMPTY}

    for wanted in contents_ever:
        sightings = sightings_of_content(db, wanted)
        ever = {label(place) for state in states for place, (content, _) in state.items() if content == wanted}
        current = {label(place) for place, (content, _) in now.items() if content == wanted}
        assert {sighting.location.label for sighting in sightings} == ever
        assert {sighting.location.label for sighting in sightings if sighting.removed_at is None} == current
        assert {sighting.location.label for sighting in sightings if sighting.state == THERE} == current


def test_wasted_space_of_every_folder(db, disks):
    now, _ = disks
    names_of_copy = {}  # (content, root, inode) -> the places of this one copy
    for place, (content, inode) in now.items():
        names_of_copy.setdefault((content, place[0], inode), []).append(place)
    for across_roots in (False, True):
        measured, to_look_at = {}, measure_waste(db, across_roots=across_roots)
        while to_look_at:
            folder = to_look_at.pop()
            measured[folder.location.root_name, folder.location.path] = folder.wasted_files, folder.wasted_bytes, folder.total_bytes
            to_look_at += folder.subfolders
        sizes = {place: size for place, size in sizes_of(db).items()}
        for folder in folders_of(now):
            could_go = wasted = 0
            for content in {content for content, _ in now.values()} - {EMPTY}:
                copies = [places for (other, _, _), places in names_of_copy.items() if other == content]
                if across_roots and len({places[0][0] for places in copies}) < 2:
                    continue
                here = [places for places in copies if all(is_in(place, folder) for place in places)]
                count = min(len(here), len(copies) - 1)
                could_go += count
                wasted += count * sizes[copies[0][0]]
            total = sum(size for place, size in sizes.items() if is_in(place, folder))
            assert measured[folder] == (could_go, wasted, total), folder


def sizes_of(db) -> dict[Place, int]:
    rows = db.execute("""
        SELECT r.name, CASE f.path WHEN '' THEN v.name ELSE f.path || '/' || v.name END, c.size FROM file_version AS v
        JOIN folder AS f ON f.id = v.folder_id JOIN root AS r ON r.id = f.root_id JOIN content AS c ON c.id = v.content_id
        WHERE v.removed_in_scan_id IS NULL
    """)
    return {(row[0], row[1]): row[2] for row in rows}


def test_duplicates(db, disks):
    now, _ = disks
    expected = {}
    for wanted in {content for content, _ in now.values()} - {EMPTY}:
        # Hard links are one file on the disk, which is one copy.
        copies = {(place[0], inode) for place, (content, inode) in now.items() if content == wanted}
        if len(copies) > 1:
            expected[wanted] = len(copies)
    assert {group.sha256: group.copies for group in find_duplicates(db, limit=None)} == expected


def test_similar_folders(db, disks):
    now, _ = disks
    contents_of = {
        folder: {content for place, (content, _) in now.items() if is_in(place, folder)} - {EMPTY}
        for folder in folders_of(now)
    }

    def share_enough(one: Place, other: Place) -> bool:
        common = len(contents_of[one] & contents_of[other])
        return common >= 2 and common >= 0.8 * min(len(contents_of[one]), len(contents_of[other]))

    similar = [
        pair
        for pair in combinations(contents_of, 2)
        if not is_in(*pair) and not is_in(*reversed(pair)) and share_enough(*pair)
    ]
    for which_roots, include_nested in product(("any", "different", "same"), (True, False)):
        expected = [
            (one, other)
            for one, other in similar
            if which_roots == "any" or (which_roots == "same") == (one[0] == other[0])
        ]
        found = [
            ((pair.folder_a.root_name, pair.folder_a.path), (pair.folder_b.root_name, pair.folder_b.path))
            for pair in find_similar_folders(
                db,
                across_roots=which_roots == "different",
                within_roots=which_roots == "same",
                include_nested=include_nested,
                max_folders=10_000,
            )
        ]
        # Nothing wrong is shown ...
        assert all(pair in expected or pair[::-1] in expected for pair in found)
        # ... and nothing is left out: everything that two similar folders have in common lies in a
        # pair that is shown. (It can have the names of folders above or below these two.)
        for one, other in expected:
            common = contents_of[one] & contents_of[other]

            def explains(folder: Place, shown: Place) -> bool:
                inner = folder if is_in(folder, shown) else shown if is_in(shown, folder) else None
                return inner is not None and common <= contents_of[inner]

            assert any((explains(one, a) and explains(other, b)) or (explains(one, b) and explains(other, a)) for a, b in found)
