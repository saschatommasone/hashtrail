"""Which of two similar folders is the heap, and which one is sorted? The window says which one to clean up."""

import random
from collections import Counter
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hashtrail.analysis.cleanup import plan_cleanup
from hashtrail.analysis.similar_folders import SimilarFolders, find_similar_folders
from hashtrail.cli import app
from hashtrail.scan.targets import resolve_location

from helpers import scan_tree, write_files

PHOTOS = range(60)
TRIPS = [f"trip {number % 6}" for number in PHOTOS]
HEAP = {f"IMG_{number}.jpg": f"photo {number}" for number in PHOTOS}
SORTED = {f"{TRIPS[number]}/{number}.jpg": f"photo {number}" for number in PHOTOS}


def compare(db, tmp_path, a: dict[str, str], b: dict[str, str]) -> SimilarFolders:
    """The pair of these two folders. Each has a file of its own, so that it is shown as a whole."""
    for name, files in (("a", a), ("b", b)):
        write_files(tmp_path / name, files)
        scan_tree(db, tmp_path / name, name)
    [pair] = find_similar_folders(db, across_roots=True, min_overlap=0.5)
    return pair


def test_sorted_folder_and_a_heap(db, tmp_path):
    # All of "a" is also in "b". Before, the page said that "a" could be deleted then: the sorted one.
    pair = compare(db, tmp_path, SORTED, HEAP | {f"setup {number}": f"other {number}" for number in range(90)})
    assert (pair.folder_a.root_name, pair.relation) == ("a", "all of A is also in B")
    assert pair.advice == "B is probably the one to clean up: A sorts these files into 6 folders, in B they are all in one."
    assert (pair.heap_folder.label, pair.sorted_folder.label) == ("b:/", "a:/")
    # What the button leads to: only files of the heap can go, and the copies that stay are the sorted ones.
    plan = plan_cleanup(db, *resolve_location(db, pair.heap_folder.label), keep=[resolve_location(db, pair.sorted_folder.label)])
    assert len(plan.files) == 60 and {(it.file.root_name, it.stays.root_name) for it in plan.files} == {("b", "a")}


def test_heap_that_is_smaller(db, tmp_path):
    pair = compare(db, tmp_path, HEAP, SORTED | {"trip 7/new": "new"})
    assert pair.advice == "A is probably the one to clean up: B sorts these files into 6 folders, in A they are all in one."
    assert (pair.heap_folder.label, pair.sorted_folder.label) == ("a:/", "b:/")


def test_heap_with_some_subfolders(db, tmp_path):
    heap = {f"{'new/' if number % 10 == 0 else ''}{number}.jpg": f"photo {number}" for number in PHOTOS}
    assert compare(db, tmp_path, SORTED, heap | {"x": "x"}).advice.endswith("sorts these files into 6 folders, in B nearly all of them are in one.")


@pytest.mark.parametrize(
    "a, b",
    [
        pytest.param(SORTED, {f"copy/{path}": text for path, text in SORTED.items()}, id="the same folders"),
        pytest.param(HEAP, {f"other name {path}": text for path, text in HEAP.items()}, id="two heaps"),
        pytest.param(SORTED, {f"{2015 + number % 7}/{number}": f"photo {number}" for number in PHOTOS}, id="sorted in two ways"),
        pytest.param(SORTED, {f"{TRIPS[number]}/{number % 2}/{number}": f"photo {number}" for number in PHOTOS}, id="sorted more finely"),
        pytest.param(HEAP, {f"{number}/a.jpg": f"photo {number}" for number in PHOTOS}, id="a folder for each file"),
        pytest.param(HEAP, {f"{'x' if number % 2 else 'y'}/{number}": f"photo {number}" for number in PHOTOS}, id="only two folders"),
        pytest.param(HEAP, {f"{'all' if number > 20 else TRIPS[number]}/{number}": f"photo {number}" for number in PHOTOS}, id="mostly a heap, too"),
        pytest.param(SORTED, {f"{'new' if number % 2 else 'old'}/{number}": f"photo {number}" for number in PHOTOS}, id="half here, half there"),
        # Nothing is ever cleaned up in there, and nothing in there counts as the copy that stays (see cleanup.py).
        pytest.param(HEAP, {f"P.photoslibrary/originals/{number % 6}/{number}": f"photo {number}" for number in PHOTOS}, id="photo library"),
        pytest.param(SORTED, {f".cache/{number}": f"photo {number}" for number in PHOTOS}, id="hidden folder"),
    ],
)
def test_no_hint_if_it_is_not_clear(db, tmp_path, a, b):
    pair = compare(db, tmp_path, a, b)
    assert pair.heap is None and pair.advice == "" and pair.heap_folder is None and pair.sorted_folder is None


def test_sorted_folder_that_is_also_there_as_a_whole(db, tmp_path):
    # Every file is in an album, but there is also a folder with all of them. So both have a heap.
    assert compare(db, tmp_path, HEAP, SORTED | {f"all/{number}": f"photo {number}" for number in PHOTOS}).heap is None


@pytest.mark.parametrize("seed", range(40))
def test_against_the_files_themselves(db, tmp_path, seed):
    """If there is a hint, it is true. If it is clear, there is a hint."""
    rng = random.Random(seed)
    kinds = [rng.choice([0, 0.2, 0.4]), rng.choice([0.75, 0.85, 0.95, 1])]  # how many files are loose: sorted, and more or less a heap
    if rng.random() < 0.2:
        kinds[1] = kinds[0]
    rng.shuffle(kinds)
    for root, loose in zip("ab", kinds):
        folders = [f"{root}{number}" for number in range(rng.choice([2, 3, 4, 6, 12]))]
        files = {}
        for number in rng.sample(range(40), rng.randrange(28, 40)):
            for copy in range(2 if rng.random() < 0.1 else 1):  # some are there twice
                folder = "heap" if rng.random() < loose else rng.choice(folders)
                files[f"{folder}/{number} {copy}"] = f"content {number}"
        write_files(tmp_path / root, files)
        scan_tree(db, tmp_path / root, root)

    def folders_by_content(top: Path) -> dict[str, set[Path]]:
        found: dict[str, set[Path]] = {}
        for file in top.rglob("*"):
            if file.is_file():
                found.setdefault(file.read_text(), set()).add(file.parent)
        return found

    pairs = find_similar_folders(db, min_overlap=0.3)
    assert pairs
    for pair in pairs:
        in_a, in_b = folders_by_content(pair.folder_a.disk_path), folders_by_content(pair.folder_b.disk_path)
        common = in_a.keys() & in_b.keys()
        held = {name: Counter(folder for content in common for folder in places[content]) for name, places in (("A", in_a), ("B", in_b))}

        def is_heap(name: str) -> bool:
            return max(held[name].values()) >= 0.8 * len(common)

        def is_sorted(name: str) -> bool:
            sizes = held[name].values()
            return len(sizes) >= 3 and max(sizes) <= 0.5 * len(common) and len(common) >= 3 * len(sizes)

        expected = [name for name, other in (("A", "B"), ("B", "A")) if is_heap(name) and is_sorted(other)]
        assert [pair.advice[:1]] == (expected or [""]), (pair.folder_a.label, pair.folder_b.label)


def test_command_line_says_how(tmp_path):
    def run(*arguments):
        result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), *arguments], env={"COLUMNS": "300"})
        assert result.exit_code == 0, result.output
        return result.stdout

    write_files(tmp_path / "nas", {f"My photos/{path}": text for path, text in SORTED.items()} | {"x": "x"})
    write_files(tmp_path / "laptop", {f"Downloads/{path}": text for path, text in HEAP.items()} | {"y": "y"})
    for name in ("nas", "laptop"):
        run("scan", str(tmp_path / name))
    answer = run("dirs")
    assert "laptop:Downloads is probably a heap: nas:My photos sorts these files into 6 folders." in answer
    assert "hashtrail cleanup laptop:Downloads --keep 'nas:My photos'" in answer
    assert "heap" not in run("dirs", "-f", "json")
