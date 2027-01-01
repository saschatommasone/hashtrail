"""What do scans skip? Whoever counts the files of a NAS and gets another number than hashtrail must be able to see that nothing else is missing."""

import json
import os
import random
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hashtrail.analysis import skipped
from hashtrail.analysis.skipped import look_at_skipped, skipped_by_last_scan
from hashtrail.catalog.roots import require_root
from hashtrail.cli import app
from hashtrail.errors import HashtrailError
from hashtrail.importing.manifest import import_manifests
from hashtrail.remote import connection
from hashtrail.scan import walker
from hashtrail.scan.excludes import DEFAULT_EXCLUDE_PATTERNS, ExcludeRules
from hashtrail.scan.listing import NO_REAL_FILES, OWN_FILES
from hashtrail.scan.results import ScanCancelled, describe_skipped
from hashtrail.scan.scanner import scan_address
from hashtrail.steps import Step, listening

from helpers import catalog_state, disk_state, scan_tree, sha256, write_files


def counts(report) -> dict[str, tuple]:
    return {name.name: (name.folders, name.files, name.files_inside) for name in report.names}


NAS = {
    "P/1.jpg": "1", "P/2.jpg": "2", "P/.@__thumb/s1.jpg": "t", "P/.@__thumb/deeper/s2.jpg": "tt", "Q/.@__thumb/s3.jpg": "t", "P/.DS_Store": "x",
    "@Recycle/gone.jpg": "gone", "@Recently-Snapshot/monday/P/1.jpg": "1",
}  # fmt: skip


def test_scan_counts_what_it_skips(db, tmp_path):
    write_files(tmp_path / "nas", NAS)
    (tmp_path / "nas/link").symlink_to("P")
    os.mkfifo(tmp_path / "nas/pipe")
    result = scan_tree(db, tmp_path / "nas", "nas")
    assert result.stats.skipped == {".@__thumb": [2, 0], ".DS_Store": [0, 1], "@Recycle": [1, 0], "@Recently-Snapshot": [1, 0], NO_REAL_FILES: [0, 2]}
    report = skipped_by_last_scan(db, require_root(db, "nas"))
    assert counts(report) == {name: (*both, None) for name, both in result.stats.skipped.items()} and not report.was_looked_at
    assert report.verdict == "The last scan of nas has skipped 4 folders and 3 files on purpose."
    assert "nobody knows how many files are in there" in report.remarks[0] and len(report.remarks) == 1


def test_files_in_skipped_folders_are_counted_on_the_disk(db, tmp_path):
    write_files(tmp_path / "nas", NAS)
    (tmp_path / "nas/link").symlink_to("P")
    scan_tree(db, tmp_path / "nas", "nas")
    report = look_at_skipped(db, require_root(db, "nas"))
    assert counts(report) == {
        ".@__thumb": (2, 0, 3), "@Recycle": (1, 0, 1), ".DS_Store": (0, 1, 0), "@Recently-Snapshot": (1, 0, None), NO_REAL_FILES: (0, 1, 0),
    }  # fmt: skip
    assert report.verdict == "In nas, 5 files (9 B) are skipped on purpose."  # the link isn't a file
    assert report.remarks[0].startswith("The catalog has 2 files of nas. Together, that makes 7:")
    assert report.remarks[1:] == ["Not counted: what is in @Recently-Snapshot. Snapshots have every file many times."]
    assert report.names[0].places == ["nas:P/.@__thumb/", "nas:Q/.@__thumb/"]


def test_nothing_is_skipped(db, tmp_path):
    write_files(tmp_path / "nas", {"a": "a"})
    scan_tree(db, tmp_path / "nas", "nas")
    assert skipped_by_last_scan(db, require_root(db, "nas")).verdict == "Nothing is skipped in nas."
    assert describe_skipped({}) == ""


def test_result_of_a_scan_names_the_most_frequent():
    assert describe_skipped({".DS_Store": [0, 1200], "@eaDir": [30, 0]}) == "Skipped on purpose: 30 folders and 1,200 files (.DS_Store, @eaDir)"
    assert describe_skipped({"a": [0, 1], "b": [0, 2], "c": [0, 3], "d": [0, 4], "e": [0, 5]}) == "Skipped on purpose: 15 files (e, d, c and 2 more)"


def test_own_patterns_and_own_files(db, tmp_path):
    """The catalog of the test is in tmp_path itself."""
    write_files(tmp_path, {"P/a.TMP": "a", "P/b.jpg": "b", ".DS_Store": "x"})
    scan_address(db, str(tmp_path), root_name="all", also_exclude=["*.tmp"], use_default_excludes=False)
    found = counts(skipped_by_last_scan(db, require_root(db, "all")))
    assert found["*.tmp"] == (0, 1, None) and found[OWN_FILES][1] >= 1 and ".DS_Store" not in found


def test_later_scans_remember_that_nothing_is_skipped(db, tmp_path):
    """Else, the next scan would skip files that are in the catalog already, and mark them as removed."""
    write_files(tmp_path / "nas", NAS)
    everything = scan_tree(db, tmp_path / "nas", "nas", use_default_excludes=False)
    write_files(tmp_path / "nas", {"new/Thumbs.db": "x"})
    later = scan_tree(db, tmp_path / "nas", "nas")
    assert (later.stats.files_seen, later.stats.removed) == (everything.stats.files_seen + 1, 0)
    assert set(catalog_state(db, "nas")) == set(disk_state(tmp_path / "nas"))
    scan_tree(db, tmp_path / "nas", "nas", use_default_excludes=True)  # until somebody wants it in another way
    scan_tree(db, tmp_path / "nas", "nas")
    assert "Thumbs.db" in counts(skipped_by_last_scan(db, require_root(db, "nas")))


def test_scan_of_a_part_says_nothing_about_the_rest(db, tmp_path):
    write_files(tmp_path / "nas", NAS)
    scan_tree(db, tmp_path / "nas", "nas")
    write_files(tmp_path / "nas", {"P/.@__thumb2/x": "x", "P/Thumbs.db": "x"})
    scan_address(db, str(tmp_path / "nas/P"), root_name="nas")
    assert "Thumbs.db" not in counts(skipped_by_last_scan(db, require_root(db, "nas")))  # the last scan of all of it counts
    db.execute("UPDATE scan SET status = 'aborted' WHERE subtree = ''")
    report = skipped_by_last_scan(db, require_root(db, "nas"))
    assert report.label == "nas:P" and report.known_files == 3 and "Thumbs.db" in counts(report)


def test_scans_of_older_versions_did_not_count(db, tmp_path):
    write_files(tmp_path / "nas", NAS)
    scan_tree(db, tmp_path / "nas", "nas")
    [(text,)] = db.execute("SELECT stats FROM scan").fetchall()
    stats = json.loads(text)
    del stats["skipped"]
    db.execute("UPDATE scan SET stats = ?", (json.dumps(stats),))
    report = skipped_by_last_scan(db, require_root(db, "nas"))
    assert not report.names and report.verdict == "Nobody has counted yet what scans of nas skip." and "older version" in report.remarks[0]
    scan_tree(db, tmp_path / "nas", "nas")
    assert len(skipped_by_last_scan(db, require_root(db, "nas")).names) == 4


def test_what_is_missing_for_another_reason_is_said(db, tmp_path):
    write_files(tmp_path / "nas", {"a": "a", "locked/b": "b", ".@__thumb/c": "c", ".@__thumb/locked/d": "d"})
    for folder in ("locked", ".@__thumb/locked"):
        (tmp_path / "nas" / folder).chmod(0)
    try:
        scan_tree(db, tmp_path / "nas", "nas")
        report = look_at_skipped(db, require_root(db, "nas"))
    finally:
        for folder in ("locked", ".@__thumb/locked"):
            (tmp_path / "nas" / folder).chmod(0o755)
    assert counts(report) == {".@__thumb": (1, 0, 1)}
    assert "1 file or folder could not be read by the last scan. That was not on purpose" in report.remarks[1]
    assert report.remarks[2] == "1 skipped folder can't be opened, so there may be more files in there."


def test_only_disks_of_this_computer_can_be_looked_at(db, tmp_path):
    (tmp_path / "list").write_text(f"{sha256('a').hex()}  /old/a\n")
    import_manifests(db, "old", [tmp_path / "list"], "/old")
    write_files(tmp_path / "usb", {"a": "a"})
    scan_tree(db, tmp_path / "usb", "usb")
    shutil.rmtree(tmp_path / "usb")
    for name, message in (("old", "only known from imported lists"), ("usb", "can't be looked at right now")):
        with pytest.raises(HashtrailError, match=message):
            look_at_skipped(db, require_root(db, name))
    assert skipped_by_last_scan(db, require_root(db, "old")).was_counted is False


def test_looking_can_be_stopped_and_says_how_far_it_is(db, tmp_path):
    write_files(tmp_path / "nas", {f"{number}/@eaDir/{file}": "x" for number in range(30) for file in range(2)} | {"a": "a"})
    scan_tree(db, tmp_path / "nas", "nas")
    heard: list[Step] = []
    with listening(heard.append):
        look_at_skipped(db, require_root(db, "nas"))
    assert heard[0].what.startswith("Looking for what is skipped in nas: ") and heard[-1].describe().startswith("Counting what is in the skipped folders: ")
    assert heard[-1].describe().endswith(" of 30 folders")
    for calls_before_stop in (0, 5, 40):
        calls = iter(range(10**6))
        with pytest.raises(ScanCancelled):
            look_at_skipped(db, require_root(db, "nas"), lambda: next(calls) >= calls_before_stop)


# --- at random --------------------------------------------------------------------------------


def make_tree(top: Path, rng: random.Random) -> None:
    names = [pattern.replace("*", str(rng.randrange(9))) for pattern in DEFAULT_EXCLUDE_PATTERNS if pattern not in skipped.SNAPSHOTS]
    for number in range(120):
        parts = [rng.choice(["2023", "Übung", "a b"]) for _ in range(rng.randrange(4))]
        if rng.random() < 0.5:
            name = rng.choice(names)
            parts.insert(rng.randint(0, len(parts)), rng.choice([name, name, name.upper(), f"{name}x"]))
        file = top.joinpath(*parts, rng.choice([f"{number}.jpg", rng.choice(names)]))
        try:
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("x" * rng.randrange(50))
        except OSError:  # there is a file where the folder should be, or the other way round
            continue
    for number in range(5):
        (top / f"link {number}").symlink_to(rng.choice(["2023", "nowhere"]))


@pytest.mark.parametrize("way", ["disk", "network disk", "ssh"])
@pytest.mark.parametrize("seed", range(12))
def test_every_file_is_in_the_catalog_or_was_skipped(db, tmp_path, monkeypatch, seed, way):
    """All files on the disk = those in the catalog + those that were skipped. Whatever a scan leaves out without a word would be missing here."""
    top = tmp_path / "nas"
    make_tree(top, random.Random(seed))
    real_files = [path for path in top.rglob("*") if path.is_file() and not path.is_symlink()]
    if way == "network disk":
        monkeypatch.setattr(walker, "is_on_network_disk", lambda folder: True)
    if way == "ssh":
        if shutil.which("python3") is None:
            pytest.skip("needs python3 on the PATH")
        monkeypatch.setattr(connection, "ssh_command", lambda address, command, options: ["sh", "-c", command])
        scan_address(db, f"ssh://testhost{top}", root_name="nas")
    here = scan_tree(db, top, "here")
    counted = counts(skipped_by_last_scan(db, require_root(db, "nas" if way == "ssh" else "here")))
    assert counted == {name: (*both, None) for name, both in here.stats.skipped.items()}  # the same, whichever way
    report = look_at_skipped(db, require_root(db, "here"))
    assert {name: numbers[:2] for name, numbers in counts(report).items()} == {name: numbers[:2] for name, numbers in counted.items()}
    assert report.known_files + report.files_altogether == len(real_files) and report.known_files == here.stats.files_seen
    in_catalog = {path for path in real_files if not ExcludeRules().matches_any_part(path.relative_to(top).as_posix())}
    assert sum(name.bytes for name in report.names) == sum(path.stat().st_size for path in real_files if path not in in_catalog)


# --- the command ------------------------------------------------------------------------------


def test_command(tmp_path):
    def run(*arguments):
        result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), *map(str, arguments)], env={"COLUMNS": "200"})
        assert result.exit_code == 0, result.output
        return result

    write_files(tmp_path / "nas", NAS)
    assert "Skipped on purpose: 4 folders and 1 file (.@__thumb, .DS_Store, @Recently-Snapshot and 1 more). More: hashtrail skipped nas" in run("scan", tmp_path / "nas").stdout
    logged = [json.loads(line) for line in (tmp_path / "hashtrail.log.jsonl").read_text().splitlines()]
    [left_out] = [entry["what"] for entry in logged if entry["event"] == "scan.left_out"]
    assert ".@__thumb: 2 folders, 0 files" in left_out
    [finished] = [entry for entry in logged if entry["event"] == "scan.finished"]
    assert (finished["skipped_folders"], finished["skipped_files"]) == (4, 1) and "skipped" not in finished
    assert "hashtrail skipped nas --look" in run("skipped", "nas").output
    assert "Files in these folders" in run("skipped", "nas", "--look").stdout
    assert [row["files_inside"] for row in json.loads(run("skipped", "nas", "--look", "-f", "json").stdout)] == [3, 1, 0, None]
    assert {row["location"] for row in json.loads(run("skipped", "nas", "--places", "-f", "json").stdout)} == {
        "nas:P/.@__thumb/", "nas:Q/.@__thumb/", "nas:P/.DS_Store", "nas:@Recycle/", "nas:@Recently-Snapshot/",
    }  # fmt: skip
    assert "... and 4 more" in run("skipped", "nas", "--places", "--limit", "1").stdout
