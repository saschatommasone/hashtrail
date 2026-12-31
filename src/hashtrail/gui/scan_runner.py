"""Running scans for the Roots page: one after the other, with progress and a report at the end.

More scans can be added while one is running: they wait in line.
"""

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace

import structlog
from PyQt6.QtCore import QObject
from PyQt6.QtWidgets import QApplication, QWidget

from hashtrail import notifications
from hashtrail.analysis.damage import damage_found_since
from hashtrail.catalog.lock import CatalogBusy
from hashtrail.catalog.scans import highest_scan_id
from hashtrail.catalog.unreadable import UnreadablePath, describe_unreadable
from hashtrail.errors import HashtrailError
from hashtrail.gui.desktop import is_somebody_looking
from hashtrail.gui.dialogs import confirm_mass_removal, error_text
from hashtrail.gui.jobs import BackgroundJob, ReportProgress
from hashtrail.gui.root_dialogs import show_silent_changes, show_unreadable_files
from hashtrail.gui.session import Session
from hashtrail.gui.widgets import TaskCard
from hashtrail.keep_awake import keep_awake
from hashtrail.paths import location
from hashtrail.remote.connection import SshSettings
from hashtrail.scan.excludes import ExcludeRules
from hashtrail.scan.progress import ScanProgress
from hashtrail.scan.results import (
    DifferentFolder,
    FolderIsGone,
    MassRemovalRefused,
    NoLongerDue,
    ScanCancelled,
    ScanResult,
    SilentChange,
    TimeIsUp,
    describe_skipped,
    how_it_goes_on,
    time_limit,
)
from hashtrail.scan.scanner import scan_address
from hashtrail.scan.targets import FolderNotFound
from hashtrail.steps import StopCheck
from hashtrail.units import plural

log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class ScanRequest:
    """One scan to do. The fields are described at `scan_address`."""

    address: str
    root_name: str | None = None
    excludes: ExcludeRules = ExcludeRules()  # for a new root; an existing one adds them to its own
    allow_relocation: bool = False
    verify: bool = False
    download: bool = False  # also files that are only in the cloud
    allow_mass_removal: bool = False
    root_must_exist: bool = False
    jobs: int = 4
    stop_after: float | None = None  # seconds, see time_limit
    is_automatic: bool = False  # nobody asked for it right now (see automatic_scans.py), so don't disturb anybody

    @property
    def label(self) -> str:
        return self.root_name or self.address


@dataclass
class _Report:
    """What came of the scans that were started together."""

    results: list[ScanResult] = field(default_factory=list)
    remarks: list[str] = field(default_factory=list)  # e.g. scans that failed
    refused: list[tuple[ScanRequest, MassRemovalRefused]] = field(default_factory=list)
    has_failures: bool = False
    was_cancelled: bool = False
    time_is_up: bool = False  # a scan was stopped, because the user gave it only so much time
    was_verify: bool = False  # the scan that was cancelled
    # Damaged files that a scan has found before it was stopped, or failed: (root, files). It has no result then.
    damage: list[tuple[str, Sequence[SilentChange]]] = field(default_factory=list)
    was_asked_for: bool = False  # False if all of these scans were automatic


class ScanRunner(QObject):
    """Runs scans one after the other. Its `card` shows the progress, and then the results."""

    def __init__(self, session: Session, page: QWidget):
        super().__init__(page)
        self.session = session
        self.card = TaskCard()
        self.card.cancel_requested.connect(self.cancel)
        self._page = page  # the parent of the dialogs
        self._current: ScanRequest | None = None
        self._waiting: list[ScanRequest] = []
        self._job: BackgroundJob | None = None
        self._report = _Report()

    def is_running(self) -> bool:
        return self._current is not None

    def unfinished(self) -> list[ScanRequest]:
        """The running scan, and those that wait for it."""
        return [self._current, *self._waiting] if self._current is not None else []

    def run(self, requests: Sequence[ScanRequest], remarks: Sequence[str] = ()) -> None:
        """Do these scans, after those that are running or waiting. `remarks` are added to the report."""
        self._waiting += [request for request in requests if request not in self.unfinished()]
        self._report.remarks += remarks
        if self.is_running():
            self.card.set_title(self._current_title())
        else:
            self._go_on()

    def cancel(self) -> None:
        """Stop the current scan, and forget about the waiting ones."""
        self._waiting.clear()
        if self._job is not None:
            self._job.request_stop()
            self.card.show_stopping()

    # --- one scan after the other ------------------------------------------------------------

    def _go_on(self) -> None:
        if self._waiting:
            self._start(self._waiting.pop(0))
        else:
            report, self._report = self._report, _Report()
            self._show(report)

    def _start(self, request: ScanRequest) -> None:
        """Begin this scan in the background."""
        def work(db: sqlite3.Connection, report_progress: ReportProgress, should_stop: StopCheck) -> ScanResult:  # runs in the background
            with keep_awake(only_if_plugged_in=request.is_automatic):
                with time_limit(request.stop_after, should_stop, request.verify) as should_stop:
                    return scan_address(
                        db,
                        request.address,
                        root_name=request.root_name,
                        allow_relocation=request.allow_relocation,
                        also_exclude=request.excludes.own_patterns,
                        use_default_excludes=None if request.excludes.use_defaults else False,
                        verify=request.verify,
                        download=request.download,
                        allow_mass_removal=request.allow_mass_removal,
                        root_must_exist=request.root_must_exist,
                        is_automatic=request.is_automatic,
                        on_progress=report_progress,
                        should_stop=should_stop,
                        jobs=request.jobs,
                        ssh=SshSettings(has_terminal=False),
                    )

        self._current = request
        self._scans_before = self._highest_scan_id()
        self._duplicates_are_shown = False
        self._report.was_asked_for |= not request.is_automatic
        self.card.start(self._current_title())
        self._job = self.session.run_in_background(
            work,
            on_success=self._scan_finished,
            on_failure=self._scan_failed,
            on_progress=self._show_progress,
            collects=True,
        )

    def _show_progress(self, progress: ScanProgress) -> None:
        self.card.show_progress(progress)
        if progress.are_duplicates_read and not self._duplicates_are_shown:
            self._duplicates_are_shown = True
            self.session.catalog_changed.emit()  # the page "Duplicates" doesn't have to wait for the rest of the scan

    def _current_title(self) -> str:
        waiting = f" ({len(self._waiting)} more to come)" if self._waiting else ""
        why = ", as scheduled" if self._current.is_automatic else ""
        return f"{'Verifying' if self._current.verify else 'Scanning'} {self._current.label}{why}{waiting}"

    def _scan_finished(self, result: ScanResult) -> None:
        self._report.results.append(result)
        self._notify(notifications.tell_about_result, result)
        self._scan_ended()

    def _highest_scan_id(self) -> int:
        with self.session.catalog() as db:
            return highest_scan_id(db)

    def _look_for_damage(self) -> None:
        """After a scan that didn't get to its end. The next one wouldn't report what this one has found."""
        try:
            with self.session.catalog() as db:
                found, scan_id = damage_found_since(db, self._scans_before), highest_scan_id(db)
        except (HashtrailError, sqlite3.Error):  # e.g. the catalog is gone: that is why it failed
            return
        for root_name, changes in found.items():
            self._report.damage.append((root_name, changes))
            self._notify(notifications.tell_about_damage, root_name, scan_id, changes)

    def _scan_failed(self, error: Exception) -> None:
        request = self._current
        self._look_for_damage()
        if isinstance(error, TimeIsUp):  # the others in line are still scanned
            self._report.time_is_up = True
            self._report.remarks.append(f"{request.label}: {error_text(error)}")
        elif isinstance(error, ScanCancelled):
            self._report.was_cancelled, self._report.was_verify = True, request.verify
        elif request.is_automatic and isinstance(error, (CatalogBusy, NoLongerDue)):
            # Another program is scanning, or was faster, e.g. hashtrail on the command line. That is no failure.
            log.info("scan.skipped", root=request.root_name, reason=error_text(error))
        else:
            log.info("scan.failed", root=request.root_name, address=request.address, error=error_text(error))
            self._report_failure(request, error)
            self._notify(notifications.tell_scan_failed, request.label, error_text(error))
        self._scan_ended()

    def _report_failure(self, request: ScanRequest, error: Exception) -> None:
        if isinstance(error, MassRemovalRefused):
            self._report.refused.append((request, error))
            return
        self._report.has_failures = True
        self._report.remarks.append(f"{request.label}: {error_text(error)}")
        if isinstance(error, FolderNotFound) and request.root_name is not None:
            self._report.remarks.append(
                "If this folder is somewhere else now, say so in the menu “More”: “Folder is somewhere else now…”."
            )

    def _notify(self, tell: Callable[..., None], *news: object) -> None:
        """In the background, because macOS can take a moment. If something goes wrong with that, it doesn't matter."""
        if self.session.shows_other_catalog():
            return  # e.g. a backup. Whoever looks at that has started the scan, and nothing may be written next to it
        catalog, is_watched = self.session.catalog_path, is_somebody_looking()
        self.session.run_in_background(
            lambda db, report_progress, should_stop: tell(catalog, *news, is_watched),
            on_success=lambda nothing: None,
            on_failure=lambda error: None,
        )

    def _scan_ended(self) -> None:
        self._current = self._job = None
        self.session.catalog_changed.emit()  # a scan that was stopped has recorded something, too
        self._go_on()

    # --- the report --------------------------------------------------------------------------

    def _show(self, report: _Report) -> None:
        """Show the results of all scans, and what the user has to decide: whether many missing files are really gone."""
        if not _lines(report):
            self.card.hide()
            return
        unreadable = [
            UnreadablePath(location(result.root_name, problem.path), problem.reason)
            for result in report.results
            for problem in result.unreadable
        ]
        action = None
        if unreadable:
            count = plural(len(unreadable), "file")
            action = (f"Show {count}…", lambda: show_unreadable_files(self._page, unreadable))
        unnoticed = [error for request, error in report.refused if request.is_automatic]
        tone = "bad" if report.has_failures or unnoticed else "neutral"
        self.card.show_result(_title(report), "\n".join(_lines(report)), tone, action)
        if report.was_asked_for:
            QApplication.alert(self._page.window())  # for those who do something else during a long scan

        for root_name, changes in [*((result.root_name, result.silent_changes) for result in report.results), *report.damage]:
            if changes:
                show_silent_changes(self._page, self.session, root_name, changes)
        for request, error in report.refused:
            if not request.is_automatic and confirm_mass_removal(self._page, request.label, error):
                self.run([replace(request, allow_mass_removal=True)])


def _title(report: _Report) -> str:
    if report.was_cancelled:
        return "Stopped"
    why = "" if report.was_asked_for else ", as scheduled"
    if len(report.results) == 1:
        return f"{report.results[0].label} is scanned{why}"
    if report.results:
        return f"{len(report.results)} roots are scanned{why}"
    if report.time_is_up:
        return "The time is up"
    return "Nothing was scanned"


def _reason(error: MassRemovalRefused) -> str:
    if isinstance(error, FolderIsGone):
        return "its folder doesn't exist anymore"
    if isinstance(error, DifferentFolder):
        return "this looks like a different folder"
    return "many files are missing"


def _lines(report: _Report) -> list[str]:
    """The report in words, one line for each root or remark."""
    lines = []
    for result in report.results:
        name = f"{result.label}: " if len(report.results) > 1 else ""
        lines.append(f"{name}{result.stats.describe()}")
        if skipped := describe_skipped(result.stats.skipped):
            lines.append(f"{name}{skipped}. More: right-click the root, “What was skipped…”")
        if result.unreadable:
            lines.append(f"{name}{describe_unreadable(result.unreadable)}")
        lines += [f"{name}{note}" for note in result.notes]
    if report.was_cancelled and report.was_verify:
        lines.append(f"Not all files were verified. {how_it_goes_on(verify=True)}")
    elif report.was_cancelled:
        lines.append("Everything read so far is kept; the next scan continues from there.")
    for request, error in report.refused:
        what_to_do = " To decide what to do, select it and choose “Scan again”." if request.is_automatic else ""
        lines.append(f"{request.label}: {_reason(error)}, so nothing was changed in the catalog.{what_to_do}")
    return lines + report.remarks
