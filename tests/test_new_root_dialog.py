"""Tests of the dialog for adding a folder: what it says while an address or a name is typed.

Run without a screen (Qt's "offscreen" platform). Skipped if PyQt6 is not installed.
"""

import os
from pathlib import Path

import pytest

pytest.importorskip("PyQt6.QtWidgets", reason="the GUI extra (PyQt6) is not installed")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import Qt  # noqa: E402  (needs the platform set first)
from PyQt6.QtTest import QTest  # noqa: E402
from PyQt6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from hashtrail.catalog.roots import Root  # noqa: E402
from hashtrail.gui import new_root_dialog  # noqa: E402
from hashtrail.gui.new_root_dialog import NewRootDialog  # noqa: E402

from helpers import two_ways_to_write  # noqa: E402

ROOTS = [
    Root(1, "qnap", Path("/Volumes/Photos"), "laptop"),
    Root(2, "Bilder", Path("/Volumes/usb1/Bilder"), "laptop"),
    Root(3, "backup", Path("/share/Backup"), "ssh://admin@nas"),
    Root(4, "old-nas", Path("/share"), host=None),  # imported
]


@pytest.fixture
def open_dialog(qt_app, monkeypatch):
    """A function that opens the dialog. It looks at what is typed at once, without waiting for a pause."""
    monkeypatch.setattr(new_root_dialog, "TYPING_PAUSE_MS", 0)
    dialogs = []

    def open_it(folder="", roots=ROOTS, **options) -> NewRootDialog:
        dialog = NewRootDialog(None, roots, folder, **options)
        dialogs.append(dialog)
        dialog.show()
        return dialog

    yield open_it
    for dialog in dialogs:
        dialog.close()


def type_text(dialog, text):
    """Type into the field that has the focus."""
    QTest.keyClicks(dialog.focusWidget(), text)
    QApplication.processEvents()


def press(dialog, key):
    QTest.keyClick(dialog.focusWidget(), key)


def is_open(dialog) -> bool:
    return dialog.isVisible()


def test_name_can_be_typed_right_away(open_dialog):
    dialog = open_dialog("/Volumes/Docs")
    assert "become the root “Docs”" in dialog.advice_label.text()
    type_text(dialog, "papers")  # replaces the suggestion
    assert dialog.root_name() == "papers" and "papers:path/of/file" in dialog.advice_label.text()
    press(dialog, Qt.Key.Key_Return)
    assert not is_open(dialog) and dialog.result() and dialog.address() == "/Volumes/Docs"


def test_taken_name_is_noticed_and_a_free_one_is_offered(open_dialog):
    dialog = open_dialog("/Volumes/Docs")
    type_text(dialog, "qnap")
    assert "“qnap” is already the name of /Volumes/Photos." in dialog.advice_label.text()
    assert not dialog.go_ahead_button.isEnabled()
    assert dialog.free_name_button.text() == "Use “qnap-Docs”"

    press(dialog, Qt.Key.Key_Tab)
    press(dialog, Qt.Key.Key_Return)  # on this button
    assert dialog.root_name() == "qnap-Docs" and "the root “qnap-Docs”" in dialog.advice_label.text()
    assert dialog.go_ahead_button.isEnabled() and not dialog.free_name_button.isVisible()
    press(dialog, Qt.Key.Key_Return)  # the focus is back in the field
    assert not is_open(dialog) and dialog.result()


def test_nothing_flashes_up_while_typing_but_enter_is_not_faster_than_the_check(open_dialog, monkeypatch):
    monkeypatch.setattr(new_root_dialog, "TYPING_PAUSE_MS", 60_000)
    dialog = open_dialog("/Volumes/Docs")
    type_text(dialog, "qnap")
    assert "already" not in dialog.advice_label.text()
    press(dialog, Qt.Key.Key_Return)
    assert is_open(dialog) and "“qnap” is already the name" in dialog.advice_label.text()
    type_text(dialog, "-2")
    press(dialog, Qt.Key.Key_Return)  # works at once, although the last check said no
    assert not is_open(dialog) and dialog.root_name() == "qnap-2"


def test_names_that_no_folder_can_have(open_dialog):
    dialog = open_dialog("/Volumes/Docs")
    type_text(dialog, "a:b")
    assert "can't contain a colon" in dialog.advice_label.text() and not dialog.go_ahead_button.isEnabled()
    dialog = open_dialog("/", roots=[])  # this folder has no name that could be suggested
    assert dialog.name_field.text() == "" and "Please choose a name" in dialog.advice_label.text()
    type_text(dialog, "mac")
    assert dialog.go_ahead_button.isEnabled()


def test_umlauts_are_compared_however_they_are_written(open_dialog):
    from_finder, typed = two_ways_to_write("Bücher")
    dialog = open_dialog("/Volumes/usb", roots=[Root(1, from_finder, Path("/Volumes/a"), "laptop")])
    dialog.name_field.setText(typed)  # Qt's tests can only press keys for plain letters
    QApplication.processEvents()
    assert "is already the name of /Volumes/a" in dialog.advice_label.text()


def test_ampersand_in_a_name_is_shown(open_dialog):
    dialog = open_dialog("/Volumes/Docs", roots=[Root(1, "Fotos & Videos", Path("/Volumes/a"), "laptop")])
    type_text(dialog, "Fotos & Videos")
    assert dialog.free_name_button.text() == "Use “Fotos && Videos-Docs”"  # how Qt wants it for one "&"
    assert "“Fotos && Videos”" in dialog.is_moved.text()
    dialog.free_name_button.click()
    assert dialog.root_name() == "Fotos & Videos-Docs"


def test_names_of_folders_in_line_are_taken_too(open_dialog):
    dialog = open_dialog("/Volumes/b/Docs", names_in_line={"Docs": "/Volumes/a/Docs"})
    assert dialog.root_name() == "b-Docs"
    assert "“Docs” is already the name of /Volumes/a/Docs." in dialog.advice_label.text()
    assert not dialog.is_moved.isVisible()  # it isn't in the catalog yet, so it can't have been moved


def test_folder_can_be_a_known_one_in_a_new_place(open_dialog):
    dialog = open_dialog("/Volumes/usb1 (old)/Bilder")
    assert dialog.root_name() == "usb1 (old)-Bilder" and dialog.moved_root() is None
    assert "“Bilder” is already the name of /Volumes/usb1/Bilder." in dialog.advice_label.text()
    dialog.is_moved.click()
    assert dialog.moved_root().name == "Bilder"
    assert "“Bilder” was /Volumes/usb1/Bilder before, and is this folder from now on" in dialog.advice_label.text()
    assert not dialog.name_field.isEnabled() and not dialog.skipped_names.isEnabled()  # it keeps its own
    assert dialog.name_field.text() == "Bilder"
    dialog.is_moved.click()
    assert dialog.name_field.isEnabled() and dialog.name_field.text() == "usb1 (old)-Bilder"

    dialog = open_dialog("/Volumes/Photos-1")
    type_text(dialog, "qnap")
    assert not dialog.go_ahead_button.isEnabled()
    dialog.is_moved.click()
    assert dialog.go_ahead_button.isEnabled() and dialog.moved_root().name == "qnap"
    dialog.is_moved.click()
    assert not dialog.go_ahead_button.isEnabled() and dialog.moved_root() is None
    assert dialog.name_field.text() == "qnap"


def test_copy_should_not_be_taken_for_the_folder_in_a_new_place(open_dialog, tmp_path):
    (tmp_path / "usb1/Fotos").mkdir(parents=True)
    dialog = open_dialog(str(tmp_path / "usb2/Fotos"), roots=[Root(1, "Fotos", tmp_path / "usb1/Fotos", "laptop")])
    assert "still there" not in dialog.advice_label.text()
    dialog.is_moved.click()
    assert "But the other folder is still there! If this one is a copy of it" in dialog.advice_label.text()
    (tmp_path / "usb1/Fotos").rmdir()  # it really was moved
    dialog.is_moved.click()
    dialog.is_moved.click()
    assert dialog.moved_root() is not None and "still there" not in dialog.advice_label.text()


@pytest.mark.parametrize("system", ["darwin", "linux"])
def test_only_folders_on_this_mac_can_have_files_in_the_cloud(open_dialog, monkeypatch, system):
    monkeypatch.setattr(new_root_dialog.sys, "platform", system)
    dialog = open_dialog("/Volumes/Docs")
    assert dialog.from_cloud.isVisible() == (system == "darwin") and not dialog.from_cloud.isChecked()
    assert not open_dialog().from_cloud.isVisible()  # for a folder on another machine: a scan can't download anything there


def test_box_can_be_ticked_before_the_address_is_complete(open_dialog):
    dialog = open_dialog()  # for a folder on another machine: the address is only "ssh://" so far
    dialog.name_field.setFocus()
    type_text(dialog, "qnap")
    dialog.is_moved.click()
    assert dialog.moved_root().name == "qnap"
    assert "“qnap” was /Volumes/Photos before" in dialog.advice_label.text()


def test_answer_about_one_root_does_not_count_for_another(open_dialog):
    dialog = open_dialog()
    type_text(dialog, "nas/new/Bilder")
    dialog.is_moved.click()
    assert dialog.moved_root().name == "Bilder"
    dialog.address_field.setText("nas/new/qnap")
    QApplication.processEvents()
    assert "“qnap”" in dialog.is_moved.text() and dialog.moved_root() is None
    assert dialog.name_field.text() == "" and dialog.root_name() == "nas-qnap"


def test_names_of_imported_lists_are_explained(open_dialog):
    dialog = open_dialog("/Volumes/share")
    type_text(dialog, "old-nas")
    assert "“old-nas” is already the name of the imported lists of /share." in dialog.advice_label.text()
    assert dialog.is_moved.text() == "This is the folder from the imported lists of “old-nas”"


def test_root_can_be_extended_to_a_bigger_folder(open_dialog):
    dialog = open_dialog("/Volumes/usb1")
    assert "contains root 'Bilder' (/Volumes/usb1/Bilder)" in dialog.advice_label.text()
    assert not dialog.go_ahead_button.isEnabled()  # as a root of its own, it can't be added
    assert dialog.is_moved.text() == "Extend “Bilder” to this whole folder"
    dialog.is_moved.click()
    assert dialog.go_ahead_button.isEnabled() and dialog.moved_root().name == "Bilder"
    assert "only new and changed files are read" in dialog.advice_label.text()

    dialog = open_dialog("/Volumes")  # contains two roots, but only one could be extended
    assert "first remove" in dialog.advice_label.text() and not dialog.go_ahead_button.isEnabled()
    assert not dialog.is_moved.isVisible()


def test_answer_to_one_question_does_not_count_for_another(open_dialog):
    dialog = open_dialog()
    type_text(dialog, "admin@nas/new/backup")
    assert "the same folder as “backup”" in dialog.is_moved.text()
    dialog.is_moved.click()
    dialog.address_field.setText("admin@nas/share")
    QApplication.processEvents()
    assert dialog.is_moved.text() == "Extend “backup” to this whole folder" and dialog.moved_root() is None


@pytest.mark.parametrize(
    ("typed", "address", "name"),
    [
        ("admin@nas/share/Docs", "ssh://admin@nas/share/Docs", "Docs"),  # typing replaces "ssh://"
        ("ssh://nas/share/Docs/", "ssh://nas/share/Docs/", "Docs"),
        ("SSH://nas/share/Docs", "ssh://nas/share/Docs", "Docs"),
        ("nas:/volume1/Bilder", "ssh://nas:/volume1/Bilder", "nas-Bilder"),  # as for scp; "Bilder" is taken
        ("nas/~", "ssh://nas/~", ""),  # nobody knows here what the home folder is called
    ],
)
def test_address_on_another_machine(open_dialog, typed, address, name):
    dialog = open_dialog()
    assert "NAME:path/of/file" in dialog.advice_label.text()
    type_text(dialog, typed)
    assert dialog.address() == address
    assert dialog.root_name() == dialog.name_field.placeholderText() == name
    assert dialog.go_ahead_button.isEnabled() == bool(name)


def test_part_of_a_known_folder_on_another_machine_is_recognised(open_dialog):
    dialog = open_dialog()
    type_text(dialog, "admin@nas/share/Backup/2015")
    assert "in the catalog already, as backup:2015" in dialog.advice_label.text()
    assert dialog.known_root().name == dialog.name_field.text() == "backup" and not dialog.name_field.isEnabled()
    dialog.address_field.setText("admin@nas/share/Docs")
    QApplication.processEvents()
    assert dialog.known_root() is None and dialog.name_field.isEnabled() and dialog.root_name() == "Docs"
    dialog = open_dialog()
    type_text(dialog, "admin@other-nas/share/Backup/2015")  # not the same machine
    assert dialog.known_root() is None and dialog.root_name() == "2015"


def test_address_from_the_finder_is_explained(open_dialog, monkeypatch):
    # The Finder shows smb://nas/photos for a network disk. "smb" is not the name of a machine.
    shown = []
    monkeypatch.setattr(QMessageBox, "warning", lambda parent, title, text: shown.append(text))
    dialog = open_dialog()
    type_text(dialog, "smb://nas/photos")
    press(dialog, Qt.Key.Key_Return)
    assert is_open(dialog) and "smb://… is not an SSH address" in shown[0]


def test_incomplete_address_is_explained(open_dialog, monkeypatch):
    shown = []
    monkeypatch.setattr(QMessageBox, "warning", lambda parent, title, text: shown.append(text))
    dialog = open_dialog()
    type_text(dialog, "nas")
    press(dialog, Qt.Key.Key_Return)
    assert is_open(dialog) and "Not an SSH address: 'ssh://nas'" in shown[0]


def test_every_text_fits_and_tab_reaches_the_buttons_last(open_dialog):
    for dialog in (open_dialog("/Volumes/usb1 (old)/Bilder"), open_dialog()):
        assert dialog.height() >= dialog.layout().totalHeightForWidth(dialog.width())
    height = dialog.height()
    type_text(dialog, "nas/share/x")
    dialog.name_field.setText("qnap")  # now there is a button and a check box more
    QApplication.processEvents()
    assert dialog.height() >= dialog.layout().totalHeightForWidth(dialog.width()) > height

    order, widget = [], dialog.address_field
    while widget not in order:
        order.append(widget)
        widget = widget.nextInFocusChain()
    fields = [dialog.address_field, dialog.name_field, dialog.free_name_button, dialog.is_moved]
    fields += [dialog.skipped_names.use_defaults, dialog.skipped_names.own_patterns, dialog.go_ahead_button]
    assert [order.index(field) for field in fields] == sorted(order.index(field) for field in fields)


def test_escape_closes_the_dialog_without_a_scan(open_dialog):
    dialog = open_dialog("/Volumes/Docs")
    press(dialog, Qt.Key.Key_Escape)
    assert not is_open(dialog) and not dialog.result()


def test_names_to_skip(open_dialog):
    dialog = open_dialog("/Volumes/usb/Fotos")
    dialog.name_field.setText(" ")
    dialog.skipped_names.own_patterns.setPlainText("*.tmp\n\n  cache  ")
    dialog.skipped_names.use_defaults.setChecked(False)
    assert dialog.root_name() == "Fotos"  # the name of the folder, if nothing is typed
    assert dialog.skipped_names.rules().own_patterns == ("*.tmp", "cache")
    assert not dialog.skipped_names.rules().use_defaults
