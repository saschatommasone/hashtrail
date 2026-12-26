"""Tests for the two ways to install hashtrail: with pip, and as an app for the Mac (see packaging/)."""

import os
import plistlib
import re
import runpy
import subprocess
import sys
import tomllib
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace

import pytest

from hashtrail import installation, launch_agent
from hashtrail.background_scans import describe_automatic_scans, scan_what_is_due
from hashtrail.catalog.roots import list_roots, set_root_schedule
from hashtrail.errors import HashtrailError
from hashtrail.installation import is_in_temporary_place, name_for_macos, own_command
from helpers import scan_tree, write_files

PROJECT = Path(__file__).parent.parent
SOURCE = PROJECT / "src"


@pytest.fixture
def app(tmp_path, monkeypatch) -> Path:
    """As in hashtrail.app: the program that runs is hashtrail itself, not Python."""
    program = tmp_path.resolve() / "Applications/hashtrail.app/Contents/MacOS/hashtrail"
    program.parent.mkdir(parents=True)
    program.touch()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(program))
    return program


def test_hashtrail_can_be_started_with_its_own_command():
    environment = {**os.environ, "PYTHONPATH": str(SOURCE), "HASHTRAIL_CATALOG": "/no/such/catalog.db"}
    result = subprocess.run([*own_command(), "--help"], env=environment, capture_output=True, text=True, check=False)
    assert result.returncode == 0 and "hashtrail" in result.stdout
    assert name_for_macos() == "Python" and not is_in_temporary_place()


def test_hint_about_the_missing_window_names_no_package_of_strangers():
    """hashtrail isn't on PyPI. Whoever takes that name there could give any program to people who follow the hint."""
    without_qt = "import sys; sys.modules['PyQt6'] = None; sys.argv = ['hashtrail', 'gui']; import hashtrail.__main__"
    environment = {**os.environ, "PYTHONPATH": str(SOURCE), "HASHTRAIL_CATALOG": "/no/such/catalog.db"}
    result = subprocess.run([sys.executable, "-c", without_qt], env=environment, capture_output=True, text=True, check=False)
    assert result.returncode == 1 and "needs PyQt6" in result.stderr
    assert "pip install '.[gui]'" in result.stderr and "hashtrail[gui]" not in result.stderr


def test_app_is_started_without_python(app, launchctl, tmp_path, monkeypatch):
    link = tmp_path / "hashtrail"  # for the terminal. It could be removed, so macOS shouldn't depend on it.
    link.symlink_to(app)
    monkeypatch.setattr(sys, "executable", str(link))
    assert own_command() == [str(app)] and name_for_macos() == "hashtrail"

    catalog = tmp_path / "catalog.db"
    launch_agent.switch_on(catalog)
    job = plistlib.loads((launch_agent.AGENTS_FOLDER / f"{launch_agent.LABEL}.plist").read_bytes())
    assert job["ProgramArguments"] == [str(app), "--catalog", str(catalog), "background", "run"]


@pytest.mark.parametrize("place", ["disk image", "where it was downloaded"])
def test_app_that_was_not_moved_to_applications_is_no_background_job(app, launchctl, tmp_path, monkeypatch, place):
    catalog = tmp_path / "catalog.db"
    launch_agent.switch_on(catalog)  # the installed one
    description = (launch_agent.AGENTS_FOLDER / f"{launch_agent.LABEL}.plist").read_bytes()
    launchctl.calls.clear()

    if place == "disk image":  # which can't be written to
        monkeypatch.setattr(sys, "executable", "/Volumes/hashtrail/hashtrail.app/Contents/MacOS/hashtrail")
        monkeypatch.setattr(installation.os, "statvfs", lambda path: SimpleNamespace(f_flag=os.ST_RDONLY))
    else:
        monkeypatch.setattr(sys, "executable", "/private/var/folders/x/AppTranslocation/1F2E/d/hashtrail.app/Contents/MacOS/hashtrail")
    with pytest.raises(HashtrailError, match="move hashtrail to the folder “Applications” first"):
        launch_agent.switch_on(catalog)
    launch_agent.update_if_needed(catalog)  # as when its window is opened, just to have a look at a new version
    assert (launch_agent.AGENTS_FOLDER / f"{launch_agent.LABEL}.plist").read_bytes() == description
    assert launchctl.calls == []


def test_hint_names_the_entry_in_the_privacy_settings(app, db, tmp_path, monkeypatch):
    write_files(tmp_path / "data", {"a.txt": "a"})
    scan_tree(db, tmp_path / "data")
    set_root_schedule(db, list_roots(db)[0], "day")

    def refuse(path):
        raise PermissionError(1, "Operation not permitted", path)

    launch_agent.switch_on(tmp_path / "catalog.db")
    monkeypatch.setattr("hashtrail.background_scans.os.listdir", refuse)
    scan_what_is_due(db, should_stop=lambda: False)
    _, problems = describe_automatic_scans(db, tmp_path / "catalog.db")
    assert problems[-1].endswith("and there “hashtrail”.")


def test_app_brings_the_licenses_of_the_packages_it_needs():
    """Most licenses demand that. If the text of one isn't found, only somebody who looks for it would notice."""
    license_files = runpy.run_path(str(PROJECT / "packaging/licenses.py"))["license_files"]
    project = tomllib.loads((PROJECT / "pyproject.toml").read_text())["project"]
    needed = [re.match(r"\w+", text)[0] for text in (*project["dependencies"], *project["optional-dependencies"]["gui"])]
    installed = [name for name in needed if find_spec(name)]  # tests also run without the window
    files = license_files(f"{name}.some_module" for name in installed)
    assert {"rich", "structlog", "typer"} <= {*installed} <= {place.split("/")[1] for place in files}
    assert "PyQt6" not in installed or "licenses/PyQt6-Qt6/LICENSE" in files  # Qt itself
    assert all(file.read_text() for place, file in files.items() if place != "licenses/Python/LICENSE.txt")
    if sys.platform == "darwin":  # some Linux systems keep it elsewhere, but the app is only built on a Mac
        assert "PYTHON SOFTWARE FOUNDATION LICENSE" in files["licenses/Python/LICENSE.txt"].read_text()


def test_recipe_of_the_app_names_all_files_that_are_no_modules():
    """PyInstaller only finds modules by itself. If a file is missing, only the finished app would show it."""
    recipe = (PROJECT / "packaging/hashtrail.spec").read_text()
    others = [f for f in SOURCE.rglob("*") if f.is_file() and f.suffix not in (".py", ".pyc") and f.name != ".DS_Store"]
    assert others  # e.g. the icons
    for file in others:
        name = file.relative_to(SOURCE).as_posix()
        assert f'"{name}"' in recipe or f'"{Path(name).parent.as_posix()}"' in recipe, f"{name} is missing"
