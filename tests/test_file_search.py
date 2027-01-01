"""Tests of finding files by name, size, date or hash."""

import json
import os
import random
import unicodedata
from datetime import datetime, timedelta
from fnmatch import fnmatchcase
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hashtrail.analysis.file_search import FileQuery, find_files
from hashtrail.cli import app
from hashtrail.errors import HashtrailError
from hashtrail.importing.manifest import import_manifests
from hashtrail.scan.results import ScanCancelled
from hashtrail.timestamps import from_nanoseconds, parse_period, to_nanoseconds

from helpers import FIXED_MTIME, scan_tree, set_mtime, sha256, two_ways_to_write, unplug, write_files


def found(db, words: str = "", **query) -> list[str]:
    return [file.location.label for file in find_files(db, FileQuery(words, **query)).files]


def test_words_can_be_in_the_name_or_in_the_folders(db, tmp_path):
    names = ["Photos/Norway/IMG 1.jpg", "Photos/Norway/notes.txt", "Letters/Norway trip.jpg", "Letters/other.pdf"]
    write_files(tmp_path / "nas", {name: name for name in names})
    scan_tree(db, tmp_path / "nas", "nas")
    # The one with all words in its own name comes first.
    assert found(db, "norway jpg") == ["nas:Letters/Norway trip.jpg", "nas:Photos/Norway/IMG 1.jpg"]
    assert found(db, "JPG  Trip") == ["nas:Letters/Norway trip.jpg"]
    assert found(db, "*.jpg letters") == ["nas:Letters/Norway trip.jpg"]
    assert found(db, "img?1.jpg") == ["nas:Photos/Norway/IMG 1.jpg"]
    assert found(db, "norway/img") == ["nas:Photos/Norway/IMG 1.jpg"]
    assert found(db, "img?.jpg") == [] == found(db, "norway xyz")  # a pattern is for the whole name


def test_letters_are_compared_as_people_do(db, tmp_path):
    written_by_finder, typed = two_ways_to_write("Übung für später.txt")
    write_files(tmp_path / "nas", {written_by_finder: "a", "100% [draft]_1.txt": "b"})
    scan_tree(db, tmp_path / "nas", "nas")
    for words in (typed, written_by_finder, typed.upper(), "ÜBUNG", "übung*"):
        assert found(db, words) == [f"nas:{unicodedata.normalize('NFC', typed)}"]
    assert found(db, "100%") == found(db, "*[draft]*") == found(db, "_1") == ["nas:100% [draft]_1.txt"]


def test_size_and_date(db, tmp_path):
    write_files(tmp_path / "nas", {"small": "x", "big": "x" * 100, "old": "y" * 100})
    set_mtime(tmp_path / "nas/old", FIXED_MTIME - 400 * 86400)
    scan_tree(db, tmp_path / "nas", "nas")
    assert found(db, min_size=100) == ["nas:big", "nas:old"]  # the newest first
    assert found(db, max_size=99) == ["nas:small"]
    day = datetime.fromtimestamp(FIXED_MTIME)
    assert found(db, min_size=100, changed_from=day - timedelta(days=1)) == ["nas:big"]
    assert found(db, changed_until=day - timedelta(days=1)) == ["nas:old"]
    assert found(db, changed_from=day, changed_until=day) == ["nas:big", "nas:small"]  # exactly then
    # Years that don't fit into the catalog: a typo, or somebody means "all". The window offers every year up to 9999.
    for long_ago, far_off in ((datetime(1600, 1, 1), datetime(3026, 1, 1)), (datetime.min, datetime.max)):
        assert found(db, changed_from=far_off) == found(db, changed_until=long_ago) == []
        assert len(found(db, changed_from=long_ago)) == len(found(db, changed_until=far_off)) == 3


def test_files_that_are_gone(db, tmp_path):
    write_files(tmp_path / "nas", {"a.txt": "first", "b.txt": "b", "c.txt": "c"})
    scan_tree(db, tmp_path / "nas", "nas")
    write_files(tmp_path / "nas", {"a.txt": "changed since"})
    (tmp_path / "nas/b.txt").unlink()
    scan_tree(db, tmp_path / "nas", "nas")
    assert found(db, "txt") == ["nas:a.txt", "nas:c.txt"]
    files = find_files(db, FileQuery("txt", also_gone=True)).files
    assert [(file.location.path, file.size, file.gone_since is None) for file in files] == [
        ("a.txt", 13, True),  # only its current version
        ("b.txt", 1, False),
        ("c.txt", 1, True),
    ]


def test_disks_that_are_not_connected(db, tmp_path):
    for name in ("here", "disks/usb", "removed"):
        write_files(tmp_path / name, {"a.txt": "a"})
        scan_tree(db, tmp_path / name, Path(name).name)
    (tmp_path / "list.sha256").write_text(f"{sha256('a').hex()}  /share/a.txt\n")
    import_manifests(db, "old", [tmp_path / "list.sha256"], "/share")
    unplug(tmp_path / "disks/usb")
    (tmp_path / "removed/a.txt").unlink()
    (tmp_path / "removed").rmdir()
    states = {file.location.root_name: file.state for file in find_files(db, FileQuery("a.txt")).files}
    assert states == {"here": "", "usb": "not connected", "removed": "the folder of its root is gone", "old": "only in an imported list"}
    assert found(db, "a.txt", root_names=("usb",)) == ["usb:a.txt"]


def test_only_the_best_are_listed_but_all_are_counted(db, tmp_path):
    write_files(tmp_path / "nas", {f"{number:02}.txt": "x" * number for number in range(1, 31)})
    for number in range(1, 31):
        set_mtime(tmp_path / f"nas/{number:02}.txt", FIXED_MTIME + number)
    scan_tree(db, tmp_path / "nas", "nas")
    result = find_files(db, FileQuery("txt"), limit=2)
    assert [file.location.path for file in result.files] == ["30.txt", "29.txt"] and result.count == 30
    assert result.describe() == "30 files (465 B). The first 2 are shown."
    assert len(find_files(db, FileQuery("txt"), limit=None).files) == 30


def test_nothing_to_look_for_and_stopping(db, tmp_path):
    for empty in (FileQuery(), FileQuery("  "), FileQuery(root_names=("nas",)), FileQuery(also_gone=True)):
        with pytest.raises(HashtrailError, match="Say what to look for"):
            find_files(db, empty)
    write_files(tmp_path / "nas", {"a": "a"})
    scan_tree(db, tmp_path / "nas", "nas")
    with pytest.raises(ScanCancelled):
        find_files(db, FileQuery("a"), should_stop=lambda: True)


@pytest.mark.parametrize("seed", range(15))
def test_against_a_simple_search(db, tmp_path, seed):
    """Random files, and random queries: the same answer as from looking at every file."""
    rng = random.Random(seed)
    parts = ["a", "B", "ab", "Ü", "x y", "%", "_", "[1]", "."]
    for root in ("one", "two"):
        for number in range(40):
            path = "/".join("".join(rng.choices(parts, k=rng.randint(1, 3))).strip(".") or "z" for _ in range(rng.randint(1, 3)))
            place = tmp_path / root / path
            try:
                write_files(tmp_path / root, {path: "x" * rng.randrange(9)})
                set_mtime(place, FIXED_MTIME + rng.randrange(9))
            except OSError:  # there is a folder with this name, or a file instead of the folder
                continue
        scan_tree(db, tmp_path / root, root, use_default_excludes=False)

    def simple(text: str) -> str:
        return unicodedata.normalize("NFC", text).casefold()

    files = {
        f"{root}:{unicodedata.normalize('NFC', str(path.relative_to(tmp_path / root)))}": path.stat()
        for root in ("one", "two")
        for path in (tmp_path / root).rglob("*")
        if path.is_file()
    }
    for _ in range(30):
        words = rng.choices(["a", "b", "ab", "ü", "x", "%", "_", "[1]", "*a", "b*", "?", "*.*"], k=rng.randint(1, 3))
        smallest, latest = rng.choice([None, rng.randrange(9)]), rng.choice([None, FIXED_MTIME + rng.randrange(9)])
        expected = set()
        for label, details in files.items():
            path = simple(label.partition(":")[2])
            name = path.rpartition("/")[2]
            is_match = all(
                fnmatchcase(name, word.replace("[", "[[]")) if set(word) & set("*?") else any(word in part for part in path.split("/"))
                for word in words
            )
            if is_match and details.st_size >= (smallest or 0) and details.st_mtime <= (latest or details.st_mtime):
                expected.add(label)
        until = latest and datetime.fromtimestamp(latest)
        assert set(found(db, " ".join(words), min_size=smallest, changed_until=until)) == expected, words


def test_hash_or_its_beginning(db, tmp_path):
    files = {"Photos/a.jpg": "photo", "copy of a.jpg": "photo", "b.jpg": "other", "Photos/x": "x"}
    write_files(tmp_path / "nas", files)
    scan_tree(db, tmp_path / "nas", "nas")
    whole = sha256("photo").hex()
    copies = ["nas:Photos/a.jpg", "nas:copy of a.jpg"]
    for text in (whole, whole.upper(), whole[:8], whole[:9], f" {whole[:20]} "):
        assert found(db, text) == copies
    assert found(db, whole[:7]) == []  # too short: it is only a part of a name then
    assert found(db, f"{whole} photos") == found(db, f"photos {whole[:12]}") == ["nas:Photos/a.jpg"]  # with other words
    assert found(db, f"{whole} b.jpg") == found(db, f"{whole} {sha256('x').hex()}") == []
    assert [file.sha256.hex() for file in find_files(db, FileQuery(whole[:8])).files] == [whole] * 2
    assert find_files(db, FileQuery(whole, min_size=6)).count == 0


def test_names_that_look_like_a_hash_are_found_as_before(db, tmp_path):
    whole = sha256("photo").hex()
    write_files(tmp_path / "nas", {"20240131/IMG_1.jpg": "a", "IMG_20240131.jpg": "b", f"{whole}.bin": "named after another content", "a.jpg": "photo"})
    scan_tree(db, tmp_path / "nas", "nas")
    assert found(db, "20240131") == ["nas:IMG_20240131.jpg", "nas:20240131/IMG_1.jpg"]
    assert sorted(found(db, whole)) == [f"nas:{whole}.bin", "nas:a.jpg"]


def test_hash_that_no_file_has(db, tmp_path):
    write_files(tmp_path / "nas", {"a": "photo", "b": "b"})
    scan_tree(db, tmp_path / "nas", "nas")
    (tmp_path / "nas/a").unlink()
    scan_tree(db, tmp_path / "nas", "nas")
    whole = sha256("photo").hex()
    answer = find_files(db, FileQuery(whole)).describe()
    assert answer.startswith("No file in the catalog matches. The catalog knows a content with this hash") and "says where it was" in answer
    assert found(db, whole, also_gone=True) == ["nas:a"]
    assert "could be an MD5 or a SHA-1" in find_files(db, FileQuery("0" * 32)).describe()
    for unknown in ("0" * 64, "0" * 8, "xyz"):
        assert find_files(db, FileQuery(unknown)).describe() == "No file in the catalog matches."


def test_periods_and_times_of_files():
    def shown(text):
        return [f"{moment:%Y-%m-%d %H:%M:%S}" for moment in parse_period(text)]

    assert shown("2024") == ["2024-01-01 00:00:00", "2024-12-31 23:59:59"]
    assert shown("2024-02") == ["2024-02-01 00:00:00", "2024-02-29 23:59:59"]
    assert shown("2024-02-03") == ["2024-02-03 00:00:00", "2024-02-03 23:59:59"]
    assert shown("2024-02-03T04:05") == ["2024-02-03 04:05:00"] * 2
    for wrong in ("2024-13", "2024-02-30", "0000", "24", "yesterday"):
        with pytest.raises(HashtrailError):
            parse_period(wrong)
    moment = datetime(2024, 2, 3, 4, 5, 6)
    assert datetime.fromisoformat(from_nanoseconds(to_nanoseconds(moment))).timestamp() == moment.timestamp()
    assert from_nanoseconds(None) is None
    assert from_nanoseconds(10**21) is None  # in the year 33658: no calendar here knows it


def test_find_command(tmp_path):
    def run(*arguments, exit_code=0):
        result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), "find", *arguments])
        assert result.exit_code == exit_code, result.output
        return result.stdout

    write_files(tmp_path / "nas", {"Bills/2024 water.pdf": "x" * 20, "Bills/2024 power.pdf": "y", "a.jpg": "z"})
    CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), "scan", str(tmp_path / "nas")])
    assert "nas:Bills/2024 water.pdf" in run("bills", "water") and "1 file (20 B)." in run("bills", "water")
    assert "No file in the catalog matches." in run("xyz")
    assert "The first 1 are shown. (--limit 0 shows all)" in run("pdf", "--limit", "1")
    day = f"{datetime.fromtimestamp(FIXED_MTIME):%Y-%m-%d}"
    listed = json.loads(run("--min-size", "10B", "--from", day, "--until", day, "-f", "json"))
    assert [(file["location"], file["size"], file["gone_since"]) for file in listed] == [("nas:Bills/2024 water.pdf", 20, None)]
    assert listed[0]["sha256"] == sha256("x" * 20).hex() and "Bills/2024 water.pdf" in run(listed[0]["sha256"][:8])
    os.remove(tmp_path / "nas/a.jpg")
    CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), "scan", "nas"])
    assert "a.jpg" not in run("jpg") and "Gone since" in run("jpg", "--gone")
    with pytest.raises(HashtrailError, match="Say what to look for"):
        CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), "find"], catch_exceptions=False)
