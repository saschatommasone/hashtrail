"""Shared test fixtures."""

import logging
import subprocess
from pathlib import Path

import pytest
import structlog

from hashtrail import finder_actions, launch_agent, notifications
from hashtrail.catalog.database import open_catalog


@pytest.fixture
def db(tmp_path):
    """A new, empty catalog in a temporary folder."""
    connection = open_catalog(tmp_path / "catalog.db")
    yield connection
    connection.close()


class FakeLaunchctl:
    """Stands in for macOS: remembers which jobs it was told about, and what it was asked."""

    def __init__(self):
        self.calls: list[str] = []  # "bootstrap", "bootout", ...
        self.is_loaded = False
        self.refusals = 0  # how many times it refuses a job before it accepts it

    def __call__(self, command: str, *arguments: str) -> subprocess.CompletedProcess:
        self.calls.append(command)
        failed = subprocess.CompletedProcess(command, 5, "", "Bootstrap failed: 5: Input/output error\n")
        if command == "bootstrap":
            if self.refusals > 0 or self.is_loaded or not Path(arguments[-1]).is_file():
                self.refusals -= 1
                return failed
            self.is_loaded = True
        elif command == "bootout":
            was_loaded, self.is_loaded = self.is_loaded, False
            return subprocess.CompletedProcess(command, 0 if was_loaded else 3, "", "")
        elif command == "kickstart" and not self.is_loaded:
            return subprocess.CompletedProcess(command, 113, "", "Could not find service\n")
        return subprocess.CompletedProcess(command, 0, "", "")


@pytest.fixture(autouse=True)
def launchctl(monkeypatch, tmp_path_factory) -> FakeLaunchctl:
    """No test may talk to the real macOS, or touch the user's folder of launch agents."""
    fake = FakeLaunchctl()
    monkeypatch.setattr(launch_agent, "AGENTS_FOLDER", tmp_path_factory.mktemp("home") / "LaunchAgents")
    monkeypatch.setattr(launch_agent, "_launchctl", fake)
    monkeypatch.setattr(launch_agent, "is_possible", lambda: True)  # these tests make sense on every system
    return fake


@pytest.fixture(autouse=True)
def services(monkeypatch, tmp_path_factory) -> Path:
    """The folder for entries in the menu of the Finder. No test may touch the real one."""
    folder = tmp_path_factory.mktemp("home") / "Services"
    monkeypatch.setattr(finder_actions, "SERVICES_FOLDER", folder)
    monkeypatch.setattr(finder_actions, "is_possible", lambda: True)  # these tests make sense on every system
    monkeypatch.setattr(finder_actions, "_tell_macos", lambda: None)
    return folder


@pytest.fixture(autouse=True)
def notified(monkeypatch) -> list[tuple[str, str]]:
    """What the user is told by notifications: (title, text). No test may show a real one."""
    shown = []
    monkeypatch.setattr(notifications, "is_possible", lambda: True)  # these tests make sense on every system
    monkeypatch.setattr(notifications, "_show", lambda title, text: shown.append((title, text)) or True)
    return shown


@pytest.fixture(scope="session")
def only_qt_app():
    """The one QApplication of all tests, as in the real program. (PyQt6 isn't needed for the other tests.) Use `qt_app`.

    Never make another one. When each file with tests of the window had its own, only garbage still held the last one at
    the end of a file. If Python happened to collect that garbage in a thread of a scan, PyQt deleted all old windows in
    that thread, but Qt still had their timers. The next test of the window crashed (QTimerInfoList::activateTimers).
    """
    from PyQt6.QtWidgets import QApplication

    from hashtrail.gui import app

    def refuse(*names: str) -> None:
        raise AssertionError("no test may use the settings of the real window: replace `app.QSettings`")

    app.QSettings = refuse
    return QApplication.instance() or QApplication([])


@pytest.fixture
def qt_app(only_qt_app):
    """For all tests of the window.

    No dialog may stay open after a test: Qt would go on painting it, although its window is only garbage by then. If Python
    happens to collect that garbage while a table in the dialog is being painted, all tests crash.
    """
    yield only_qt_app
    for widget in only_qt_app.topLevelWidgets():
        widget.hide()


@pytest.fixture(autouse=True)
def reset_logging():
    """Undo logging set up by a test (e.g. by the CLI), so it can't affect the next test."""
    yield
    logging.getLogger().handlers.clear()
    structlog.reset_defaults()
