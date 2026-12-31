"""Tests of the tab "Structure" on the page "Compare folders": the picture, and what can be done in it. (What it shows is tested in test_structure.py.)

Run without a screen (Qt's "offscreen" platform). Skipped if PyQt6 is not installed.
"""

import os
import time

import pytest

pytest.importorskip("PyQt6.QtWidgets", reason="the GUI extra (PyQt6) is not installed")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QEvent, QPoint, QPointF, Qt  # noqa: E402  (needs the platform set first)
from PyQt6.QtGui import QColor, QContextMenuEvent, QHelpEvent  # noqa: E402
from PyQt6.QtTest import QTest  # noqa: E402
from PyQt6.QtWidgets import QApplication, QMenu, QToolTip  # noqa: E402

from hashtrail.analysis.structure import FILES, FOLDER, MORE, SAME_PLACE, A, B  # noqa: E402
from hashtrail.catalog.database import open_catalog  # noqa: E402
from hashtrail.gui.main_window import MainWindow  # noqa: E402
from hashtrail.gui.structure_view import ROW_HEIGHT  # noqa: E402
from hashtrail.gui.style import DARK, LIGHT, apply_colors  # noqa: E402

from helpers import scan_tree, write_files  # noqa: E402

TREES = {
    "nas": {
        **{f"Norway/Day {day}/{number}.jpg": f"{day} {number}" for day in (1, 2) for number in range(5)},
        **{f"Music/Album {album}/{number}": f"song {album} {number}" for album in range(20) for number in range(2)},
        "Letters/1": "letter", "Letters/2": "old text", "New/x": "only here",
    },
    "usb": {
        **{f"Trips/2023/Day {day}/{number}.jpg": f"{day} {number}" for day in (1, 2) for number in range(5)},
        **{f"Music/Album {album}/{number}": f"song {album} {number}" for album in range(20) for number in range(2)},
        "Letters/1": "letter", "Letters/2": "new text",
    },
    "flat a": {"1": "1", "2": "2"},
    "flat b": {"1": "1", "2": "changed"},
    "deep": {f"Backup/nas/Norway/Day {day}/{number}.jpg": f"{day} {number}" for day in (1, 2) for number in range(5)} | {"Letters/9": "9"},
}  # fmt: skip


@pytest.fixture
def window(qt_app, tmp_path):
    db = open_catalog(tmp_path / "catalog.db")
    for name, files in TREES.items():
        write_files(tmp_path / name, files)
        scan_tree(db, tmp_path / name, name)
    db.close()
    window = MainWindow(tmp_path / "catalog.db")
    window.resize(1200, 800)
    window.show()
    wait_for_quiet(window)
    yield window
    window.session.stop_all_jobs()
    window.close()


def wait_for_quiet(window, timeout=10.0):
    deadline = time.monotonic() + timeout
    while window.session.is_busy():
        assert time.monotonic() < deadline, "timed out"
        QApplication.processEvents()
        time.sleep(0.002)
    QApplication.processEvents()


def compare(window, a: str = "nas:", b: str = "usb:"):
    window.compare_folders(a, b)
    wait_for_quiet(window)
    return window.compare_page.structure


def row(view, side: int, path: str, kind: str = FOLDER):
    return next(it for it in view.canvas.picture.rows[side] if (it.path, it.kind) == (path, kind))


def paths(view, side: int) -> list[str]:
    return [it.path if it.kind == FOLDER else f"{it.path}:{it.kind}" for it in view.canvas.picture.rows[side]]


def click(view, it, on_arrow: bool = False, twice: bool = False) -> None:
    place = view.canvas.arrow_area(it).center() if on_arrow else view.canvas.row_area(it).center()
    (QTest.mouseDClick if twice else QTest.mouseClick)(view.canvas, Qt.MouseButton.LeftButton, pos=place)


def test_picture_comes_first(window):
    view, page = compare(window), window.compare_page
    assert page.kind.tabText(0) == "Structure" and page.kind.currentIndex() == 0
    assert view.isVisible() and view.words.isVisible() and view.pair_button.isVisible() and not page.table.isVisible()
    assert {"Norway", "Letters", "Music", "New"} <= set(paths(view, A)) and "Trips/2023" in paths(view, B)
    assert "A 2 contents, B 1 content" in page.verdict.text()
    assert "Click on a folder" in view.text.text() and not view.pair_button.isEnabled()
    page.kind.choose("in another place")
    assert page.table.isVisible() and page.table.rowCount() == 10 and not view.isVisible() and not view.words.isVisible() and not view.pair_button.isVisible()
    assert "Files: " in page.remarks.text()
    page.compare()  # who has chosen a list stays there
    wait_for_quiet(window)
    assert page.kind.value() == "in another place" and page.table.rowCount() == 10


def test_two_folders_without_folders_in_them(window):
    view = compare(window, "flat a:", "flat b:")
    assert window.compare_page.kind.value() == "" and window.compare_page.table.isVisible() and not view.isVisible()
    window.compare_page.kind.choose("structure")
    assert view.isVisible() and paths(view, A) == [""]
    window.compare_page.compare()
    wait_for_quiet(window)
    assert view.isVisible()  # the user wants to see it


def test_doubts_are_said_next_to_the_picture(window, tmp_path):
    db = open_catalog(tmp_path / "catalog.db")
    db.execute("UPDATE file_version SET mtime_ns = NULL WHERE folder_id IN (SELECT f.id FROM folder f JOIN root r ON r.id = f.root_id WHERE r.name = 'usb')")
    db.commit()
    db.close()
    view = compare(window)
    assert view.isVisible() and "But: " in window.compare_page.remarks.text() and "only known from an imported list" in window.compare_page.remarks.text()


def test_clicks_open_and_close_folders(window):
    view = compare(window)
    norway = row(view, A, "Norway")
    assert norway.can_open and not norway.is_open
    click(view, norway)
    assert view.canvas.selected() == norway and not row(view, A, "Norway").is_open  # one click only says something about it
    assert view.title.text() == "A: nas:Norway  ·  10 files  ·  30 B"
    assert view.text.text() == "All of them are in B, but in another place: in “Trips/2023”."
    click(view, row(view, A, "Norway"), on_arrow=True)
    wait_for_quiet(window)
    assert row(view, A, "Norway").is_open and row(view, B, "Trips/2023").is_open and "Norway/Day 2" in paths(view, A)
    assert view.canvas.selected() is row(view, A, "Norway")  # it stays selected
    assert row(view, A, "Norway/Day 1").line == row(view, B, "Trips/2023/Day 1").line
    click(view, row(view, B, "Trips/2023"), twice=True)
    wait_for_quiet(window)
    assert not row(view, A, "Norway").is_open and not row(view, B, "Trips/2023").is_open
    assert not row(view, A, "Music").is_open  # it is the same on both sides
    click(view, row(view, A, "Music"), on_arrow=True)
    wait_for_quiet(window)
    assert row(view, A, "Music", MORE).name == "14 more folders, all the same"
    click(view, row(view, B, "Music", MORE))
    wait_for_quiet(window)
    assert "Music:more" not in paths(view, A) + paths(view, B) and "Music/Album 19" in paths(view, B)
    QTest.mouseClick(view.canvas, Qt.MouseButton.LeftButton, pos=QPoint(view.canvas.width() // 2, 5))  # beside all rows
    assert view.canvas.selected() is None and "Click on a folder" in view.text.text()


def test_quick_clicks_are_not_lost(window):
    """The second one can come before the picture after the first one is there."""
    view = compare(window)
    view.open_row(row(view, A, "Norway"))
    view.open_row(row(view, A, "Music"))
    wait_for_quiet(window)
    assert row(view, A, "Norway").is_open and row(view, A, "Music").is_open


def test_clicked_folder_stays_where_it_is(window):
    window.resize(1000, 560)
    view = compare(window)
    for kind in (FOLDER, MORE):
        view.open_row(row(view, A, "Music", kind))
        wait_for_quiet(window)
    bar = view.scroll_area.verticalScrollBar()
    norway = row(view, A, "Norway")
    bar.setValue(norway.line * ROW_HEIGHT - 60)
    before = norway.line * ROW_HEIGHT - bar.value()
    assert bar.value() > 0
    view.open_row(row(view, A, "Norway"))
    wait_for_quiet(window)
    assert row(view, A, "Norway").line * ROW_HEIGHT - bar.value() == before
    compare(window)
    assert bar.value() == 0


def test_keyboard(window):
    view = compare(window)
    view.canvas.setFocus()

    def press(*keys) -> None:
        for key in keys:
            QTest.keyClick(view.canvas, key)
        wait_for_quiet(window)

    press(Qt.Key.Key_Return)  # nothing is selected
    assert view.canvas.selected() is None
    press(Qt.Key.Key_Down)
    assert view.canvas.selected().path == "" and view.canvas.selected().side == A
    press(Qt.Key.Key_Up, Qt.Key.Key_Down)
    assert view.canvas.selected() is view.canvas.picture.rows[A][1]
    while view.canvas.selected().path != "Norway":
        press(Qt.Key.Key_Down)
    press(Qt.Key.Key_Right)
    assert view.canvas.selected() is row(view, B, "Trips/2023") and view.canvas.accessibleDescription() == view.text.text() != ""
    press(Qt.Key.Key_Return)
    assert row(view, A, "Norway").is_open and view.canvas.selected().path == "Trips/2023"
    press(Qt.Key.Key_Left, Qt.Key.Key_Space)
    assert not row(view, A, "Norway").is_open
    press(*[Qt.Key.Key_Down] * 60)
    assert view.canvas.selected() is view.canvas.picture.rows[A][-1]


def test_compare_only_these_two(window):
    view, page = compare(window), window.compare_page
    click(view, row(view, B, "Trips/2023"))
    assert view.pair_button.isEnabled()
    view.pair_button.click()
    wait_for_quiet(window)
    assert (page.folder_a.text(), page.folder_b.text()) == ("nas:Norway", "usb:Trips/2023")
    assert page.verdict.text() == "A and B are the same: 10 files, all in the same places."  # nothing is "in another place" anymore
    click(view, row(view, A, "Day 1"))
    assert view.title.text().startswith("A: nas:Norway/Day 1")
    click(view, row(view, A, ""))
    assert not view.pair_button.isEnabled()  # that is what is compared already
    view = compare(window)
    click(view, row(view, A, "New"))
    assert view.text.text() == "It isn’t in B." and not view.pair_button.isEnabled()


@pytest.mark.parametrize("is_deep_one_first", [True, False])
def test_folder_that_is_only_a_level_deeper(window, is_deep_one_first):
    view, page = compare(window, *(("deep:", "nas:Norway") if is_deep_one_first else ("nas:Norway", "deep:"))), window.compare_page
    names = "AB" if is_deep_one_first else "BA"
    assert f"Most of {names[1]} is in “Backup/nas/Norway” of {names[0]}, with the same folders." in view.text.text()
    view.pair_button.click()
    wait_for_quiet(window)
    assert page.verdict.text().startswith("A and B are the same: 10 files") and {page.folder_a.text(), page.folder_b.text()} == {"deep:Backup/nas/Norway", "nas:Norway"}


def test_menu_of_a_folder(window, monkeypatch):
    view = compare(window)
    texts = [action.text() for action in view.row_menu(row(view, A, "Norway")).actions() if not action.isSeparator()]
    assert texts[:3] == ["Open folder", "Compare only these two", "Can this folder be deleted?"] and "Copy path" in texts
    assert view.canvas.selected().path == "Norway"
    asked = []
    window.compare_page.check_wanted.disconnect()
    window.compare_page.check_wanted.connect(asked.append)
    menu = view.row_menu(row(view, B, "Trips/2023"))
    next(action for action in menu.actions() if action.text() == "Can this folder be deleted?").trigger()
    next(action for action in menu.actions() if action.text() == "Open folder").trigger()
    wait_for_quiet(window)
    assert asked == ["usb:Trips/2023"] and row(view, A, "Norway").is_open
    assert view.row_menu(row(view, A, "Norway")).actions()[0].text() == "Close folder"
    opened = []
    monkeypatch.setattr(QMenu, "exec", lambda menu, position: opened.append(menu.actions()[0].text()))
    place = view.canvas.row_area(row(view, A, "Norway/Day 1")).center()
    QApplication.sendEvent(view.canvas, QContextMenuEvent(QContextMenuEvent.Reason.Mouse, place, view.canvas.mapToGlobal(place)))
    assert opened == ["Compare only these two"]  # there is no folder in it


def test_what_the_mouse_is_over(window, monkeypatch):
    view = compare(window)
    canvas, picture = view.canvas, view.canvas.picture
    tip = canvas.tip_at(canvas.row_area(row(view, A, "Norway")).center())
    assert tip == "Norway\n10 files. All of them are in B, but in another place: in “Trips/2023”."
    assert canvas.tip_at(canvas.row_area(row(view, B, "")).center()).startswith("usb:/\n")
    number = next(number for number, band in enumerate(picture.bands) if picture.rows[A][band.row_a].path == "Norway")
    on_band = canvas._paths[number].boundingRect().center()
    assert canvas.band_at(on_band) == number
    assert canvas.tip_at(on_band.toPoint()) == "A: Norway\nB: Trips/2023\n10 files, with the same content, in another place"
    shown = []
    monkeypatch.setattr(QToolTip, "showText", lambda position, text, widget: shown.append(text))
    QApplication.sendEvent(canvas, QHelpEvent(QEvent.Type.ToolTip, on_band.toPoint(), QPoint(0, 0)))
    assert shown == [canvas.tip_at(on_band.toPoint())]
    QTest.mouseMove(canvas, on_band.toPoint())
    assert canvas._active_bands() == {number}
    QTest.mouseMove(canvas, canvas.row_area(row(view, A, "Norway")).center())
    assert canvas._active_bands() == {number}
    QTest.mouseMove(canvas, canvas.row_area(row(view, A, "")).center())
    assert canvas._active_bands() == set(range(len(picture.bands)))  # an open folder: all that is in it
    canvas.leaveEvent(None)
    assert canvas._active_bands() == set() and canvas.tip_at(QPoint(canvas.width() // 2, 3)) == ""


@pytest.mark.parametrize("colors", [LIGHT, DARK])
def test_colors(window, colors):
    apply_colors(QApplication.instance(), is_dark=colors is DARK)
    try:
        view = compare(window)
        canvas, picture = view.canvas, view.canvas.picture
        image = canvas.grab().toImage()
        scale = image.width() / canvas.width()

        def color_at(point: QPointF) -> str:
            return QColor(image.pixel(int(point.x() * scale), int(point.y() * scale))).name()

        for path, color in (("Norway", colors.accent), ("New", colors.bad), ("Letters", colors.same_place)):
            bar = canvas._bar_area(row(view, A, path))
            assert color_at(QPointF(bar.center().x(), bar.top() + 3)) == color, path
        letters = canvas._bar_area(row(view, A, "Letters"))  # one of the two was changed
        assert color_at(QPointF(letters.center().x(), letters.bottom() - 3)) == colors.bad
        band = next(number for number, it in enumerate(picture.bands) if it.kind == SAME_PLACE)
        assert color_at(canvas._paths[band].boundingRect().center()) not in (colors.same_place, colors.surface)  # a light one
    finally:
        apply_colors(QApplication.instance(), is_dark=False)


@pytest.mark.parametrize("width", [700, 1000, 2400])
def test_everything_has_its_place_in_every_width(window, width):
    window.resize(width, 700)
    view = compare(window)
    view.open_row(row(view, A, "Norway"))
    wait_for_quiet(window)
    canvas, picture = view.canvas, view.canvas.picture
    areas = [canvas.row_area(it) for rows in picture.rows for it in rows]
    assert all(canvas.rect().contains(area) for area in areas) and len({(area.x(), area.y()) for area in areas}) == len(areas)
    for side in (A, B):
        for it in picture.rows[side]:
            assert canvas.row_at(canvas.row_area(it).center()) is it and canvas.row_area(it).contains(canvas.arrow_area(it).center())
    for band, path in zip(picture.bands, canvas._paths, strict=True):
        one, other = canvas._bar_area(picture.rows[A][band.row_a]), canvas._bar_area(picture.rows[B][band.row_b])
        assert path.boundingRect().left() == one.right() and path.boundingRect().right() == other.left()
        assert one.top() - 1 <= path.elementAt(0).y <= one.bottom() + 1
    canvas.grab()


def test_old_picture_disappears(window, tmp_path):
    view = compare(window)
    window.session.catalog_changed.emit()
    assert view.canvas.picture is None and view.text.text() == "" and not view.pair_button.isEnabled()
    view.canvas.grab()
    QTest.mouseClick(view.canvas, Qt.MouseButton.LeftButton, pos=QPoint(20, 20))
    QTest.keyClick(view.canvas, Qt.Key.Key_Down)
    assert view.canvas.selected() is None
    view = compare(window)
    norway = row(view, A, "Norway")
    view.open_row(norway)
    window.session.catalog_changed.emit()  # while a new picture is made
    wait_for_quiet(window)
    assert view.canvas.picture is None
    view.open_row(norway)  # nothing happens
    assert not window.session.is_busy()


def test_names_that_look_like_something_else(window, tmp_path):
    db = open_catalog(tmp_path / "catalog.db")
    files = {"<b>bold</b>/1": "1", "a & b/%s/1": "2", "x" * 200 + "/1": "3", "zwei\nZeilen/1": "4", "zwei\nZeilen/2/1": "5"}
    for name in ("odd a", "odd b"):
        write_files(tmp_path / name, files)
        scan_tree(db, tmp_path / name, name)
    db.close()
    view = compare(window, "odd a:", "odd b:")
    for it in view.canvas.picture.rows[A]:
        view.canvas.select(it)
        assert view.title.text().startswith(f"A: odd a:{it.path or '/'}  ·  ")
        view.canvas.grab()
    assert view.text.textFormat() == Qt.TextFormat.PlainText
    view.open_row(row(view, A, "zwei\nZeilen"))
    wait_for_quiet(window)
    assert row(view, A, "zwei\nZeilen", FILES).numbers.files == 1
