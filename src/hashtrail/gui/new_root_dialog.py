"""The dialog for adding a folder: its name, which files to skip, and whether to download files from the cloud.

Most of it is about the name. It stands for one folder, but a name like "nas" is easily used
again for a second folder on the same device. So the dialog explains what the name is for, says
right away if it is taken, and offers a free one.
"""

import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath

from PyQt6.QtCore import QSignalBlocker, QTimer
from PyQt6.QtWidgets import QCheckBox, QLineEdit, QPushButton, QVBoxLayout, QWidget

from hashtrail.catalog.roots import (
    SSH_HOST_PREFIX,
    Root,
    default_root_name,
    is_connected,
    problem_with_root_name,
    suggest_root_name,
    suggest_similar_name,
)
from hashtrail.errors import HashtrailError
from hashtrail.gui.dialogs import error_text, show_error
from hashtrail.gui.root_dialogs import FormDialog, SkippedNamesForm
from hashtrail.gui.widgets import PathLabel, button_text, hint_label, row_of, set_tone
from hashtrail.paths import catalog_name, location
from hashtrail.remote.connection import is_ssh_address, parse_ssh_address
from hashtrail.scan.excludes import ExcludeRules
from hashtrail.scan.targets import path_in_root, refuse_overlap, root_containing, roots_inside

ONE_NAME_PER_FOLDER = "Every folder you add needs a name of its own, even on the same device."
STILL_THERE = (
    "But the other folder is still there! If this one is a copy of it, don't tick this, and give it a name of its "
    "own. Otherwise, hashtrail forgets that there are two."
)

ABOUT_DOWNLOADS = (
    "Otherwise, the scan leaves them alone. To know what is in them, hashtrail has to read them, so macOS downloads them. That can take "
    "long, and they take space on this Mac after that. If there isn't enough, nothing is downloaded."
)

# What is typed is only looked at when the typing pauses. Otherwise, warnings would flash up and
# disappear again: "nas-photos" starts like "nas", and an address passes other folders.
TYPING_PAUSE_MS = 300


@dataclass(frozen=True)
class _Place:
    """Where the folder is, written as in scan/targets.py."""

    folder: PurePath
    host: str | None  # "ssh://..." for a folder on another machine, None for one on this computer


@dataclass(frozen=True)
class _Advice:
    """What the dialog says about the folder and its name."""

    text: str
    is_problem: bool = False  # True: the folder can't be scanned like this
    free_name: str = ""  # one that can be used instead of the typed name, if that is taken


class NewRootDialog(FormDialog):
    """Asks how to scan a new folder. Without a `folder`, it also asks for one on another machine.

    roots          all roots in the catalog
    names_in_line  names of folders that are going to be scanned, and where these are: they are
                   taken, too, although the catalog doesn't know a new root before its scan begins
    """

    def __init__(
        self,
        parent: QWidget | None,
        roots: Sequence[Root],
        folder: str = "",
        names_in_line: Mapping[str, str] | None = None,
    ):
        super().__init__(parent, "Add a folder" if folder else "Add a folder on another machine")
        self._folder = folder
        self._roots = roots
        self._roots_by_name = {catalog_name(root.name): root for root in roots}
        # Name -> the folder it stands for.
        self._taken_names = {name: _describe_place(root) for name, root in self._roots_by_name.items()}
        self._taken_names.update({catalog_name(name): place for name, place in (names_in_line or {}).items()})
        self._earlier_root: Root | None = None  # see _find_earlier_root
        self._typed_name: str | None = None  # what was typed, while the field shows another name (see _show_name_of)

        self.address_field = QLineEdit("ssh://")
        self._look_at_address()
        if folder:
            self.form.addRow("Folder", PathLabel(folder))
        else:
            self.form.addRow("Address", self.address_field)
            self.form.addRow(
                "",
                hint_label(
                    "ssh://USER@HOST/PATH, e.g. ssh://admin@nas/volume1/photos. The other machine needs ssh, with "
                    "a key instead of a password, and python3. Nothing gets installed there."
                ),
            )
        self.name_field = QLineEdit(self._suggested_name)
        self.name_field.selectAll()  # so that typing replaces it
        self.advice_label = hint_label()
        self.free_name_button = QPushButton()
        self.is_moved = QCheckBox()
        name_column = QVBoxLayout()
        name_column.setSpacing(8)
        name_column.addWidget(self.name_field)
        name_column.addWidget(self.advice_label)
        name_column.addLayout(row_of(self.free_name_button, None))
        name_column.addWidget(self.is_moved)
        self.form.addRow("Name", name_column)
        self.skipped_names = SkippedNamesForm(ExcludeRules())
        self.form.addRow("Skip", self.skipped_names)
        self.from_cloud = QCheckBox("Also download files that are only in the cloud (iCloud, Dropbox, …)")
        if folder and sys.platform == "darwin":  # a scan can't do that on another machine, and only a Mac tells which files these are
            cloud_column = QVBoxLayout()
            cloud_column.setSpacing(8)
            cloud_column.addWidget(self.from_cloud)
            cloud_column.addWidget(hint_label(ABOUT_DOWNLOADS))
            self.form.addRow("Cloud", cloud_column)
        self.add_buttons("Scan")
        (self.name_field if folder else self.address_field).setFocus()

        self._typing_pause = QTimer(self, singleShot=True, interval=TYPING_PAUSE_MS)
        self._typing_pause.timeout.connect(self._look_again)
        self.address_field.textChanged.connect(self._wait_for_pause)
        self.name_field.textChanged.connect(self._wait_for_pause)
        self.is_moved.toggled.connect(self._look_again)
        self.free_name_button.clicked.connect(self._use_free_name)
        self._look_again()

    # --- the answers -------------------------------------------------------------------------

    def address(self) -> str:
        """The path of the folder, or its address on the other machine, where "ssh://" can be left out."""
        typed = self.address_field.text().strip()
        if typed.casefold().startswith(SSH_HOST_PREFIX):
            typed = typed[len(SSH_HOST_PREFIX) :]
        return self._folder or SSH_HOST_PREFIX + typed

    def root_name(self) -> str:
        """The name for a new root: the one that was typed, or else the suggested one."""
        typed = self.name_field.text() if self._typed_name is None else self._typed_name
        return catalog_name(typed.strip()) or self._suggested_name

    def moved_root(self) -> Root | None:
        """The root whose new place this folder is; None if it is a new root."""
        return self._earlier_root if self.is_moved.isChecked() else None

    def known_root(self) -> Root | None:
        """The root that contains this folder already, so that there is nothing to add."""
        return self._known_root

    def accept(self) -> None:
        """Only close the dialog if the folder can be scanned like this."""
        self._look_again()  # the button can be faster than the pause after typing
        if self._address_error is not None:
            show_error(self, self._address_error)
        elif not self._advice().is_problem:
            super().accept()

    # --- the folder --------------------------------------------------------------------------

    def _look_at_address(self) -> None:
        """Find out everything that only depends on the address."""
        self._seen_address = self.address()
        self._place: _Place | None = None  # None as long as the address isn't complete
        self._address_error: HashtrailError | None = None
        self._known_root: Root | None = None
        self._roots_inside: list[Root] = []
        self._own_name = ""  # the name of the folder; "" if it has none, or if that isn't known yet
        self._suggested_name = ""  # the name for a new root, if none is typed
        try:
            place = self._place = _parse_place(self.address())
        except HashtrailError as error:
            self._address_error = error
            return
        self._known_root = root_containing(self._roots, place.folder, place.host)
        self._roots_inside = roots_inside(self._roots, place.folder, place.host)
        if place.folder.name != "~":  # the home folder on another machine: its name isn't known here
            self._own_name = default_root_name(place.folder)
        if self._own_name and self._known_root is None:
            self._suggested_name = suggest_root_name(place.folder, self._taken_names, place.host)

    # --- what the dialog says ----------------------------------------------------------------

    def _wait_for_pause(self) -> None:
        self.go_ahead_button.setEnabled(True)  # `accept` looks at what was typed, too
        self._typing_pause.start()

    def _look_again(self) -> None:
        """Say what will happen, or what is wrong, after something was typed or ticked."""
        self._typing_pause.stop()
        if self.address() != self._seen_address:
            self._look_at_address()
        self._ask_about_earlier_root()
        catalog_root = self.moved_root() or self._known_root
        self._show_name_of(catalog_root)
        advice = self._advice()
        self.advice_label.setText(advice.text)
        set_tone(self.advice_label, "bad" if advice.is_problem else "neutral")
        self.free_name_button.setText(button_text(f"Use “{advice.free_name}”"))
        self.free_name_button.setVisible(bool(advice.free_name))
        self.go_ahead_button.setDisabled(advice.is_problem)
        self.name_field.setPlaceholderText(self._suggested_name)
        self.name_field.setEnabled(catalog_root is None)
        self.skipped_names.setEnabled(catalog_root is None)  # other roots keep their own
        self.grow_to_fit()

    def _advice(self) -> _Advice:
        """What will happen with this folder and name, or why it doesn't work like this."""
        place, name, moved_root = self._place, self.root_name(), self.moved_root()
        if self._known_root is not None:
            known_as = location(self._known_root.name, path_in_root(place.folder, self._known_root.path))
            return _Advice(f"This folder is in the catalog already, as {known_as}. It is scanned again.")
        if place is not None:
            try:
                refuse_overlap(self._roots, place.folder, place.host, apart_from=moved_root)
            except HashtrailError as error:
                return _Advice(error_text(error), is_problem=True)
        if moved_root is not None:
            # Lists don't say when a file was changed, so after an import, every file is read once.
            reading = "" if moved_root.is_imported else ", and only new and changed files are read"
            is_on_this_computer = place is not None and place.host is None
            seems_to_be_a_copy = is_on_this_computer and not self._roots_inside and is_connected(moved_root)
            return _Advice(
                f"“{moved_root.name}” was {_describe_place(moved_root)} before, and is this folder from now on. "
                f"Its history is kept{reading}."
                + (f" {STILL_THERE}" if seems_to_be_a_copy else "")
            )
        if name in self._taken_names:
            return _Advice(
                f"{self._who_has(name)} {ONE_NAME_PER_FOLDER}", is_problem=True, free_name=self._similar_name(name)
            )
        if name or place is not None:
            problem = problem_with_root_name(name)
            if problem:
                return _Advice(problem, is_problem=True)
        name = name or "NAME"  # as long as nothing is typed
        reason = self._who_has(self._own_name) if self._own_name in self._taken_names else ONE_NAME_PER_FOLDER
        return _Advice(
            f"This folder and everything in it become the root “{name}”, and its files are shown as "
            f"{name}:path/of/file. {reason}"
        )

    def _who_has(self, name: str) -> str:
        return f"“{name}” is already the name of {self._taken_names[name]}."

    def _similar_name(self, wanted: str) -> str:
        """A free name instead of `wanted`, which is taken."""
        if wanted == self._own_name:
            return self._suggested_name
        return suggest_similar_name(wanted, self._own_name, self._taken_names)

    def _show_name_of(self, catalog_root: Root | None) -> None:
        """A root that is in the catalog already keeps its name: show that one instead of the typed one."""
        if catalog_root is not None:
            if self._typed_name is None:
                self._typed_name = self.name_field.text()
            shown = catalog_root.name
        elif self._typed_name is not None:
            shown, self._typed_name = self._typed_name, None
        else:
            return
        with QSignalBlocker(self.name_field):  # nobody has typed this
            self.name_field.setText(shown)

    def _use_free_name(self) -> None:
        self.name_field.setText(self._advice().free_name)
        self.name_field.setFocus()
        self._look_again()

    # --- a known root in a new place? --------------------------------------------------------

    def _find_earlier_root(self) -> Root | None:
        """The root that this folder may have been before, if there is one:

        - the only root inside of this folder: it can be extended to the whole folder
        - a root with the typed name, or with the folder's own name: it may be the same folder, which
          has another place now, e.g. because its disk was renamed
        """
        if self._known_root is not None or len(self._roots_inside) > 1:
            return None
        if self._roots_inside:
            return self._roots_inside[0]
        return self._roots_by_name.get(self.root_name()) or self._roots_by_name.get(self._own_name)

    def _ask_about_earlier_root(self) -> None:
        root = self._earlier_root = self._find_earlier_root()
        if root is None:
            question = ""
        elif self._roots_inside:
            question = f"Extend “{root.name}” to this whole folder"
        elif root.is_imported:
            question = f"This is the folder from the imported lists of “{root.name}”"
        else:
            question = f"This is the same folder as “{root.name}”, in a new place"
        if button_text(question) != self.is_moved.text():
            self.is_moved.setText(button_text(question))
            with QSignalBlocker(self.is_moved):
                self.is_moved.setChecked(False)  # the answer was for another question
        self.is_moved.setVisible(bool(question))


def _parse_place(address: str) -> _Place:
    if not is_ssh_address(address):
        return _Place(Path(address), host=None)
    ssh_address = parse_ssh_address(address)
    return _Place(PurePosixPath(ssh_address.path), ssh_address.host_label)


def _describe_place(root: Root) -> str:
    return f"the imported lists of {root.path}" if root.is_imported else root.address
