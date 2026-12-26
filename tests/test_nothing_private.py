"""Nothing private may get into this project, e.g. because an example was copied from a real disk.

These tests look for traces of the person who runs them, in every file that git would upload.
"""

import re
import socket
import subprocess
from pathlib import Path

import pytest

PROJECT = Path(__file__).parent.parent


def _git(*arguments: str) -> str:
    try:
        return subprocess.run(["git", *arguments], cwd=PROJECT, capture_output=True, text=True, check=False).stdout
    except FileNotFoundError:
        return ""


@pytest.fixture(scope="module")
def contents() -> dict[str, bytes]:
    """The name and the content of every file that is in the repository, or would be added to it."""
    names = _git("ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0")
    files = {name: PROJECT / name for name in names if name}
    if not files:
        pytest.skip("only possible in a git repository")
    return {name: file.read_bytes() for name, file in files.items() if file.is_file()}


def traces_of(home: str, computer: str, full_name: str, mail: str) -> list[str]:
    """Texts that nobody would write by chance. A single name isn't one: somebody can be called Page or Hunt."""
    traces = [mail.strip()]
    if home.count("/") >= 2:  # /Users/NAME or /home/NAME, but not /root
        traces.append(home)
    if len(computer) >= 10:  # e.g. MacBook-Air-of-NAME, but not localhost
        traces.append(computer)
    if " " in full_name.strip():
        traces.append(full_name.strip())
    return [trace for trace in traces if trace]


def test_what_counts_as_a_trace():
    everything = traces_of("/Users/jane", "MacBook-Air-of-Jane", "Jane Doe\n", "jane@example.org\n")
    assert everything == ["jane@example.org", "/Users/jane", "MacBook-Air-of-Jane", "Jane Doe"]
    assert traces_of("/root", "localhost", "Page", "") == []


def test_no_traces_of_whoever_runs_the_tests(contents):
    name, mail = _git("config", "user.name"), _git("config", "user.email")
    for trace in traces_of(str(Path.home()), socket.gethostname().removesuffix(".local"), name, mail):
        found = [file for file, content in contents.items() if trace.lower().encode() in content.lower()]
        assert [file for file in found if file != "LICENSE"] == [], "found something about you or your computer"


def test_no_hashes_of_real_files(contents):
    """A complete hash tells whether somebody has a certain file. (Tests can calculate those that they need.)"""
    found = [file for file, content in contents.items() if re.search(rb"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])", content)]
    assert found == []
