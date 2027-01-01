"""Tests of rebuilding a folder as it was before: the plan, and the script that hashtrail writes for it.

The script is really run here, with invented files.
"""

import json
import os
import random
import shutil
import signal
import subprocess
import time
from contextlib import suppress
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hashtrail.analysis.rebuilding import RebuildPlan, folder_states, plan_rebuilding
from hashtrail.catalog.roots import require_root, set_root_excludes
from hashtrail.cli import app
from hashtrail.errors import HashtrailError
from hashtrail.importing.manifest import import_manifests
from hashtrail.rebuild_script import save_script
from hashtrail.scan.excludes import ExcludeRules
from hashtrail.scan.targets import resolve_location

from helpers import FIXED_MTIME, SHELLS, interrupt_question, listen_to_signals, replace_by_link, scan_tree, set_mtime, sha256, unplug, write_files
from test_cleanup import ODD_NAMES


def scan(db, tmp_path: Path, **roots: dict[str, str]) -> None:
    for name, files in roots.items():
        write_files(tmp_path / name, files)
        scan_tree(db, tmp_path / name, name, allow_mass_removal=True)


def plan(db, tmp_path: Path, folder: str, target: str = "new", **options) -> RebuildPlan:
    (tmp_path / target).mkdir(exist_ok=True)
    return plan_rebuilding(db, *resolve_location(db, folder), tmp_path / target, **options)


def run(script: Path, *arguments: str, answer: str = "y\n", shell: str = "/bin/sh") -> subprocess.CompletedProcess:
    return subprocess.run(
        [*shell.split(), str(script), *arguments], input=answer, capture_output=True, text=True, errors="replace", timeout=60, preexec_fn=listen_to_signals
    )


def files_in(folder: Path) -> dict[str, str]:
    return {path.relative_to(folder).as_posix(): path.read_text() for path in folder.rglob("*") if path.is_file()}


def test_deleted_folder_is_rebuilt_from_two_disks(db, tmp_path):
    trip = {"Trip/a.jpg": "a", "Trip/x/b.jpg": "b", "Trip/x/c.jpg": "c", "Trip/d.jpg": "d"}
    scan(db, tmp_path, usb=trip | {"keep": "keep"}, nas={"other name": "a", "Trip/b.jpg": "b"}, laptop={"c": "c"})
    set_mtime(tmp_path / "nas/other name", FIXED_MTIME + 500)  # the copies have other dates
    scan_tree(db, tmp_path / "nas", "nas")
    for name in trip:
        (tmp_path / "usb" / name).unlink()
    scan_tree(db, tmp_path / "usb", "usb", allow_mass_removal=True)
    made = plan(db, tmp_path, "usb:Trip")
    assert {file.path: file.copy.label for file in made.files} == {"a.jpg": "nas:other name", "x/b.jpg": "nas:Trip/b.jpg", "x/c.jpg": "laptop:c"}
    assert [(file.path, file.why) for file in made.missing] == [("d.jpg", "it exists nowhere anymore")]
    assert made.verdict.startswith("3 of the 4 files of usb:Trip, as it was on ") and made.remarks == ("1 file exists nowhere anymore.",)
    save_script(made, tmp_path / "rebuild.sh")
    assert "3 could be rebuilt" in run(tmp_path / "rebuild.sh", "--check").stdout and not files_in(tmp_path / "new")
    assert "Nothing was changed" in run(tmp_path / "rebuild.sh", answer="n\n").stdout and not files_in(tmp_path / "new")
    result = run(tmp_path / "rebuild.sh")
    assert (result.returncode, result.stderr) == (0, "") and "3 rebuilt, 0 there already, 0 not possible." in result.stdout
    assert files_in(tmp_path / "new") == {"a.jpg": "a", "x/b.jpg": "b", "x/c.jpg": "c"}
    assert (tmp_path / "new/a.jpg").stat().st_mtime == FIXED_MTIME  # the date that it had, not that of the copy
    assert "0 rebuilt, 3 there already" in run(tmp_path / "rebuild.sh").stdout  # once more
    again = plan(db, tmp_path, "usb:Trip")
    assert again.there_count == 3 and not again.files
    with pytest.raises(HashtrailError, match="no script to save"):
        save_script(again, tmp_path / "rebuild.sh")


def test_states_of_a_folder(db, tmp_path):
    scan(db, tmp_path, usb={"P/1": "1", "other": "x"})
    scan(db, tmp_path, usb={"P/2": "22", "P/y/3": "3"})
    scan(db, tmp_path, usb={"other 2": "no matter"})
    (tmp_path / "usb/P/1").unlink()
    write_files(tmp_path / "usb", {"P/2": "changed"})
    set_mtime(tmp_path / "usb/P/2", FIXED_MTIME + 9)
    scan_tree(db, tmp_path / "usb", "usb")
    usb = require_root(db, "usb")
    assert [(state.scan_id, state.files, state.bytes) for state in folder_states(db, usb, "P")] == [(4, 2, 8), (2, 3, 4), (1, 1, 1)]
    assert plan(db, tmp_path, "usb:P").state.scan_id == 2  # when it had the most files
    assert plan(db, tmp_path, "usb:P", after_scan=3).state.scan_id == 2  # that scan has changed nothing here
    assert {file.path for file in plan(db, tmp_path, "usb:P", after_scan=1).missing} == {"1"}
    now = plan(db, tmp_path, "usb:P", after_scan=4)  # not what was gone already, or had another content
    assert {file.path: file.sha256 for file in now.files} == {"2": sha256("changed"), "y/3": sha256("3")} and not now.missing
    with pytest.raises(HashtrailError, match="has never seen files in usb:Q"):
        folder_states(db, usb, "Q")
    with pytest.raises(HashtrailError, match="no files in this folder at that time"):
        plan(db, tmp_path, "usb:P/y", after_scan=1)


def test_former_state_in_the_same_place(db, tmp_path):
    """What is still there stays as it is, and what has another content by now isn't replaced."""
    scan(db, tmp_path, usb={"P/same": "same", "P/gone": "gone", "P/changed": "before"}, nas={"gone": "gone", "changed": "before"})
    (tmp_path / "usb/P/gone").unlink()
    write_files(tmp_path / "usb", {"P/changed": "after"})
    scan_tree(db, tmp_path / "usb", "usb")
    made = plan_rebuilding(db, *resolve_location(db, "usb:P"), tmp_path / "usb/P")
    assert made.there_count == 1 and {file.new_file.name for file in made.files} == {"gone", "changed (from usb)"}
    assert any("1 file gets another name or folder" in remark for remark in made.remarks)
    save_script(made, tmp_path / "rebuild.sh")
    run(tmp_path / "rebuild.sh")
    assert files_in(tmp_path / "usb/P") == {"same": "same", "gone": "gone", "changed": "after", "changed (from usb)": "before"}


def test_empty_files_are_not_lost(db, tmp_path):
    """Before, a folder of which everything exists elsewhere was "2 of the 4 files", and two "exist nowhere anymore"."""
    scan(db, tmp_path, usb={"P/a": "aaa", "P/b": "bbb", "P/.keep": "", "Q/empty": ""}, nas={"a": "aaa", "b": "bbb"})
    shutil.rmtree(tmp_path / "usb/P")
    shutil.rmtree(tmp_path / "usb/Q")
    write_files(tmp_path / "usb", {"other": "other"})
    scan_tree(db, tmp_path / "usb", "usb", allow_mass_removal=True)
    made = plan_rebuilding(db, *resolve_location(db, "usb:P"), tmp_path / "usb")
    assert not made.missing and made.verdict.startswith("All 2 files of usb:P") and made.remarks == ("1 empty file is left out.",)
    made = plan_rebuilding(db, *resolve_location(db, "usb:Q"), tmp_path / "usb")
    assert not made.files and made.verdict.startswith("There were only empty files in usb:Q")
    write_files(tmp_path / "nas", {"nothing": ""})  # but if there is a copy, it is brought back
    scan_tree(db, tmp_path / "nas", "nas")
    assert [file.path for file in plan_rebuilding(db, *resolve_location(db, "usb:Q"), tmp_path / "usb").files] == ["empty"]


def test_names_that_scans_skip_are_mentioned(db, tmp_path):
    scan(db, tmp_path, usb={"P/a": "aaa"}, nas={"a": "aaa"})
    set_root_excludes(db, require_root(db, "usb"), ExcludeRules(["*.raw"]).to_text())
    made = plan_rebuilding(db, *resolve_location(db, "usb:P"), tmp_path / "nas")
    assert made.remarks == ("Scans of usb skip *.raw: if there were such files, hashtrail doesn't know them.",)


def test_disks_that_are_not_connected_and_lists(db, tmp_path):
    (tmp_path / "disks").mkdir()
    scan(db, tmp_path, usb={"P/1": "1", "P/2": "2", "P/3": "3", "P/4": "4", "x": "x"}, remote={"3": "3"})
    write_files(tmp_path / "disks/nas", {"1": "1"})
    scan_tree(db, tmp_path / "disks/nas", "nas")
    (tmp_path / "list").write_text(f"{sha256('2').hex()}  /old/2\n")
    import_manifests(db, "old", [tmp_path / "list"], "/old")
    for number in range(1, 5):
        (tmp_path / f"usb/P/{number}").unlink()
    scan_tree(db, tmp_path / "usb", "usb", allow_mass_removal=True)
    unplug(tmp_path / "disks/nas")
    db.execute("UPDATE root SET host = 'ssh://nas' WHERE name = 'remote'")
    made = plan(db, tmp_path, "usb:P")
    assert not made.files and made.verdict.startswith("Nothing of usb:P, as it was on ")
    assert {file.path: file.why for file in made.missing} == {
        "1": "there is a copy in nas, which can't be looked at right now",
        "2": "only an imported list knows a copy, in old",
        "3": "there is a copy in remote, which can't be looked at right now",
        "4": "it exists nowhere anymore",
    }
    assert "1 more file is in nas, according to its last scan. Connect its disk, and look again." in made.remarks
    assert "1 more file is in remote, according to its last scan. It is on another machine: copy them from there yourself." in made.remarks


def test_script_leaves_out_what_is_not_right(db, tmp_path):
    names = ("changed", "gone", "taken", "fine", "copy is a link", "taken by a link", "taken by a broken link")
    scan(db, tmp_path, usb={f"P/{name}": f"text {name}" for name in names} | {"x": "x"}, nas={name: f"text {name}" for name in names})
    for name in names:
        (tmp_path / "usb/P" / name).unlink()
    scan_tree(db, tmp_path / "usb", "usb", allow_mass_removal=True)
    save_script(plan(db, tmp_path, "usb:P"), tmp_path / "rebuild.sh")
    (tmp_path / "nas/changed").write_text("text CHANGED")
    (tmp_path / "nas/gone").unlink()
    (tmp_path / "new/taken").write_text("mine")
    replace_by_link(tmp_path / "nas/copy is a link", tmp_path / "other disk/1")
    (tmp_path / "new/taken by a link").symlink_to(tmp_path / "nas/taken by a link")
    (tmp_path / "new/taken by a broken link").symlink_to("nowhere")
    for arguments, answer in ((["--check"], "1 could be rebuilt"), ([], "1 rebuilt")):
        output = run(tmp_path / "rebuild.sh", *arguments).stdout
        assert output.count("NOT REBUILT") == 6 and f"{answer}, 0 there already, 6 not possible." in output
    assert files_in(tmp_path / "new") == {"taken": "mine", "fine": "text fine", "taken by a link": "text taken by a link"}
    assert (tmp_path / "new/taken by a link").is_symlink() and os.readlink(tmp_path / "new/taken by a broken link") == "nowhere"
    shutil.rmtree(tmp_path / "new")  # e.g. because its disk was ejected
    result = run(tmp_path / "rebuild.sh")
    assert result.returncode == 1 and "This folder is not there" in result.stderr and not (tmp_path / "new").exists()


@pytest.mark.parametrize("shell", SHELLS)
def test_script_in_every_shell_with_odd_names(db, tmp_path, shell):
    odd = {name: f"content of {name}" for name in ODD_NAMES}
    folder = "old $(touch pwned) 'x'"
    scan(db, tmp_path, usb={f"{folder}/{name}": text for name, text in odd.items()} | {"x": "x"}, nas=odd)
    for name in odd:
        (tmp_path / "usb" / folder / name).unlink()
    scan_tree(db, tmp_path / "usb", "usb", allow_mass_removal=True)
    save_script(plan(db, tmp_path, f"usb:{folder}"), tmp_path / "rebuild.sh")
    result = run(tmp_path / "rebuild.sh", shell=shell)
    assert (result.returncode, result.stderr) == (0, "") and files_in(tmp_path / "new") == odd
    assert not list(tmp_path.rglob("pwned")) and not Path("pwned").exists()


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("how", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM])
def test_ctrl_c_ends_the_script_at_once_while_it_asks(db, tmp_path, shell, how):
    scan(db, tmp_path, usb={"P/a": "a", "x": "x"}, nas={"a": "a"})
    (tmp_path / "usb/P/a").unlink()
    scan_tree(db, tmp_path / "usb", "usb", allow_mass_removal=True)
    save_script(plan(db, tmp_path, "usb:P"), tmp_path / "rebuild.sh")
    interrupt_question(tmp_path / "rebuild.sh", shell, how)
    assert files_in(tmp_path / "new") == {}


@pytest.mark.parametrize("seed", range(15))
def test_only_right_files_and_nothing_is_replaced(db, tmp_path, seed):
    """Whatever happens, also if the script is killed: every new file has the content that it had then, and no other file is touched."""
    rng = random.Random(seed)
    then = {f"P/{rng.choice(['', 'x/', 'x/y/'])}{number}": f"content {rng.randrange(20)}" for number in range(14)}
    scan(db, tmp_path, usb=then | {"x": "x"}, nas={f"{number}": f"content {number}" for number in range(20) if rng.random() < 0.8})
    for name in rng.sample(sorted(then), 11):
        (tmp_path / "usb" / name).unlink()
    write_files(tmp_path / "usb", {f"P/{number}": f"later {number}" for number in rng.sample(range(14), 3)})
    scan_tree(db, tmp_path / "usb", "usb", allow_mass_removal=True)
    write_files(tmp_path / "new", {rng.choice(sorted(then))[2:]: rng.choice(["mine", "content 3"]) for _ in range(3)} | {"mine": "mine"})
    target = rng.choice(["new", "usb/P"])
    made = plan(db, tmp_path, "usb:P", target, after_scan=1)
    assert len(made.files) + len(made.missing) + made.there_count == len(then)
    for file in rng.sample(sorted((tmp_path / "nas").iterdir()), 3):
        rng.choice([file.unlink, lambda file=file: file.write_text("changed")])()
    before = {name: files_in(tmp_path / name) for name in ("usb", "nas", "new")}
    if made.files:
        save_script(made, tmp_path / "rebuild.sh")
        for _ in range(3):
            process = subprocess.Popen(["/bin/sh", str(tmp_path / "rebuild.sh")], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            process.stdin.write(b"y\n")
            process.stdin.close()
            time.sleep(rng.random() * 0.2)
            with suppress(PermissionError, ProcessLookupError):  # it has just ended
                os.killpg(process.pid, rng.choice([signal.SIGKILL, signal.SIGHUP, signal.SIGTERM]))
            process.wait()
        run(tmp_path / "rebuild.sh")
    planned = {file.new_file: then[f"P/{file.path}"] for file in made.files}
    for name, files in before.items():
        after = files_in(tmp_path / name)
        assert files.items() <= after.items()
        for path in after.keys() - files.keys():
            assert after[path] == planned[(tmp_path / name).resolve() / path]


def test_command(tmp_path):
    def call(*arguments):
        result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), *arguments], env={"COLUMNS": "250"})
        assert result.exit_code == 0, result.output
        return result.stdout

    for name, files in {"usb": {"P/a": "a", "P/b": "b", "x": "x"}, "nas": {"a": "a"}}.items():
        write_files(tmp_path / name, files)
        call("scan", str(tmp_path / name))
    for name in "ab":
        (tmp_path / "usb/P" / name).unlink()
    call("scan", "usb", "--allow-mass-removal")
    assert [(row["scan"], row["files"]) for row in json.loads(call("rebuild", "usb:P", "-f", "json"))] == [(3, 0), (1, 2)]
    assert "hashtrail rebuild usb:P OTHER_FOLDER --at 1" in call("rebuild", "usb:P")
    (tmp_path / "new").mkdir()
    answer = call("rebuild", "usb:P", str(tmp_path / "new"), "--at", "1", "-o", str(tmp_path / "rebuild.sh"))
    assert "1 of the 2 files of usb:P" in answer and "nas:a" in answer and "it exists nowhere anymore" in answer
    run(tmp_path / "rebuild.sh")
    assert files_in(tmp_path / "new") == {"a": "a"}
