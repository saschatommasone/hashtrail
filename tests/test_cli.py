"""Tests of the command line, run in-process."""

import inspect
import json
import os
import shutil
import signal
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hashtrail import __version__
from hashtrail.cli import app, run
from hashtrail.cli.scan_progress import ScanDisplay

from helpers import FIXED_MTIME, copy_folder, set_mtime, two_ways_to_write, unplug, write_files


def run_cli(catalog, *arguments):
    return CliRunner().invoke(app, ["--catalog", str(catalog), *map(str, arguments)])


def run_program(monkeypatch, capsys, catalog, *arguments) -> tuple[int, str]:
    """Run the installed program's entry point, which also shows errors. Returns (exit code, stderr)."""
    monkeypatch.setattr("sys.argv", ["hashtrail", "--catalog", str(catalog), *map(str, arguments)])
    with pytest.raises(SystemExit) as exit_info:
        run()
    return exit_info.value.code or 0, capsys.readouterr().err


def test_version_is_shown_without_touching_the_catalog(tmp_path):
    result = run_cli(tmp_path / "catalog.db", "--version")
    assert result.exit_code == 0 and result.stdout == f"hashtrail {__version__}\n"
    assert list(tmp_path.iterdir()) == []


def test_scan_then_list_roots_and_scans(tmp_path):
    folder = tmp_path / "data"
    write_files(folder, {"a.txt": "alpha", "b/c.txt": "charlie"})
    catalog = tmp_path / "catalog.db"

    result = run_cli(catalog, "scan", str(folder), "--root", "data")
    assert result.exit_code == 0, result.output
    assert "data: 2 new files" in result.stdout and "Next: scan more folders" in result.stdout
    assert f"Created a new catalog: {catalog}" in result.stderr

    roots = json.loads(run_cli(catalog, "roots", "--format", "json").stdout)
    assert [(root["name"], root["files"]) for root in roots] == [("data", 2)]

    scans = json.loads(run_cli(catalog, "scans", "-f", "json").stdout)
    assert [(scan["status"], scan["added"]) for scan in scans] == [("complete", 2)]

    table = run_cli(catalog, "roots").stdout
    assert "data" in table
    assert "Next: scan more folders" not in run_cli(catalog, "scan", str(folder)).stdout  # that is only for a new root


def test_scan_verify_reports_silent_changes_and_intact_copies(tmp_path):
    folder = tmp_path / "data"
    write_files(folder, {"a.txt": "alpha", "copy/a.txt": "alpha"})
    catalog = tmp_path / "catalog.db"
    run_cli(catalog, "scan", str(folder))
    (folder / "a.txt").write_text("ALPHA")
    set_mtime(folder / "a.txt", FIXED_MTIME)

    result = run_cli(catalog, "scan", str(folder), "--verify")
    assert result.exit_code == 1
    assert "1 file changed without being saved" in result.stdout
    assert "data:copy/a.txt" in result.stdout  # an intact copy of the old content
    assert run_cli(catalog, "scan", str(folder), "--verify").exit_code == 0  # nothing new since


def test_dupes_as_table_and_json(tmp_path):
    folder = tmp_path / "data"
    write_files(folder, {"a.txt": "same", "b/c.txt": "same", "d.txt": "other"})
    catalog = tmp_path / "catalog.db"
    run_cli(catalog, "scan", str(folder))

    rows = json.loads(run_cli(catalog, "dupes", "--format", "json").stdout)
    assert [row["location"] for row in rows] == ["data:a.txt", "data:b/c.txt"]
    assert rows[0]["copies"] == 2 and rows[0]["wasted"] == 4

    table = run_cli(catalog, "dupes").stdout
    assert "1 content exists more than once" in table

    unknown_root = run_cli(catalog, "dupes", "--root", "nope")
    assert unknown_root.exit_code != 0


def test_root_names_with_umlauts_can_be_used_as_filters(tmp_path):
    from_finder, typed = two_ways_to_write("Bücher")
    write_files(tmp_path / from_finder, {"a.txt": "same", "b.txt": "same", "c/a.txt": "same", "gone.txt": "gone"})
    catalog = tmp_path / "catalog.db"
    run_cli(catalog, "scan", tmp_path / from_finder)
    (tmp_path / from_finder / "gone.txt").unlink()
    run_cli(catalog, "scan", typed)
    for name in (from_finder, typed):
        assert "a.txt" in run_cli(catalog, "dupes", "--root", name).stdout
        assert "gone.txt" in run_cli(catalog, "lost", "--root", name).stdout
        assert run_cli(catalog, "dirs", "--root", name, "--min-common", "1").exit_code == 0


def test_dirs_finds_a_copied_folder(tmp_path):
    folder = tmp_path / "data"
    write_files(folder, {"old/1.txt": "one", "old/2.txt": "two", "new/1.txt": "one", "new/2.txt": "two", "new/3.txt": "x"})
    catalog = tmp_path / "catalog.db"
    run_cli(catalog, "scan", str(folder))

    [pair] = json.loads(run_cli(catalog, "dirs", "-f", "json").stdout)
    assert (pair["folder_a"], pair["folder_b"], pair["a_in_b"], pair["common_files"]) == ("data:old", "data:new", 1.0, 2)
    assert "all of A is also in B" in run_cli(catalog, "dirs").stdout


def test_diff_shows_changes_of_the_latest_scan(tmp_path):
    folder = tmp_path / "data"
    write_files(folder, {"a.txt": "alpha"})
    catalog = tmp_path / "catalog.db"
    run_cli(catalog, "scan", str(folder))
    write_files(folder, {"b.txt": "bravo"})
    run_cli(catalog, "scan", str(folder))

    rows = json.loads(run_cli(catalog, "diff", "data", "-f", "json").stdout)
    assert rows == [{"change": "added", "path": "b.txt", "was_at": None, "size": 5}]
    assert "1 added" in run_cli(catalog, "diff", "data", "--from", "1", "--to", "2").stdout
    run_cli(catalog, "scan", "data")  # its name is enough to scan it again
    assert "Nothing changed in data from scan 2 to scan 3" in run_cli(catalog, "diff", "data").stdout
    assert run_cli(catalog, "diff", "data", "--from", "2", "--to", "1").exit_code != 0


def test_history_and_where(tmp_path):
    folder = tmp_path / "data"
    write_files(folder, {"a.txt": "alpha", "copy/a.txt": "alpha"})
    catalog = tmp_path / "catalog.db"
    run_cli(catalog, "scan", str(folder))

    [version] = json.loads(run_cli(catalog, "history", "data:a.txt", "-f", "json").stdout)
    assert (version["version"], version["removed_at"]) == (1, None)
    assert run_cli(catalog, "history", "data:never.txt").exit_code != 0

    places = json.loads(run_cli(catalog, "where", str(folder / "a.txt"), "-f", "json").stdout)
    assert [place["location"] for place in places] == ["data:a.txt", "data:copy/a.txt"]
    assert "This content is in 2 places now." in run_cli(catalog, "where", "data:a.txt").stdout
    # Normal paths work as well, also for files that are gone.
    (folder / "a.txt").unlink()
    run_cli(catalog, "scan", folder)
    assert run_cli(catalog, "history", folder / "a.txt").exit_code == 0
    assert "This content is in only 1 place now, and was in 1 other place before." in run_cli(catalog, "where", folder / "a.txt").stdout


def test_scan_of_a_folder_names_the_folder(tmp_path):
    write_files(tmp_path / "data", {"a.txt": "a", "sub/b.txt": "b"})
    assert "data: 2 new files" in run_cli(tmp_path / "catalog.db", "scan", tmp_path / "data").stdout
    assert "data:sub: 1 unchanged file" in run_cli(tmp_path / "catalog.db", "scan", tmp_path / "data/sub").stdout


def test_covered_unique_and_lost(tmp_path):
    folder = tmp_path / "data"
    write_files(folder, {"old/a.txt": "alpha", "new/a.txt": "alpha", "old/only.txt": "only"})
    catalog = tmp_path / "catalog.db"
    run_cli(catalog, "scan", str(folder))

    not_covered = run_cli(catalog, "covered", "data:old")
    assert not_covered.exit_code == 1  # old/only.txt has no other copy
    assert "1 of its 2 files can't be found anywhere else" in not_covered.stdout
    assert "data:old/only.txt" in not_covered.stdout
    is_covered = run_cli(catalog, "covered", folder / "new")
    assert is_covered.exit_code == 0 and "also exists somewhere else" in is_covered.stdout

    files = json.loads(run_cli(catalog, "unique", "data", "-f", "json").stdout)
    assert {file["location"] for file in files} == {"data:old/a.txt", "data:new/a.txt", "data:old/only.txt"}

    write_files(tmp_path / "copy", {"1.txt": "alpha", "2.txt": "only"})
    run_cli(catalog, "scan", tmp_path / "copy")
    answers = {
        (): "All files of data also exist in another root.",
        ("--other", "copy"): "All files of data also exist in copy.",
        ("--min-size", "5"): "All files with at least 5 B of data also exist in another root.",  # nobody has asked about the smaller ones
    }
    for options, answer in answers.items():
        assert answer in run_cli(catalog, "unique", "data", *options).stdout
    run_cli(catalog, "forget", "copy", "--yes")

    (folder / "old/only.txt").unlink()
    run_cli(catalog, "scan", str(folder))
    [lost] = json.loads(run_cli(catalog, "lost", "-f", "json").stdout)
    assert lost["last_location"] == "data:old/only.txt"


def test_covered_tells_by_its_exit_code_whether_the_copies_were_seen_just_now(tmp_path):
    # So that "hashtrail covered X && rm -r X" doesn't rely on what a disk contained some time ago.
    catalog = tmp_path / "catalog.db"
    write_files(tmp_path / "laptop", {"a.txt": "alpha"})
    copy_folder(tmp_path / "laptop", tmp_path / "disks/usb")
    run_cli(catalog, "scan", tmp_path / "laptop")
    run_cli(catalog, "scan", tmp_path / "disks/usb")
    assert run_cli(catalog, "covered", "laptop:").exit_code == 0

    unplug(tmp_path / "disks/usb")
    result = run_cli(catalog, "covered", "laptop:")
    assert result.exit_code == 3 and "According to the last scans" in result.stdout
    assert "The copies in usb can't be looked at right now" in result.stdout
    assert run_cli(catalog, "covered", "laptop:", "--catalog-only").exit_code == 0  # that was asked for


def test_named_root_that_looks_like_the_same_folder_is_never_exit_code_0(tmp_path):
    """`hashtrail covered usb: --in old-usb && rm -r usb` would delete the only copy if both are the same disk."""
    catalog = tmp_path / "catalog.db"
    write_files(tmp_path / "Backup", {f"{number}.txt": str(number) for number in range(9)})
    run_cli(catalog, "scan", tmp_path / "Backup", "--root", "old-usb")
    (tmp_path / "Backup").rename(tmp_path / "Backup 2")  # the disk has another name now
    run_cli(catalog, "scan", tmp_path / "Backup 2", "--root", "usb")
    assert run_cli(catalog, "covered", "usb:").exit_code == 1
    result = run_cli(catalog, "covered", "usb:", "--in", "old-usb", "--catalog-only")
    assert result.exit_code == 3 and "probably no real copies" in result.stdout and "both are gone" in result.stdout


@pytest.fixture
def lists_of_230(tmp_path) -> Path:
    """A catalog about which each command has 230 things to say: more than any of them shows in a table."""
    catalog = tmp_path / "catalog.db"
    only_here, twice, lost = ({f"{name}/{number}/{name}.txt": f"{name} {number}" for number in range(230)} for name in ("only", "twice", "lost"))
    write_files(tmp_path / "usb", only_here | twice | lost | {"twice/0/z": "z", "a/z": "z"})
    write_files(tmp_path / "nas", twice)
    run_cli(catalog, "scan", tmp_path / "usb")
    run_cli(catalog, "scan", tmp_path / "nas")
    shutil.rmtree(tmp_path / "usb/lost")
    run_cli(catalog, "scan", tmp_path / "usb", "--allow-mass-removal")
    for file in (tmp_path / "nas").rglob("*.txt"):
        details = file.stat()
        file.write_text(file.read_text().replace("twice", "Twice"))
        os.utime(file, ns=(details.st_atime_ns, details.st_mtime_ns))
    return catalog


def test_programs_get_everything(lists_of_230, tmp_path):
    """A table says how much it doesn't show. JSON can't, so whoever reads it would think that 100 files have no backup, and not 230."""
    catalog = lists_of_230
    disk = json.loads(run_cli(catalog, "disks", "-f", "json").stdout)[0]["disk"]
    commands = {
        "covered": ["covered", "usb:only"],
        "rescue": ["rescue", "usb:only", tmp_path / "nas"],
        "unique": ["unique", "usb"],
        "lost": ["lost"],
        "disks": ["disks", disk],
        "rebuild": ["rebuild", "usb:lost", tmp_path / "nas"],
        "dupes": ["dupes"],
        "dirs": ["dirs", "--all", "--min-common", "1"],
        "cleanup": ["cleanup", "nas:twice"],
        "compare": ["compare", "usb:only", "nas:"],
        "find": ["find", "txt"],
        "diff": ["diff", "usb"],
        "damaged": ["damaged"],
        "discard": ["discard", "--show", "1"],
        "skipped": ["skipped", "nas", "--places"],
    }

    def rows(command: str, *options) -> int:
        return len(json.loads(run_cli(catalog, *commands[command], "-f", "json", *options).stdout))

    write_files(tmp_path / "nas", {f"{number}/.DS_Store": "x" for number in range(230)})
    for command in [command for command in commands if command not in ("damaged", "discard")]:
        assert rows(command) >= 230 and rows(command, "--limit", "3") in (3, 6), command  # `dupes` has two rows for each content
        assert rows(command, "--limit", "0") == rows(command)
    assert rows("dupes", "--by-folder") == 2 and rows("dupes", "--by-folder", "--limit", "1") == 1
    run_cli(catalog, "scan", tmp_path / "nas", "--verify")
    run_cli(catalog, "discard", "usb:only")
    for command in ("damaged", "discard"):
        assert rows(command) == 230 and rows(command, "--limit", "3") == 3
    # Whoever adds a command with a list that can be cut off has to add it here, too.
    with_limit = {command.name or command.callback.__name__ for command in app.registered_commands if "limit" in inspect.signature(command.callback).parameters}
    assert with_limit == commands.keys()


def test_programs_hear_the_answer_too(lists_of_230, tmp_path):
    """An empty list doesn't tell whether that is good news: maybe nothing is known about the folder."""
    catalog = lists_of_230
    write_files(tmp_path, {"nas/new.txt": "new", "usb/a/new.txt": "new, too"})

    def aside(*command) -> str:
        result = run_cli(catalog, *command, "-f", "json")
        assert isinstance(json.loads(result.stdout), list)
        return result.stderr

    assert aside("covered", "usb:a").startswith("Don't delete usb:a yet") and "- 1 file new or changed since the last scan" in aside("covered", "usb:a")
    assert json.loads(run_cli(catalog, "rescue", "usb:a", tmp_path / "nas", "-f", "json").stdout) == []
    assert "1 file or folder in it is unknown, so nobody can say whether it has to be copied" in aside("rescue", "usb:a", tmp_path / "nas")
    [disk] = json.loads(run_cli(catalog, "disks", "-f", "json").stdout)
    assert "can't go yet" in aside("retire", disk["disk"]) and "- usb: 1 file new or changed" in aside("retire", disk["disk"])
    assert "because nobody has looked yet" in aside("damaged") and "Never verified: nas, usb. (hashtrail scan ROOT --verify)" in aside("damaged")
    assert "230 of the 230 files in nas:twice could go" in aside("cleanup", "nas:twice", "--keep", "usb:twice")
    assert "- 230 files exist nowhere anymore." in aside("rebuild", "usb:lost", tmp_path / "nas")


def test_answers_that_may_be_too_good_say_so_also_in_json(tmp_path):
    for name in ("laptop", "nas"):
        write_files(tmp_path / name, {"a.jpg": "a", "b.jpg": "b"})
        run_cli(tmp_path / "catalog.db", "scan", tmp_path / name)
    for file in (tmp_path / "nas").iterdir():
        file.unlink()
    assert run_cli(tmp_path / "catalog.db", "scan", "nas").exit_code == 1  # refused: not a single file is left

    for command in (["unique", "laptop"], ["lost"], ["dupes"], ["dirs"]):
        as_table = run_cli(tmp_path / "catalog.db", *command)
        assert "But: The last scan of nas:/ isn't complete" in as_table.stdout
        as_json = run_cli(tmp_path / "catalog.db", *command, "-f", "json")
        assert isinstance(json.loads(as_json.stdout), list) and "But: The last scan of nas:/" in as_json.stderr
    # `where` looks at the disk, so there is no doubt.
    places = run_cli(tmp_path / "catalog.db", "where", "laptop:a.jpg", "-f", "json")
    assert {place["location"]: place["state"] for place in json.loads(places.stdout)} == {
        "laptop:a.jpg": "there",
        "nas:a.jpg": "gone or changed",
    }
    assert places.stderr == ""


def test_places_that_cannot_be_looked_at_are_in_doubt_after_a_refused_scan(tmp_path):
    for name in ("laptop", "mnt/nas"):
        write_files(tmp_path / name, {"a.jpg": "a"})
        run_cli(tmp_path / "catalog.db", "scan", tmp_path / name)
    unplug(tmp_path / "mnt/nas")
    assert "But" not in run_cli(tmp_path / "catalog.db", "where", "laptop:a.jpg").stdout
    (tmp_path / "mnt/nas").mkdir()
    assert run_cli(tmp_path / "catalog.db", "scan", "nas").exit_code == 1  # an empty folder is suspicious
    (tmp_path / "mnt/nas").rmdir()
    answer = run_cli(tmp_path / "catalog.db", "where", "laptop:a.jpg").stdout
    assert "there at the last scan" in answer and "But: The last scan of nas:/ isn't complete" in answer


def test_single_files_are_not_checked_like_folders(tmp_path, monkeypatch, capsys):
    write_files(tmp_path / "data", {"a b.txt": "a"})
    run_cli(tmp_path / "catalog.db", "scan", tmp_path / "data")
    exit_code, message = run_program(monkeypatch, capsys, tmp_path / "catalog.db", "covered", "data:a b.txt")
    assert exit_code == 1 and "data:a b.txt is a file, but this check is for folders." in message
    assert "hashtrail where 'data:a b.txt'" in message


def test_deleting_a_whole_root_can_be_recorded(tmp_path, monkeypatch, capsys):
    catalog = tmp_path / "catalog.db"
    write_files(tmp_path / "old-copy", {"a.txt": "alpha", "only here.txt": "precious"})
    write_files(tmp_path / "photos", {"a.txt": "alpha"})
    run_cli(catalog, "scan", tmp_path / "old-copy")
    run_cli(catalog, "scan", tmp_path / "photos")
    shutil.rmtree(tmp_path / "old-copy")
    assert "The folder of old-copy can't be found anymore" in run_cli(catalog, "lost").stdout

    code, message = run_program(monkeypatch, capsys, catalog, "scan", "old-copy")
    assert code == 1 and "doesn't exist anymore, but the catalog still has its 2 files" in message
    assert "hashtrail scan old-copy --allow-mass-removal" in message and "--root old-copy --moved" in message
    assert run_cli(catalog, "scan", "old-copy", "--allow-mass-removal").exit_code == 0
    lost = run_cli(catalog, "lost").stdout
    assert "old-copy:only here.txt" in lost and "1 content exists nowhere anymore" in lost and "But:" not in lost


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_verify_ends_with_an_error_if_a_file_cannot_be_read(tmp_path):
    catalog = tmp_path / "catalog.db"
    write_files(tmp_path / "data", {"a.txt": "alpha", "b.txt": "bravo"})
    run_cli(catalog, "scan", tmp_path / "data")
    (tmp_path / "data/a.txt").chmod(0)  # like a file on a bad part of the disk
    assert run_cli(catalog, "scan", "data", "--verify").exit_code == 1
    assert run_cli(catalog, "scan", "data").exit_code == 0


def test_typo_in_the_first_scan_leaves_nothing_behind(tmp_path, monkeypatch, capsys):
    code, message = run_program(monkeypatch, capsys, tmp_path / "new/catalog.db", "scan", tmp_path / "Pictrues")
    assert code == 1 and "is not a folder" in message
    assert not os.listdir(tmp_path)


def test_export_to_stdout_and_file(tmp_path):
    folder = tmp_path / "data"
    write_files(folder, {"a.txt": "alpha"})
    catalog = tmp_path / "catalog.db"
    run_cli(catalog, "scan", str(folder))

    relative = run_cli(catalog, "export", "data").stdout
    assert relative.endswith("  a.txt\n")

    target = tmp_path / "out.sha256"
    result = run_cli(catalog, "export", "data", "--at", "1", "--absolute", "-o", str(target))
    assert result.exit_code == 0, result.output
    assert target.read_text().endswith(f"  {folder.resolve()}/a.txt\n")


def test_import_command(tmp_path):
    manifest = tmp_path / "Docs.lst"
    manifest.write_text(" Fri Jan 30 10:00:00 GMT 2026\n *** Docs ***\n\n" + "ab" * 32 + "  /share/Docs/x.pdf\n")
    catalog = tmp_path / "catalog.db"

    result = run_cli(catalog, "import", str(manifest), "--root", "qnap", "--prefix", "/share")
    assert result.exit_code == 0, result.output
    assert "Docs.lst: 1 new file, imported into qnap." in result.stdout
    assert run_cli(catalog, "export", "qnap").stdout == "ab" * 32 + "  Docs/x.pdf\n"


def test_events_are_logged_as_json_lines_next_to_the_catalog(tmp_path):
    folder = tmp_path / "data"
    write_files(folder, {"a.txt": "alpha"})
    run_cli(tmp_path / "catalog.db", "scan", str(folder))

    log_lines = (tmp_path / "hashtrail.log.jsonl").read_text().splitlines()
    events = [json.loads(line) for line in log_lines]
    finished = [event for event in events if event["event"] == "scan.finished"]
    assert finished and finished[0]["root"] == "data" and finished[0]["added"] == 1
    assert "scan_id" in finished[0] and "timestamp" in finished[0]


def test_errors_are_shown_as_one_readable_line(tmp_path, monkeypatch, capsys):
    catalog = tmp_path / "typo.db"
    code, message = run_program(monkeypatch, capsys, catalog, "roots")
    assert code == 1 and message.startswith("Error: There is no catalog at") and message.count("\n") == 1
    assert not os.listdir(tmp_path)  # only looking at something creates neither a catalog nor a log

    (tmp_path / "letter.txt").write_text("not a database " * 100)
    code, message = run_program(monkeypatch, capsys, tmp_path / "letter.txt", "roots")
    assert code == 1 and "is not a hashtrail catalog" in message and message.count("\n") == 1

    write_files(tmp_path / "data", {"a.txt": "alpha"})
    run_cli(catalog, "scan", tmp_path / "data")
    code, message = run_program(monkeypatch, capsys, catalog, "export", "data", "-o", tmp_path / "missing/x.sha256")
    assert (code, message) == (1, f"Error: {tmp_path}/missing/x.sha256: No such file or directory.\n")
    code, message = run_program(monkeypatch, capsys, catalog, "diff", "dta")
    assert (code, message) == (1, "Error: There is no root named 'dta'. Did you mean 'data'?\n")


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write everywhere")
def test_scan_of_a_renamed_disk_says_how_to_go_on(tmp_path, monkeypatch, capsys):
    catalog = tmp_path / "catalog.db"
    write_files(tmp_path / "NO NAME", {"a.txt": "alpha"})
    run_cli(catalog, "scan", str(tmp_path / "NO NAME"))
    (tmp_path / "NO NAME").rename(tmp_path / "usb")
    exit_code, errors = run_program(monkeypatch, capsys, catalog, "scan", "NO NAME")
    assert exit_code == 1
    assert "hashtrail scan NEW_FOLDER --root 'NO NAME' --moved" in errors  # can be copied as it is

    result = run_cli(catalog, "scan", str(tmp_path / "usb"), "--root", "NO NAME", "--moved")
    assert "1 unchanged file" in result.stdout


def test_works_without_a_log_file(tmp_path, monkeypatch):
    write_files(tmp_path / "data", {"a.txt": "alpha"})
    run_cli(tmp_path / "catalog.db", "scan", tmp_path / "data")
    (tmp_path / "hashtrail.log.jsonl").chmod(0o400)
    result = run_cli(tmp_path / "catalog.db", "roots")
    assert result.exit_code == 0 and "data" in result.stdout
    assert "log_file.not_written" in result.stderr


def test_messages_when_there_is_nothing_to_show(tmp_path):
    catalog = tmp_path / "catalog.db"
    write_files(tmp_path / "data", {"a.txt": "alpha"})
    run_cli(catalog, "scan", tmp_path / "data")
    assert run_cli(catalog, "dupes").stdout == "No duplicates found.\n"
    assert run_cli(catalog, "dirs").stdout == "No similar folders found.\n"
    assert run_cli(catalog, "lost").stdout.startswith("Nothing is lost")
    assert run_cli(catalog, "roots", "--unreadable").stdout == "The last scans could read everything.\n"
    assert json.loads(run_cli(catalog, "dupes", "-f", "json").stdout) == []  # programs still get a list


def test_scan_all_skips_what_is_not_connected(tmp_path):
    catalog = tmp_path / "catalog.db"
    for place in ("laptop", "disks/usb", "old-copy"):
        write_files(tmp_path / place, {"a.txt": place})
        run_cli(catalog, "scan", tmp_path / place)
    unplug(tmp_path / "disks/usb")
    shutil.rmtree(tmp_path / "old-copy")
    write_files(tmp_path / "laptop", {"b.txt": "new"})

    result = run_cli(catalog, "scan", "--all")
    assert result.exit_code == 0, result.output
    assert "laptop: 1 new, 1 unchanged files" in result.stdout
    assert "usb: skipped" in result.stdout and "is not connected" in result.stdout
    assert "old-copy: skipped" in result.stdout and "doesn't exist anymore" in result.stdout
    states = {root["name"]: root["state"] for root in json.loads(run_cli(catalog, "roots", "-f", "json").stdout)}
    assert states == {"laptop": "", "usb": "not connected", "old-copy": "folder is gone"}
    assert run_cli(catalog, "scan").exit_code != 0  # neither a folder nor --all


def test_long_paths_are_not_broken_when_the_output_goes_to_a_file(tmp_path):
    name = "a very long file name " * 8 + ".txt"
    write_files(tmp_path / "data", {f"1/{name}": "same", f"2/{name}": "same"})
    run_cli(tmp_path / "catalog.db", "scan", tmp_path / "data")
    assert f"data:1/{name}" in run_cli(tmp_path / "catalog.db", "dupes").stdout


def test_managing_roots(tmp_path):
    catalog = tmp_path / "catalog.db"
    write_files(tmp_path / "data", {"a.txt": "alpha", "b.tmp": "temporary"})
    run_cli(catalog, "scan", tmp_path / "data")

    assert "*.tmp" in run_cli(catalog, "excludes", "data", "--add", "*.tmp").stdout
    assert "1 removed, 1 unchanged files" in run_cli(catalog, "scan", "data").stdout
    assert "own patterns: none" in run_cli(catalog, "excludes", "data", "--remove", "*.tmp").stdout

    assert run_cli(catalog, "rename", "data", "laptop").exit_code == 0
    assert "laptop" in run_cli(catalog, "roots").stdout

    refused = CliRunner().invoke(app, ["--catalog", str(catalog), "forget", "laptop"], input="n\n")
    assert refused.exit_code != 0 and "laptop" in run_cli(catalog, "roots").stdout
    assert run_cli(catalog, "forget", "laptop", "--yes").exit_code == 0
    assert "The catalog is empty" in run_cli(catalog, "roots").stdout
    assert (tmp_path / "data/a.txt").exists()


def test_similar_folders_in_different_roots_or_in_the_same_one(tmp_path, monkeypatch, capsys):
    catalog = tmp_path / "catalog.db"
    write_files(tmp_path / "laptop", {"a/1": "1", "a/2": "2", "b/1": "1", "b/2": "2", "c/3": "3"})
    write_files(tmp_path / "nas", {"x/1": "1", "x/2": "2", "y/4": "4"})
    for root in ("laptop", "nas"):
        run_cli(catalog, "scan", tmp_path / root)

    def pairs(*options) -> set[tuple[str, str]]:
        rows = json.loads(run_cli(catalog, "dirs", *options, "-f", "json").stdout)
        return {(row["folder_a"], row["folder_b"]) for row in rows}

    assert pairs("--within-roots") == {("laptop:a", "laptop:b")}
    assert pairs("--across-roots") == {("laptop:a", "nas:x"), ("laptop:b", "nas:x")}
    assert pairs() == pairs("--within-roots") | pairs("--across-roots")
    code, message = run_program(monkeypatch, capsys, catalog, "dirs", "--within-roots", "--across-roots")
    assert code == 1 and "use --across-roots or --within-roots" in message


def test_first_ctrl_c_stops_a_scan_in_good_order_the_second_one_at_once():
    handler_before = signal.getsignal(signal.SIGINT)
    with ScanDisplay() as display:
        assert not display.should_stop()
        os.kill(os.getpid(), signal.SIGINT)
        assert display.should_stop()
        with pytest.raises(KeyboardInterrupt):
            os.kill(os.getpid(), signal.SIGINT)
    assert signal.getsignal(signal.SIGINT) is handler_before


def test_stopped_scan_says_so(tmp_path, monkeypatch):
    write_files(tmp_path / "data", {"a.txt": "alpha"})
    monkeypatch.setattr(ScanDisplay, "should_stop", lambda self: True)
    result = run_cli(tmp_path / "catalog.db", "scan", tmp_path / "data")
    assert result.exit_code == 130 and "scan again to continue" in result.stderr


def test_odd_input_is_explained_or_understood(tmp_path, monkeypatch, capsys):
    catalog = tmp_path / "catalog.db"
    write_files(tmp_path / "data", {"~$letter.docx": "lock", "a.txt": "a", "a.txt ": "with a space", "~nobody/b.txt": "b"})
    run_cli(catalog, "scan", tmp_path / "data")
    for wrong in (
        ["diff", "data", "--from", "0001-01-01"],
        ["export", "data", "--at", "9" * 30],
        ["export", "data", "--at", "²"],
        ["covered", ""],
        ["scan", ""],
        ["covered", "data:../elsewhere"],
        ["where", "~nobody/missing"],
    ):
        code, message = run_program(monkeypatch, capsys, catalog, *wrong)
        assert code == 1 and message.startswith("Error: ") and "Traceback" not in message, wrong
    assert run_cli(catalog, "dupes", "--min-size", "999999999PB", "--limit", "9" * 30).stdout == "No duplicates found.\n"

    monkeypatch.chdir(tmp_path / "data")
    assert "data:~$letter.docx" in run_cli(catalog, "where", "~$letter.docx").stdout  # not somebody's home folder
    [place] = json.loads(run_cli(catalog, "where", "data:a.txt ", "-f", "json").stdout)
    assert place["location"] == "data:a.txt "  # another file than a.txt
    assert "data:~nobody/b.txt" in run_cli(catalog, "covered", "data:.//~nobody/").stdout


ODD_VALUES = [
    "", " ", ":", "::", "data:..", "data://sub//./", "data:missing/x", "a\nb", "data:a\nb", "\udcff", "data:\udcff", "%", "*", "[", "\\", "'", "²", "ü" * 3000,
    "data:" + "x" * 3000, "9" * 30, "nan", "1e9", "5 KiB", "2026", "2026-13-01", "0001-01-01", "1600", "3026", "9999-12-31", "2026-01-01 25:00", "ssh://", "smb://nas/x", "last",
]  # fmt: skip
# Commands that only look, with "?" where the odd value goes.
ONLY_LOOKING = """
    scans ? / export ? / export data --at ? / diff ? / diff data --from ? / diff data --to ? / history ? / where ? / find ? / find a ? / find --from ? / find --until ?
    find --min-size ? / find --max-size ? / find a -r ? / dupes -r ? / dupes --min-size ? / dupes --limit ? / dupes --by-folder --min-size ? / dirs -r ? / dirs --min-size ?
    dirs --min-overlap ? / compare data:sub ? / compare ? data:sub / cleanup ? / cleanup data: --keep ? / cleanup data: --min-size ? / covered ? / covered data: --in ?
    rescue ? copies / rescue data:sub ? / rescue data:sub copies --in ? / unique ? / unique data --other ? / unique data --min-size ? / lost -r ? / excludes ? / schedule ?
"""


@pytest.mark.parametrize("command", [part.strip() for line in ONLY_LOOKING.strip().splitlines() for part in line.split(" / ")])
def test_odd_values_never_lead_to_an_unexpected_error(tmp_path, monkeypatch, capsys, command):
    write_files(tmp_path / "data", {"a.txt": "a", "sub/b.txt": "a", "sub/c.txt": "c"})
    (tmp_path / "copies").mkdir()
    monkeypatch.chdir(tmp_path)
    run_cli(tmp_path / "catalog.db", "scan", "data")
    for value in ODD_VALUES:
        arguments = [value if part == "?" else part for part in command.split()]
        _, errors = run_program(monkeypatch, capsys, tmp_path / "catalog.db", *arguments)
        assert "Traceback" not in errors, arguments


def test_damaged_catalog_is_explained_in_one_line(tmp_path, monkeypatch, capsys):
    catalog = tmp_path / "catalog.db"
    write_files(tmp_path / "data", {f"{number}.txt": str(number) for number in range(300)})
    run_cli(catalog, "scan", tmp_path / "data")
    content = bytearray(catalog.read_bytes())
    content[8192:-4096] = b"\xab" * (len(content) - 8192 - 4096)
    catalog.write_bytes(content)
    code, message = run_program(monkeypatch, capsys, catalog, "roots")
    assert code == 1 and message.startswith("Error: The catalog is damaged") and message.count("\n") == 1
    assert "Traceback" in (tmp_path / "hashtrail.log.jsonl").read_text()  # the details are in the log
