"""The scripts of hashtrail, while one of their commands fails.

A disk can get full, break or be unplugged at any moment, the computer can crash, and somebody else can save a file while a script runs. Here, each
command that changes something fails once in every way that is imaginable. Whatever happens, no content may get lost, the script has to tell the
truth, and if it is started again, it has to finish its work. (For everything else about the scripts, see test_cleanup.py, test_copying.py,
test_rebuilding.py and test_damage.py.)
"""

import itertools
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from hashtrail import cleanup_script, copy_script, rebuild_script, repair_script
from hashtrail.analysis.cleanup import plan_cleanup
from hashtrail.analysis.copying import plan_copying
from hashtrail.analysis.damage import find_damaged_files
from hashtrail.analysis.rebuilding import plan_rebuilding
from hashtrail.catalog.roots import require_root

from helpers import scan_tree, write_files
from test_cleanup import Script
from test_damage import damage

# What a command does instead of its work. "real" is the command itself, $PPID is the script, and $last is the file that the command writes.
FAILS = "exit 1"
FAILS_FROM_NOW_ON = "exit 1  # and so do all after it"
DOES_NOTHING = "exit 0"
WORKS_BUT_SAYS_NO = 'real "$@"; exit 1'
COMPUTER_CRASHES = 'real "$@"; kill -KILL $PPID'
CTRL_C = "kill -INT $PPID; exit 130"
DISK_IS_FULL = 'printf half >"$last"; exit 1'
CTRL_C_IN_THE_MIDDLE = f'printf half >"$last"; {CTRL_C}'
WRITES_RUBBISH = 'printf rubbish >"$last"'
NAME_IS_TAKEN = '[ -e "$last" ] || printf "somebody else" >"$last"; real "$@"'

WAYS = [FAILS, FAILS_FROM_NOW_ON, DOES_NOTHING, WORKS_BUT_SAYS_NO, COMPUTER_CRASHES, CTRL_C]
MORE_WAYS = {"cp": [DISK_IS_FULL, CTRL_C_IN_THE_MIDDLE, WRITES_RUBBISH], "mv": [NAME_IS_TAKEN]}
COMMANDS = {
    "trash": ["trash"],
    "delete": ["mv", "rm"],
    "copy": ["mkdir", "cp", "touch", "mv", "rm", "sync"],
    "rebuild": ["mkdir", "cp", "touch", "mv", "rm", "sync"],
    "repair": ["cp", "touch", "mv", "rm", "sync"],
}


class World:
    """Three folders, and a script for them. Everything can be set back to the beginning, for the next run."""

    def __init__(self, kind: str, command: str, db, tmp_path: Path):
        self.top, self.script = tmp_path / "disks", Script(tmp_path)
        self.arguments = ["--delete"] if kind == "delete" else []
        files = {"a.jpg": "first!", "sub/it's b.jpg": "second"} | ({"c.jpg": "third!"} if kind in ("trash", "delete") else {})
        self.number_of_files = len(files)
        usb, nas, new = (self.top / name for name in ("usb", "nas", "new"))
        write_files(usb, files)
        write_files(nas, files if kind != "copy" else {"other": "other"})
        write_files(new, {"here already": "x"})
        scan_tree(db, usb, "usb")
        scan_tree(db, nas, "nas")
        root = require_root(db, "usb")
        if kind in ("trash", "delete"):
            cleanup_script.save_script(plan_cleanup(db, root, "", [(require_root(db, "nas"), "")]), self.script.file)
            (nas / "c.jpg").write_text("changed since")  # so the script has to leave c.jpg alone
        elif kind == "copy":
            copy_script.save_script(plan_copying(db, root, "", new), self.script.file)
        elif kind == "rebuild":
            for name in files:
                (usb / name).unlink()
            rebuild_script.save_script(plan_rebuilding(db, root, "", new), self.script.file)
        else:
            for name, content in files.items():
                damage(usb / name, content.upper())
            scan_tree(db, usb, "usb", verify=True)
            repair_script.save_script(find_damaged_files(db), self.script.file)
        self._calls, self._what_happens = tmp_path / "calls", tmp_path / "what happens"
        self._stand_in_for(command)
        self.at_first = self.files()
        self.run()
        self.at_the_end = self.files()  # if nothing goes wrong
        self.number_of_calls = len(self._calls.read_text())
        assert self.number_of_calls and self.at_the_end != self.at_first

    def _stand_in_for(self, command: str) -> None:
        """Only written once, because a Mac takes a closer look at every new program."""
        real = f'mv "$1" {shlex.quote(str(self.script.trash))}' if command == "trash" else f'{shutil.which(command, path="/usr/bin:/bin")} "$@"'
        text = f"""#!/bin/sh
            real() {{ {real}; }}
            for last; do :; done
            echo >>{shlex.quote(str(self._calls))}
            . {shlex.quote(str(self._what_happens))}
        """
        program = self.script.file.with_name("programs") / command  # there, the script looks first
        program.write_text(text)
        program.chmod(0o755)

    def files(self) -> dict[str, str]:
        return {str(path): path.read_text() for path in self.top.rglob("*") if path.is_file()}

    def contents(self) -> set[str]:
        """Everything that still exists, also in the Trash."""
        return set(self.files().values()) | {content.decode() for content in self.script.trashed()}

    def set_back(self) -> None:
        for folder in (self.top, self.script.trash):
            shutil.rmtree(folder)
        self.script.trash.mkdir()
        write_files(Path("/"), self.at_first)

    def run(self, way: str = 'real "$@"', number: int = 1) -> subprocess.CompletedProcess:
        """Run the script. This happens when it calls the command for the nth time."""
        self._calls.write_text("")
        when = "-ge" if way == FAILS_FROM_NOW_ON else "-eq"
        self._what_happens.write_text(f"""
            if [ "$(wc -l <{shlex.quote(str(self._calls))})" {when} {number} ]; then
                {way}
            else
                real "$@"
            fi
        """)
        return self.script.run(*self.arguments, answer="y\n" + "skip\n" * 3)


def check_what_it_says(world: World, output: str, was_stopped: bool, case: str) -> None:
    """The numbers at the end are right. And every file with a new name is mentioned: nobody must think that it is gone."""
    now = world.files()
    summary = re.search(r"^\d+ .*\.$", output, re.MULTILINE)[0]  # e.g. "1 copied, 0 there already, 1 not copied."
    numbers = [int(number) for number in re.findall(r"\d+", summary)]
    assert sum(numbers) == world.number_of_files or was_stopped, f"it has forgotten a file: {case}"
    to_do = {path for path in world.at_first | world.at_the_end if world.at_first.get(path) != world.at_the_end.get(path) and "(damaged)" not in path}
    done = [path for path in to_do if now.get(path) == world.at_the_end.get(path)]
    assert numbers[0] == len(done), f"a wrong number: {case}"
    for path in now.keys() - world.at_first.keys():
        assert path in output or path.endswith(".unfinished") or now[path] == "somebody else", f"it says nothing about {path}: {case}"


@pytest.mark.parametrize(("kind", "command"), [(kind, command) for kind, commands in COMMANDS.items() for command in commands])
def test_nothing_is_lost_if_a_command_fails(db, tmp_path, kind, command):
    world = World(kind, command, db, tmp_path)
    all_ways = WAYS + MORE_WAYS.get(command, [])
    for way, number in itertools.product(all_ways, range(1, world.number_of_calls + 1)):
        contents = set(world.at_first.values()) | ({"somebody else"} if way == NAME_IS_TAKEN else set())
        names_that_stay = world.at_first.keys() & world.at_the_end.keys()
        world.set_back()
        result = world.run(way, number)
        case = f"{command} no. {number}: {way}\n{result.stdout}{result.stderr}"
        now = world.files()
        assert contents <= world.contents(), f"something is lost: {case}"
        for path, content in now.items():
            assert content in contents | set(world.at_the_end.values()) or path.endswith(".unfinished"), f"a wrong content in {path}: {case}"
        if result.returncode >= 0:  # it wasn't killed
            check_what_it_says(world, result.stdout, result.returncode == 130, case)
            assert command == "rm" or not [path for path in now if path.endswith(".unfinished")], f"something is left behind: {case}"
            if way != FAILS_FROM_NOW_ON and (kind, command) != ("delete", "mv"):  # there, it can be the mv that brings the old name back
                assert names_that_stay <= now.keys(), f"a file has lost its name: {case}"

        if way == FAILS_FROM_NOW_ON:  # It still fails in the second run. Then the script still says where a file is that has lost its name.
            output, now = world.run(way).stdout, world.files()
            for path in names_that_stay - now.keys():
                assert any(other in output for other in now if now[other] == world.at_first[path]), f"where is {path}? {case}"
        world.run()
        assert contents <= world.contents(), f"something is lost in the second run: {case}"
        if way != NAME_IS_TAKEN:
            assert world.files() == world.at_the_end, f"the second run doesn't finish it: {case}"
