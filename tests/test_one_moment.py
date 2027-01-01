"""Is every answer about one moment, also if another program changes the catalog in the middle of it?

Most answers need several questions to the catalog. While a scan is running, e.g. in the background, each of them can find
something else. If a file was moved from A to B, it would be in the list of A, and then also in the list of B: "both are the
same". So here, another program changes the catalog right before one of the questions, and that is tried for each of them. The
answer must be the one from before, or the one from after that, and never something in between.
"""

import os
import random
import shutil
import sqlite3
import sys
from collections.abc import Callable
from contextlib import closing, suppress
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hashtrail.analysis.backup_checks import files_without_copy_in_other_roots, find_lost_contents
from hashtrail.analysis.blind_spots import (
    doubts_about_backups,
    doubts_about_copies,
    doubts_about_losses,
    doubts_about_old_scans,
    doubts_about_places,
    doubts_about_unknown_files,
    doubts_about_whole_folders,
)
from hashtrail.analysis.cleanup import plan_cleanup
from hashtrail.analysis.comparing import compare_folders
from hashtrail.analysis.copying import plan_copying
from hashtrail.analysis.coverage import check_coverage, check_outside_folder
from hashtrail.analysis.damage import find_damaged_files
from hashtrail.analysis.discarding import mark_as_discarded, plan_discarding
from hashtrail.analysis.disk_risks import doubts_about_same_disk, files_only_on, what_if_disks_die
from hashtrail.analysis.duplicates import find_duplicates, summarize_duplicates
from hashtrail.analysis.file_history import describe_copies, sightings_of_content
from hashtrail.analysis.file_search import FileQuery, find_files
from hashtrail.analysis.outside import read_outside_folder
from hashtrail.analysis.rebuilding import folder_states, plan_rebuilding
from hashtrail.analysis.retiring import plan_retiring
from hashtrail.analysis.similar_folders import find_similar_folders
from hashtrail.analysis.wasted_space import find_wasteful_folders
from hashtrail.background_scans import describe_automatic_scans
from hashtrail.catalog import database
from hashtrail.catalog.database import about_one_moment, open_catalog
from hashtrail.catalog.discards import list_discards
from hashtrail.catalog.lookalikes import find_lookalike_pairs, find_lookalike_roots
from hashtrail.catalog.roots import forget_root, list_roots, rename_root, require_root, root_summaries, set_root_schedule
from hashtrail.cli import app
from hashtrail.errors import HashtrailError
from hashtrail.scan.results import ScanCancelled
from hashtrail.scan.scanner import roots_to_scan_again

from helpers import FIXED_MTIME, scan_tree, set_mtime, sha256, unplug

# Each one is another small world. Together, they notice it if one of the functions with @about_one_moment doesn't have that anymore.
SEEDS = (3, 5, 8, 11, 16, 21, 24, 39)
TEXTS = [f"text {number}" for number in range(5)]
ONLY_ONE = "one/c/only one.txt"


def write(file: Path, text: str) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text)
    set_mtime(file, FIXED_MTIME + len(text) + int(text[-1], 36))  # another date for each text


def make_world(db: sqlite3.Connection, top: Path, rng: random.Random) -> None:
    """Two disks, and one that isn't there anymore. Sometimes, there is one more root, which is the same folder as the first one."""
    (top / "target").mkdir(parents=True)
    for name in ("one", "two"):
        for _ in range(rng.randint(3, 6)):
            write(top / name / rng.choice(["a", "a/b", "c"]) / f"{rng.randrange(100)}.txt", rng.choice(TEXTS))
    write(top / ONLY_ONE, "a text that no other file has")
    if rng.random() < 0.5:
        shutil.copytree(top / "one", top / "twin", copy_function=os.link)  # the same inode numbers, as if it was mounted twice
    gone = top / rng.choice(["deleted", "mnt/unplugged"])
    write(gone / "1.txt", rng.choice(TEXTS))
    for folder in [folder for folder in (top / "one", top / "two", top / "twin", gone) if folder.exists()]:
        scan(db, folder, rng)
        if rng.random() < 0.5:
            set_root_schedule(db, require_root(db, folder.name), "day")
    shutil.rmtree(gone) if gone.name == "deleted" else unplug(gone)
    for file in sorted(path for path in (top / "two").rglob("*.txt"))[:2]:  # damaged: another content of the same size, and the same date
        details = file.stat()
        file.write_text(file.read_text().upper())
        os.utime(file, ns=(details.st_atime_ns, details.st_mtime_ns))
    with suppress(HashtrailError):
        scan_tree(db, top / "two", "two", verify=True, allow_mass_removal=True)


def scan(db: sqlite3.Connection, folder: Path, rng: random.Random) -> None:
    """Some don't get to their end, as if they were automatic ones that have failed."""
    steps = iter(range(rng.choice([4, 10_000, 10_000])))
    with suppress(ScanCancelled):
        scan_tree(db, folder, folder.name, allow_mass_removal=True, should_stop=lambda: next(steps, None) is None)
    db.execute("""UPDATE scan SET stats = '{"is_automatic": true, "reason": "' || id || '"}' WHERE status = 'aborted'""")
    db.commit()


def change_something(db: sqlite3.Connection, top: Path, rng: random.Random) -> None:
    """What the other program finds, or does: files were moved, deleted and added, and roots are new, have another name, or are gone."""
    files = [path for path in sorted(top.rglob("*")) if path.is_file()]
    for file in rng.sample(files, min(len(files), rng.randint(1, 4))):
        new_place = top / rng.choice(["one", "two", "three"]) / rng.choice(["a", "b", "new"]) / f"{rng.randrange(100)}.txt"
        new_place.parent.mkdir(parents=True, exist_ok=True)
        file.rename(new_place) if rng.random() < 0.7 else file.unlink()
    if rng.random() < 0.5 and (top / ONLY_ONE).exists():  # it can't be read anymore
        set_mtime(top / ONLY_ONE, FIXED_MTIME + 100)
        (top / ONLY_ONE).chmod(0)
    write(top / "three/c/1.txt", rng.choice(TEXTS))
    names = [root.name for root in list_roots(db)]
    for name in rng.sample([*names, "three"], rng.randint(2, len(names) + 1)):
        with suppress(HashtrailError):  # that disk isn't connected
            scan(db, top / name, rng)
    for name in rng.sample([name for name in names if name != "one"], 2):
        root = require_root(db, name)
        rename_root(db, root, f"{name} (old)") if rng.random() < 0.5 else forget_root(db, root)
    for text in (TEXTS[0], TEXTS[3]):  # discarded on purpose
        mark_as_discarded(db, plan_discarding(db, sha256(text).hex()))


def questions_about(db: sqlite3.Connection, top: Path) -> dict[str, Callable[[sqlite3.Connection], object]]:
    """Everything that people ask, with the roots as they were when they asked."""
    one, two = require_root(db, "one"), require_root(db, "two")
    for number, text in enumerate(TEXTS):
        write(top / f"card/{number}.txt", text)
    card = read_outside_folder(db, top / "card")
    disk = what_if_disks_die(db)[0].name
    return {
        "covered": lambda db: check_coverage(db, one, "a"),
        "covered, catalog only": lambda db: check_coverage(db, one, "", look_at_disks=False),
        "a memory card": lambda db: check_outside_folder(db, card),
        "cleanup": lambda db: plan_cleanup(db, one, "a", also_inside=True),
        "rescue": lambda db: plan_copying(db, one, "a", top / "target"),
        "states of a folder": lambda db: folder_states(db, two, ""),
        "rebuild": lambda db: plan_rebuilding(db, two, "", top / "target"),
        "compare": lambda db: compare_folders(db, one, "", two, ""),
        "what if a disk dies": lambda db: what_if_disks_die(db),
        "retire a disk": lambda db: plan_retiring(db, disk),
        "what is only there": lambda db: files_only_on(db, disk),
        "unique": lambda db: files_without_copy_in_other_roots(db, one),
        "lost": lambda db: find_lost_contents(db),
        "damaged": lambda db: find_damaged_files(db),
        "dupes": lambda db: find_duplicates(db),
        "how many dupes": lambda db: summarize_duplicates(db),
        "dupes --by-folder": lambda db: [(str(waste), waste.wasted_files) for waste in find_wasteful_folders(db)],
        "dirs": lambda db: find_similar_folders(db, min_overlap=0.1, min_common=1),
        "find": lambda db: find_files(db, FileQuery(words=".txt", also_gone=True)),
        "where": lambda db: [sightings_of_content(db, sha256(text)) for text in TEXTS[:1]],
        "copies of a damaged file": lambda db: describe_copies(sightings_of_content(db, sha256(TEXTS[1]))),
        "roots": lambda db: root_summaries(db),
        "scan all": lambda db: roots_to_scan_again(db),
        "automatic scans": lambda db: describe_automatic_scans(db, top / "catalog.db"),
        "doubts about places": lambda db: doubts_about_places(db),
        "doubts about copies": lambda db: doubts_about_copies(db),
        "doubts about unknown files": lambda db: doubts_about_unknown_files(db),
        "doubts about whole folders": lambda db: doubts_about_whole_folders(db),
        "doubts about backups": lambda db: doubts_about_backups(db, one),
        "doubts about backups on the same disk": lambda db: doubts_about_same_disk(db, one),
        "doubts about old scans": lambda db: doubts_about_old_scans(db),
        "doubts about losses": lambda db: doubts_about_losses(db),
        "discard": lambda db: plan_discarding(db, "one:a"),
        "what was discarded": lambda db: list_discards(db),
        "lookalikes": lambda db: find_lookalike_roots(db, one),
        "pairs of lookalikes": lambda db: find_lookalike_pairs(db),
    }


def answer(ask: Callable[[sqlite3.Connection], object], catalog: Path, before_question: Callable[[int], None] = lambda number: None):
    """Also returns how many questions to the catalog that took. `before_question` is called before each one, with its number."""
    count = 0

    def trace(statement: str) -> None:
        nonlocal count
        before_question(count)
        count += 1

    with closing(open_catalog(catalog)) as db:
        db.set_trace_callback(trace)
        try:
            return repr(ask(db)), count
        except HashtrailError as error:
            return error.message, count


def replace_content(catalog: Path, new_one: Path) -> None:
    """All at once, as another program does it with a `commit()`."""
    with closing(sqlite3.connect(new_one)) as source, closing(sqlite3.connect(catalog)) as target:
        source.backup(target)


@pytest.mark.parametrize("has_write_ahead_log", [True, False])
def test_other_programs_never_have_to_wait_for_an_answer(tmp_path, monkeypatch, has_write_ahead_log):
    """Without SQLite's write-ahead log, as on some network disks, a scan would fail if an answer took too long."""
    if not has_write_ahead_log:
        monkeypatch.setattr(database, "_use_write_ahead_log", lambda db: None)

    @about_one_moment
    def ask(db) -> tuple[int, int]:
        first = db.execute("SELECT highest FROM used_scan_ids").fetchone()[0]
        with closing(sqlite3.connect(tmp_path / "catalog.db", timeout=0)) as other_program:  # it doesn't wait at all
            other_program.execute("UPDATE used_scan_ids SET highest = highest + 1")
            other_program.commit()
        return first, db.execute("SELECT highest FROM used_scan_ids").fetchone()[0]

    with closing(open_catalog(tmp_path / "catalog.db")) as db:
        assert ask(db) == ((0, 0) if has_write_ahead_log else (0, 1))
        assert not db.in_transaction and ask(db)[0] == 1  # the next answer is about another moment


def test_file_that_is_moved_is_never_in_both_folders(tmp_path):
    """Else, they would seem to be the same, and somebody could delete one of them. But the file is only there once."""
    disks, before, after, live = (tmp_path / name for name in ("disks", "before.db", "after.db", "live.db"))
    for name in ("one/a.jpg", "one/b.jpg", "two/b.jpg"):
        write(disks / name, TEXTS[name.endswith("b.jpg")])
    with closing(open_catalog(before)) as db:
        for name in ("one", "two"):
            scan_tree(db, disks / name, name)
        one, two = require_root(db, "one"), require_root(db, "two")
    shutil.copyfile(before, after)
    (disks / "one/a.jpg").rename(disks / "two/a.jpg")
    with closing(open_catalog(after)) as db:
        for name in ("one", "two"):
            scan_tree(db, disks / name, name)
    open_catalog(live).close()
    _, count = answer(lambda db: compare_folders(db, one, "", two, ""), before)
    for moment in range(count):
        replace_content(live, before)
        found, _ = answer(
            lambda db: compare_folders(db, one, "", two, "").are_same, live, lambda number: replace_content(live, after) if number == moment else None
        )
        assert found == "False", f"before question {moment + 1} of {count}"


@pytest.mark.parametrize("seed", SEEDS)
def test_every_answer_is_about_one_moment(tmp_path, seed):
    rng, top = random.Random(seed), tmp_path / "disks"
    before, after, live = (tmp_path / f"{name}.db" for name in ("before", "after", "live"))
    with closing(open_catalog(before)) as db:
        make_world(db, top, rng)
        questions = questions_about(db, top)
    shutil.copyfile(before, after)
    with closing(open_catalog(after)) as db:
        change_something(db, top, rng)
    open_catalog(live).close()

    mixtures = []
    for name, ask in questions.items():
        (answer_before, count), (answer_after, _) = answer(ask, before), answer(ask, after)
        for moment in range(count):
            replace_content(live, before)
            try:
                found, _ = answer(ask, live, lambda number: replace_content(live, after) if number == moment else None)
            except Exception as error:  # e.g. a file that the next question doesn't find anymore
                found = repr(error)
            if found not in (answer_before, answer_after):
                mixtures.append(f"{name}, before question {moment + 1} of {count}: {found}")
    assert not mixtures, "\n".join(mixtures)


COMMANDS = (
    ("unique", "one"), ("unique", "two", "--other", "one"), ("lost",), ("disks",), ("dupes",), ("dupes", "--by-folder"),
    ("dirs", "--min-common", "1", "--min-overlap", "0.1"), ("find", ".txt"), ("where", "two:a/1.txt"), ("compare", "one:", "two:"), ("covered", "one:a"),
)  # fmt: skip


@pytest.mark.parametrize("seed", range(3))
def test_answers_and_their_doubts_are_about_the_same_moment(tmp_path, monkeypatch, seed):
    """A command asks for the answer, and then why it may be wrong. If a scan gets to its end in between, the answer is from before that, but the
    doubt is gone: "everything has a backup", although neither the catalog before nor the one after that says so."""
    rng, top = random.Random(seed), tmp_path / "disks"
    before, after, live = (tmp_path / f"{name}.db" for name in ("before", "after", "live"))
    with closing(open_catalog(before)) as db:
        make_world(db, top, rng)
    shutil.copyfile(before, after)
    with closing(open_catalog(after)) as db:
        change_something(db, top, rng)
    open_catalog(live).close()

    def ask_with(command: tuple[str, ...]) -> Callable[[sqlite3.Connection], str]:
        def ask(db: sqlite3.Connection) -> str:
            monkeypatch.setattr(sys.modules["hashtrail.cli.app"], "open_catalog", lambda path, must_exist: db)
            result = CliRunner().invoke(app, ["--catalog", str(live), *command], env={"COLUMNS": "300"})
            return f"{result.exit_code} {result.output} {result.exception!r}"

        return ask

    mixtures = []
    for command in COMMANDS:
        ask = ask_with(command)
        (answer_before, count), (answer_after, _) = answer(ask, before), answer(ask, after)
        for moment in sorted(rng.sample(range(count), min(count, 8))):
            replace_content(live, before)
            found, _ = answer(ask, live, lambda number: replace_content(live, after) if number == moment else None)
            if found not in (answer_before, answer_after):
                mixtures.append(f"{' '.join(command)}, before question {moment + 1} of {count}: {found}")
    assert not mixtures, "\n".join(mixtures)
