"""Tests for scanning over SSH.

Instead of `ssh HOST`, the tests run the helper with `sh -c` on this computer. Everything
else (sending the helper, the messages, the threads) is the same as over SSH. The helper
runs with the system's python3, which may be older than hashtrail's own Python; the
helper is written to run on Python 3.6 and newer.
"""

import ast
import itertools
import os
import shutil
import time
import unicodedata
from concurrent.futures import wait

import pytest
from typer.testing import CliRunner

from hashtrail.catalog.roots import require_root
from hashtrail.catalog.scans import ABORTED, list_scans
from hashtrail.cli import app
from hashtrail.errors import HashtrailError
from hashtrail.remote import connection
from hashtrail.remote.connection import RemoteConnection, SshSettings, parse_ssh_address
from hashtrail.scan.excludes import ExcludeRules
from hashtrail.scan.results import FolderDisappeared, FolderIsGone, ScanCancelled
from hashtrail.scan.scanner import scan_address

from helpers import FIXED_MTIME, catalog_state, give_own_times, set_mtime, sha256, write_files


@pytest.fixture
def local_ssh(monkeypatch):
    """Make "ssh" run the command on this computer. The shell becomes the helper ("exec"), so who ends the one ends the other, too."""
    if shutil.which("python3") is None:
        pytest.skip("needs python3 on the PATH")
    monkeypatch.setattr(connection, "ssh_command", lambda address, command, options: ["sh", "-c", f"exec {command}"])


def test_ssh_addresses():
    address = parse_ssh_address("ssh://nas/volume1/photos")
    assert (address.netloc, address.path, address.ssh_arguments()) == ("nas", "/volume1/photos", ["nas"])
    assert address.host_label == "ssh://nas"

    with_user_and_port = parse_ssh_address("ssh://me@nas.local:2222/data")
    assert with_user_and_port.ssh_arguments() == ["-p", "2222", "me@nas.local"]
    assert parse_ssh_address("ssh://nas/~/photos").path == "~/photos"  # in the home folder
    assert parse_ssh_address("ssh://me@nas:/photos") == parse_ssh_address("ssh://me@nas/photos")  # as for scp
    assert parse_ssh_address("ssh://[fe80::1]:22/x").ssh_arguments() == ["-p", "22", "fe80::1"]

    for wrong in ("nas:/volume1", "ssh://nas", "ssh://nas:port/x", "http://nas/x", "ssh:///x", "ssh://[::1/x", "ssh://nas#1/x", "ssh://smb://nas/x"):
        with pytest.raises(HashtrailError):
            parse_ssh_address(wrong)


@pytest.mark.parametrize("host", ["-oProxyCommand=x", "@-oProxyCommand=x", "me@-oProxyCommand=x", "-l@nas", "-p:22", "@-F:22"])
def test_address_can_never_become_an_option_of_ssh(host):
    """The program ssh runs what is in some of its options. An address can come from somebody else, also in a catalog."""
    with pytest.raises(HashtrailError, match="Not an SSH address"):
        parse_ssh_address(f"ssh://{host}/photos")


def test_helper_lists_folders_and_hashes_files(local_ssh, tmp_path):
    folder = tmp_path / "tree"
    write_files(folder, {"a.txt": "alpha", "photos/b.jpg": "bravo", "photos/.DS_Store": "skipped"})
    address = parse_ssh_address(f"ssh://testhost{folder}")

    with RemoteConnection(address) as remote:
        top = remote.real_folder(address.path)
        listings = [listing for listing in remote.walk(top, "", ExcludeRules(), jobs=2) if listing]
        files = [file for listing in listings for file in listing.files]
        hashes = {file.name: remote.request_hash(file).result(timeout=10).sha256 for file in files}

    assert [listing.path for listing in listings] == ["", "photos"]
    assert hashes == {"a.txt": sha256("alpha"), "b.jpg": sha256("bravo")}
    assert str(top) == str(folder.resolve())


def test_files_that_cannot_be_hashed(local_ssh, tmp_path):
    write_files(tmp_path, {"deleted.txt": "alpha", "locked.txt": "bravo"})
    address = parse_ssh_address(f"ssh://testhost{tmp_path}")
    with RemoteConnection(address) as remote:
        [listing] = [found for found in remote.walk(remote.real_folder(address.path), "", ExcludeRules(), jobs=1) if found]
        (tmp_path / "deleted.txt").unlink()
        (tmp_path / "locked.txt").chmod(0)
        deleted, locked = [remote.request_hash(file).result(timeout=10) for file in listing.files]
    assert (deleted.sha256, deleted.vanished) == (None, True)
    if os.geteuid() != 0:  # root can read every file
        assert (locked.sha256, locked.error) == (None, "Permission denied")


def test_a_file_instead_of_a_folder_is_refused(local_ssh, tmp_path):
    write_files(tmp_path, {"a.txt": "alpha"})
    address = parse_ssh_address(f"ssh://testhost{tmp_path / 'a.txt'}")
    with RemoteConnection(address) as remote, pytest.raises(HashtrailError, match="is not a folder"):
        remote.real_folder(address.path)


def test_greetings_of_the_remote_shell_are_ignored(monkeypatch, tmp_path):
    if shutil.which("python3") is None:
        pytest.skip("needs python3 on the PATH")
    # Some shells print a message before running the command.
    monkeypatch.setattr(connection, "ssh_command", lambda address, command, options: ["sh", "-c", f"echo Welcome!; {command}"])
    with RemoteConnection(parse_ssh_address(f"ssh://testhost{tmp_path}")) as remote:
        assert str(remote.real_folder(str(tmp_path))) == str(tmp_path.resolve())


def fake_ssh(monkeypatch, shell_command: str) -> None:
    monkeypatch.setattr(connection, "ssh_command", lambda address, command, options: ["sh", "-c", shell_command])


def test_problems_with_the_connection_are_explained(monkeypatch):
    address = parse_ssh_address("ssh://nowhere/x")
    fake_ssh(monkeypatch, "exit 255")
    with pytest.raises(HashtrailError, match="Can't connect to nowhere over SSH.*ssh nowhere"):
        RemoteConnection(address)
    fake_ssh(monkeypatch, "exit 127")
    with pytest.raises(HashtrailError, match="python3 was not found on nowhere"):
        RemoteConnection(address)
    monkeypatch.setattr(connection, "ssh_command", lambda address, command, options: ["no-such-program"])
    with pytest.raises(HashtrailError, match="isn't installed"):
        RemoteConnection(address)


def test_waiting_for_the_other_machine_can_be_stopped(db, monkeypatch):
    fake_ssh(monkeypatch, "sleep 60")
    monkeypatch.setattr(connection, "SECONDS_TO_WAIT_FOR_END", 0.1)
    began = time.monotonic()
    with pytest.raises(ScanCancelled):
        scan_address(db, "ssh://nas/x", should_stop=lambda: time.monotonic() > began + 0.3)
    assert time.monotonic() - began < 5  # before, "Cancel" had no effect until there was an answer


def test_without_a_terminal_the_message_of_ssh_is_part_of_the_error(monkeypatch):
    fake_ssh(monkeypatch, "echo 'nas: Permission denied (publickey).' >&2; exit 255")
    with pytest.raises(HashtrailError, match=r"Permission denied \(publickey\)"):
        RemoteConnection(parse_ssh_address("ssh://nas/x"), SshSettings(has_terminal=False))


def test_refused_key_that_the_terminal_gets_from_an_agent_is_explained(monkeypatch):
    # An app that was started from the Finder doesn't know the agent that ~/.zshrc names. Before, the message only said that
    # ssh has to work in a terminal, and there it did.
    def message(ssh_says: str, has_terminal: bool = False) -> str:
        fake_ssh(monkeypatch, f"echo '{ssh_says}' >&2; exit 255")
        with pytest.raises(HashtrailError) as caught:
            RemoteConnection(parse_ssh_address("ssh://me@nas/x"), SshSettings(has_terminal=has_terminal))
        return caught.value.message

    refused = "me@nas: Permission denied (publickey,password)."
    explained = message(refused)
    assert refused in explained and "terminal: ssh me@nas (without asking for a password" in explained
    assert "SSH agent" in explained and "IdentityAgent" in explained and "~/.ssh/config" in explained
    # Another reason has nothing to do with keys. And on the command line, ssh knows everything that the terminal knows.
    for other_reason in ("ssh: connect to host nas port 22: No route to host", "Host key verification failed."):
        assert other_reason in message(other_reason) and "agent" not in message(other_reason)
    assert "agent" not in message(refused, has_terminal=True)


def test_ssh_gives_up_if_the_other_machine_is_gone_and_never_asks_without_terminal(monkeypatch):
    command = connection.ssh_command(parse_ssh_address("ssh://nas/x"), "run this", ("-i", "my-key"))
    assert command[:3] == ["ssh", "-i", "my-key"] and command[-2:] == ["nas", "run this"]
    assert "ServerAliveInterval=15" in command

    options_used = []
    monkeypatch.setattr(connection, "ssh_command", lambda address, command, options: options_used.extend(options) or ["false"])
    with pytest.raises(HashtrailError):
        RemoteConnection(parse_ssh_address("ssh://nas/x"), SshSettings(has_terminal=False))
    assert "BatchMode=yes" in options_used


def test_lost_connection_ends_the_scan_but_keeps_its_work(local_ssh, db, tmp_path, monkeypatch):
    write_files(tmp_path / "nas", {f"{number}.txt": str(number) for number in range(50)})
    requested = []
    original = RemoteConnection.request_hash

    def lose_connection_after_ten_files(self, file):
        requested.append(original(self, file))
        if len(requested) == 10:
            wait(requested)
            self._process.kill()
            self._process.wait()
        return requested[-1]

    monkeypatch.setattr(RemoteConnection, "request_hash", lose_connection_after_ten_files)
    with pytest.raises(HashtrailError, match="connection to testhost was lost"):
        scan_address(db, f"ssh://testhost{tmp_path / 'nas'}")
    [scan] = list_scans(db)
    assert (scan["status"], scan["added"], scan["errors"]) == (ABORTED, 10, 0)


def test_helper_uses_no_newer_python_syntax():
    # The helper runs with whatever python3 the other machine has. (3.7 is the oldest
    # version the parser can check; the helper also avoids library functions newer than 3.6.)
    ast.parse(connection.HELPER_SOURCE, feature_version=(3, 7))


def test_scan_over_ssh_records_like_a_local_scan(local_ssh, db, tmp_path):
    folder = tmp_path / "nas"
    write_files(folder, {"a.txt": "alpha", "photos/b.jpg": "bravo"})
    give_own_times(folder)
    address = f"ssh://testhost{folder}"

    first = scan_address(db, address, root_name="nas")
    assert first.stats.added == 2
    root = require_root(db, "nas")
    assert (root.host, root.address) == ("ssh://testhost", f"ssh://testhost{folder.resolve()}")
    assert catalog_state(db, "nas") == {"a.txt": sha256("alpha"), "photos/b.jpg": sha256("bravo")}

    # Rescanning by the root's address reads nothing; a moved file is recognised by its inode.
    assert scan_address(db, root.address).stats.files_hashed == 0
    (folder / "photos/b.jpg").rename(folder / "b-moved.jpg")
    stats = scan_address(db, root.address).stats
    assert (stats.added, stats.removed, stats.files_hashed, stats.hashes_reused) == (1, 1, 0, 1)


def test_scan_over_ssh_finds_the_root_of_a_subfolder_on_the_same_machine_only(local_ssh, db, tmp_path):
    folder = tmp_path / "data"
    write_files(folder, {"sub/a.txt": "alpha"})
    scan_address(db, f"ssh://testhost{folder}", root_name="remote")
    result = scan_address(db, str(folder), root_name="local")  # the same folder, locally
    assert "looks like the same folder as root 'remote'" in result.notes[0]

    # Over SSH, a subfolder belongs to the root on that machine; locally, to the local root.
    assert scan_address(db, f"ssh://testhost{folder / 'sub'}").root_name == "remote"
    assert scan_address(db, str(folder / "sub")).root_name == "local"


def test_moved_file_is_only_in_its_new_place_if_only_that_is_scanned_over_ssh(local_ssh, db, tmp_path):
    folder = tmp_path.resolve() / "nas"
    write_files(folder, {"a.txt": "alpha", "linked.txt": "linked", "old/1.txt": "one", "old/2.txt": "two", "new/x.txt": "x"})
    give_own_times(folder)
    scan_address(db, f"ssh://testhost{folder}", root_name="nas")
    (folder / "a.txt").rename(folder / "new/a.txt")
    os.link(folder / "linked.txt", folder / "new/linked.txt")
    (folder / "old").rename(folder / "new/old")
    stats = scan_address(db, f"ssh://testhost{folder}/new").stats
    assert (stats.added, stats.moved, stats.removed, stats.files_hashed) == (4, 3, 3, 0)
    assert catalog_state(db, "nas").keys() == {"linked.txt", "new/a.txt", "new/linked.txt", "new/old/1.txt", "new/old/2.txt", "new/x.txt"}


def test_hard_links_are_read_once_over_ssh(local_ssh, db, tmp_path):
    write_files(tmp_path / "nas", {"a.txt": "alpha"})
    os.link(tmp_path / "nas/a.txt", tmp_path / "nas/b.txt")
    stats = scan_address(db, f"ssh://testhost{tmp_path / 'nas'}").stats
    assert (stats.added, stats.files_hashed) == (2, 1)


@pytest.mark.parametrize("leave_empty_folder", [False, True])
def test_disk_that_is_unplugged_from_the_other_machine_is_an_error(local_ssh, db, tmp_path, leave_empty_folder):
    pool = tmp_path / "pool"
    write_files(pool, {f"{number}.txt": f"text {number}" for number in range(30)})
    calls = itertools.count()

    def unplug_while_reading() -> bool:
        if next(calls) == 40:  # all folders were looked at, and some of the files were read
            pool.rename(tmp_path / "unplugged")
            if leave_empty_folder:  # where it was mounted
                pool.mkdir()
        return False

    with pytest.raises(FolderDisappeared):
        scan_address(db, f"ssh://testhost{pool}", jobs=1, should_stop=unplug_while_reading)
    assert list_scans(db)[-1]["status"] == ABORTED


def test_scan_over_ssh_can_be_stopped(local_ssh, db, tmp_path):
    (tmp_path / "nas").mkdir()
    with open(tmp_path / "nas/big.bin", "wb") as stream:
        stream.truncate(5_000_000_000)  # takes no space on disk, but seconds to read
    reports = []
    with pytest.raises(ScanCancelled):
        scan_address(
            db,
            f"ssh://testhost{tmp_path / 'nas'}",
            on_progress=reports.append,
            should_stop=lambda: any(report.bytes_read for report in reports),
        )
    assert 0 < reports[-1].bytes_read < 5_000_000_000


def test_verify_over_ssh(local_ssh, db, tmp_path):
    folder = tmp_path / "nas"
    write_files(folder, {"a.txt": "alpha"})
    scan_address(db, f"ssh://testhost{folder}", root_name="nas")
    (folder / "a.txt").write_text("ALPHA")
    set_mtime(folder / "a.txt", FIXED_MTIME)

    result = scan_address(db, f"ssh://testhost{folder}", verify=True)
    assert [change.path for change in result.silent_changes] == ["a.txt"]


def test_scan_command_with_ssh_address(local_ssh, tmp_path):
    folder = tmp_path / "nas"
    write_files(folder, {"a.txt": "alpha"})
    result = CliRunner().invoke(app, ["--catalog", str(tmp_path / "catalog.db"), "scan", f"ssh://testhost{folder}"])
    assert result.exit_code == 0, result.output
    assert "nas: 1 new file; read 5 B." in result.stdout


def test_special_characters_in_remote_folder_names(local_ssh, db, tmp_path):
    folder = tmp_path.resolve() / "C# projects?"
    decomposed = unicodedata.normalize("NFD", "Müll")  # how some Mac programs write it
    write_files(folder, {"a.txt": "a", f"{decomposed}/b.txt": "b"})
    scan_address(db, f"ssh://testhost{folder}", root_name="remote", also_exclude=["Müll"])
    assert str(require_root(db, "remote").path) == str(folder)
    assert catalog_state(db, "remote").keys() == {"a.txt"}


@pytest.mark.parametrize("host", ["", "ssh://testhost"])
def test_recycle_bin_and_snapshots_of_a_qnap_are_not_visited(local_ssh, db, tmp_path, host):
    """They are full of copies that nobody should rely on. Snapshots would also make every scan much longer."""
    share = tmp_path.resolve() / "share"
    write_files(share, {"a.jpg": "a", "2019/b.jpg": "b", "@Recycle/old.jpg": "a", "2019/@Recycle/old.jpg": "b"})
    write_files(share / "@Recently-Snapshot", {"monday/a.jpg": "a", "monday/2019/b.jpg": "b", "tuesday/a.jpg": "a"})
    result = scan_address(db, f"{host}{share}", root_name="nas")
    assert catalog_state(db, "nas").keys() == {"a.jpg", "2019/b.jpg"}
    assert result.stats.folders == 2  # the share, and 2019: the others weren't even opened


def test_root_on_another_machine_can_be_extended_to_the_folder_above_it(local_ssh, db, tmp_path):
    share = tmp_path.resolve() / "share"
    write_files(share, {"photos/a.jpg": "a", "photos/2019/b.jpg": "b", "docs/c.txt": "c"})
    scan_address(db, f"ssh://testhost{share}/photos", root_name="nas")
    with pytest.raises(HashtrailError, match=f"hashtrail scan ssh://testhost{share} --root nas --moved"):
        scan_address(db, f"ssh://testhost{share}")
    stats = scan_address(db, f"ssh://testhost{share}", root_name="nas", allow_relocation=True).stats
    assert (stats.unchanged, stats.files_hashed) == (2, 1)  # only the new file is read
    assert catalog_state(db, "nas").keys() == {"photos/a.jpg", "photos/2019/b.jpg", "docs/c.txt"}


def test_deleted_folder_on_another_machine_can_be_recorded(local_ssh, db, tmp_path):
    write_files(tmp_path / "share", {"old/a.txt": "a", "new/a.txt": "a"})
    address = f"ssh://testhost{tmp_path / 'share/old'}"
    scan_address(db, address, root_name="old")
    shutil.rmtree(tmp_path / "share/old")
    with pytest.raises(FolderIsGone, match="still has its 1 file"):
        scan_address(db, address)
    scan_address(db, address, allow_mass_removal=True)
    assert catalog_state(db, "old") == {}
    with pytest.raises(HashtrailError, match="is not a folder on testhost"):  # a typo
        scan_address(db, f"ssh://testhost{tmp_path / 'share/odl'}", allow_mass_removal=True)


def test_folder_of_a_root_is_found_when_only_a_part_is_scanned(local_ssh, tmp_path):
    # Needed to tell the disks below the root's folder apart, see InodeNumbers in helper.py.
    write_files(tmp_path / "share", {"a/b/c.txt": "c"})
    address = parse_ssh_address(f"ssh://testhost{tmp_path / 'share/a/b'}")
    with RemoteConnection(address) as remote:
        [listing] = [found for found in remote.walk(remote.real_folder(address.path), "a/b", ExcludeRules(), jobs=1) if found]
    assert (listing.path, listing.files[0].inode) == ("a/b", (tmp_path / "share/a/b/c.txt").stat().st_ino)
