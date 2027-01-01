"""Dialogs about roots: the names they skip, and the problems a scan found. (For adding one: new_root_dialog.py.)"""

from collections.abc import Sequence

from PyQt6.QtGui import QShowEvent
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLineEdit,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from hashtrail.analysis.file_history import PlacesNow, describe_copies, sightings_of_content
from hashtrail.catalog.unreadable import UnreadablePath, describe_unreadable, hints_for, problems_first
from hashtrail.gui.dialogs import ListDialog
from hashtrail.gui.session import Session
from hashtrail.gui.widgets import Choice, dialog_layout, hint_label
from hashtrail.output import Column
from hashtrail.scan.excludes import DEFAULT_EXCLUDE_PATTERNS, ExcludeRules
from hashtrail.scan.results import SilentChange, how_it_goes_on
from hashtrail.units import plural


class SkippedNamesForm(QWidget):
    """Fields for the names that scans of a root skip."""

    def __init__(self, rules: ExcludeRules):
        super().__init__()
        self.use_defaults = QCheckBox("Skip the usual clutter (thumbnails, recycle bins, …)")
        self.use_defaults.setToolTip("\n".join(DEFAULT_EXCLUDE_PATTERNS))
        self.use_defaults.setChecked(rules.use_defaults)
        self.own_patterns = QPlainTextEdit("\n".join(rules.own_patterns))
        self.own_patterns.setPlaceholderText("e.g.\nnode_modules\n*.tmp")
        self.own_patterns.setFixedHeight(84)
        self.own_patterns.setTabChangesFocus(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.use_defaults)
        layout.addWidget(self.own_patterns)
        layout.addWidget(hint_label("Names of files and folders to skip, one per line. * stands for any text."))

    def rules(self) -> ExcludeRules:
        lines = [line.strip() for line in self.own_patterns.toPlainText().splitlines()]
        return ExcludeRules([line for line in lines if line], self.use_defaults.isChecked())


class FormDialog(QDialog):
    """A dialog with a form, a Cancel button and one for going ahead.

    A subclass first adds its fields to `form`, and then calls `add_buttons`: the Tab key goes from
    field to field in the order in which they were added, and reaches the buttons last.
    """

    def __init__(self, parent: QWidget | None, title: str):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(560)
        self.form = QFormLayout()
        self.form.setVerticalSpacing(14)
        self.form.setHorizontalSpacing(16)
        self.form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        layout = dialog_layout(self)
        layout.setSpacing(18)
        layout.addLayout(self.form)
        layout.addStretch()

    def add_buttons(self, button_text: str) -> None:
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.go_ahead_button = buttons.addButton(button_text, QDialogButtonBox.ButtonRole.AcceptRole)
        self.go_ahead_button.setObjectName("Primary")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self.layout().addWidget(buttons)
        self.go_ahead_button.setDefault(True)  # for the Enter key; only works for a button in the dialog

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self.grow_to_fit()

    def grow_to_fit(self) -> None:
        """Make the open dialog high enough for all of its texts. (Qt doesn't, if they have several lines.)

        It doesn't shrink again: that would make it jump up and down while somebody is typing.
        """
        if self.isVisible():
            self.layout().activate()
            self.resize(self.width(), max(self.height(), self.layout().totalHeightForWidth(self.width())))


class SkippedNamesDialog(FormDialog):
    """Shows and changes which names the scans of a root skip."""

    def __init__(self, parent: QWidget, root_name: str, rules: ExcludeRules):
        super().__init__(parent, f"Names that scans of {root_name} skip")
        self.skipped_names = SkippedNamesForm(rules)
        self.form.addRow(self.skipped_names)
        self.form.addRow(hint_label("Changes take effect with the next scan."))
        self.add_buttons("Save")


class ScanOptionsDialog(FormDialog):
    """How to scan a root this time. Nothing of that is remembered."""

    def __init__(self, parent: QWidget, root_name: str, has_files_in_cloud: bool):
        super().__init__(parent, f"Scan {root_name} with options")
        self.part = QLineEdit()
        self.part.setPlaceholderText(f"All of {root_name}. Or a folder in it, e.g. Photos/2024")
        self.jobs = Choice([("1 file", 1), ("2 files", 2), ("4 files, as always", 4), ("8 files", 8)])
        self.jobs.choose(4)
        self.stop_after = Choice([("when it is done", None), *((plural(hours, "hour"), hours * 3600.0) for hours in (1, 2, 4, 8))])
        self.verify = QCheckBox("Read every file again (verify)")
        self.from_cloud = QCheckBox("Also download files that are only in the cloud")
        self.form.addRow("Folder", self.part)
        self.form.addRow("Read at the same time", self.jobs)
        self.form.addRow("", hint_label("1 is best for a single spinning disk, also in a NAS. 8 can be faster over a slow network."))
        self.form.addRow("Stop", self.stop_after)
        self.stop_hint = hint_label()
        self.form.addRow("", self.stop_hint)
        self.form.addRow("", self.verify)
        self.verify.toggled.connect(self._explain_stopping)
        self._explain_stopping()
        if has_files_in_cloud:
            self.form.addRow("", self.from_cloud)
        self.add_buttons("Scan")


    def _explain_stopping(self) -> None:
        self.stop_hint.setText(("" if self.verify.isChecked() else "What was read until then is kept. ") + how_it_goes_on(self.verify.isChecked()))
        self.grow_to_fit()


def show_unreadable_files(parent: QWidget, problems: Sequence[UnreadablePath]) -> ListDialog:
    """List what scans couldn't read, and why. The paths include the root: ROOT:PATH."""
    dialog = ListDialog(
        parent,
        "Files that could not be read",
        describe_unreadable(problems),
        [Column("path", "File or folder"), Column("reason", "Reason")],
        [{"path": problem.path, "reason": problem.reason} for problem in problems_first(problems)],
        advice="\n\n".join(hints_for(problems)),
        places=["path"],
    )
    dialog.open()
    return dialog


def show_silent_changes(
    parent: QWidget, session: Session, root_name: str, changes: Sequence[SilentChange]
) -> ListDialog:
    """List files that changed without being saved, and where there are copies of the old content."""
    with session.catalog() as db:
        places = PlacesNow(db)
        rows = [
            {
                "path": change.path,
                "copies": describe_copies(sightings_of_content(db, change.old_sha256, places=places)),
            }
            for change in changes
        ]
    dialog = ListDialog(
        parent,
        "Files that changed without being saved",
        f"{plural(len(changes), 'file')} of {root_name} changed, although size and modification time are the same.",
        [Column("path", "File"), Column("copies", "Copies of the old content")],
        rows,
        advice="They may be damaged, e.g. by a failing disk, or a program kept the old modification time on purpose. "
        "Compare them with the copies before you rely on them. On the page “Backup check”, “Damaged files” makes a script that "
        "replaces them by intact copies.",
        tone="bad",
    )
    dialog.open()
    return dialog
