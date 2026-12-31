"""Makes the pictures in docs/images/, with invented files only. So nobody has to photograph a real catalog.

    .venv/bin/python docs/make_screenshots.py

It creates a few folders in a temporary place, scans them, and takes pictures of the window without showing it.
Your own catalog and settings aren't used.
"""

import os
import sys
import tempfile
import time
from collections.abc import Iterable
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"  # nothing appears on the screen
os.environ["QT_SCALE_FACTOR"] = "2"  # sharp on every display

import structlog
from PyQt6.QtWidgets import QApplication, QTableWidget

from hashtrail.analysis import disk_risks
from hashtrail import finder_actions, launch_agent
from hashtrail.backups import back_up
from hashtrail.catalog.database import open_catalog
from hashtrail.catalog.roots import require_root, set_root_schedule
from hashtrail.gui.main_window import MainWindow
from hashtrail.gui.style import apply_colors
from hashtrail.mounted_disks import DiskBehind
from hashtrail.scan.scanner import scan_address

IMAGES = Path(__file__).parent / "images"
MB = 1_000_000


def write(folder: Path, names: Iterable[str], size: int) -> None:
    """Files with invented content. Those with the same name and size are copies of each other.

    They take hardly any space: after the first bytes, they are "holes" that the disk doesn't store.
    """
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        with (folder / name).open("wb") as file:
            file.write(name.encode())
            file.truncate(size + sum(name.encode()) * 1000)  # not all of the same size


def photos(year: int, numbers: range) -> list[str]:
    return [f"IMG_{year}_{number:04}.jpg" for number in numbers]


def make_disks(disks: Path) -> dict[str, Path]:
    """Three places with files, as many people have them. Returns the name of each root, and its folder."""
    nas = disks / "nas/Photos"
    write(nas / "2023 Norway", photos(2023, range(1, 240)), 4 * MB)
    write(nas / "2024 Garden", photos(2024, range(1, 150)), 3 * MB)
    write(nas / "2025 Birthday", photos(2025, range(1, 90)), 5 * MB)
    write(nas / "Videos", [f"Video {number}.mp4" for number in range(1, 9)], 180 * MB)

    usb = disks / "usb-disk"
    write(usb / "Old backup/Norway", photos(2023, range(1, 240)), 4 * MB)
    write(usb / "Old backup/Garden", photos(2024, range(20, 150)), 3 * MB)
    write(usb / "Videos", [f"Video {number}.mp4" for number in range(3, 9)], 180 * MB)
    write(usb / "Letters", [f"Letter {number}.pdf" for number in range(1, 40)], MB // 5)

    laptop = disks / "laptop/Documents"
    write(laptop / "Letters", [f"Letter {number}.pdf" for number in range(1, 44)], MB // 5)
    write(laptop / "To sort", photos(2025, range(1, 60)), 5 * MB)
    return {"nas-photos": nas, "usb-disk": usb, "documents": laptop}


class Photographer:
    """Opens the window with a catalog, and takes pictures of it."""

    def __init__(self, app: QApplication, catalog: Path, disks: Path):
        self._app = app
        self._disks = disks
        self.window = MainWindow(catalog)
        self.window.menuBar().hide()  # a Mac shows it at the top of the screen, not in the window
        self.window.resize(1180, 600)
        self.window.show()

    def wait(self) -> None:
        """Until the window has found everything it shows."""
        quiet_until = time.monotonic() + 0.4
        while self.window.session.is_busy() or time.monotonic() < quiet_until:
            self._app.processEvents()
            time.sleep(0.005)

    def take(self, name: str) -> None:
        self.wait()
        self._hide_temporary_place()
        self._app.processEvents()
        self.window.grab().save(str(IMAGES / f"{name}.png"))
        print(f"docs/images/{name}.png")

    def _hide_temporary_place(self) -> None:
        """The disks are in a temporary folder. Show them where they would be on a Mac."""
        for table in self.window.findChildren(QTableWidget):
            for row in range(table.rowCount()):
                for column in range(table.columnCount()):
                    item = table.item(row, column)
                    if item is not None and str(self._disks) in item.text():
                        text = item.text().replace(f"{self._disks}/laptop", "/Users/me")
                        item.setText(text.replace(str(self._disks), "/Volumes"))


def pretend_there_are_three_disks() -> None:
    """All of them are only folders on this computer."""
    names = {"nas-photos": "nas", "usb-disk": "usb-disk", "documents": "this computer"}
    disk_risks._disk_behind_root = lambda root: DiskBehind(names[root.name], names[root.name], is_machine=root.name == "nas-photos")


def main() -> None:
    pretend_there_are_three_disks()
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(50))  # be quiet
    IMAGES.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as temporary:
        place = Path(temporary).resolve()
        launch_agent.AGENTS_FOLDER = place / "LaunchAgents"  # whether your own background scans are on is nobody's business
        finder_actions.SERVICES_FOLDER = place / "Services"
        db = open_catalog(place / "catalog.db")
        folders = make_disks(place / "disks")
        for name, folder in folders.items():
            scan_address(db, str(folder), root_name=name)
        (folders["usb-disk"] / "Letters/Letter 7.pdf").unlink()  # so the backup check finds out that a copy is gone
        set_root_schedule(db, require_root(db, "nas-photos"), "day")
        set_root_schedule(db, require_root(db, "usb-disk"), "month")
        back_up(db)
        db.close()

        app = QApplication([])
        app.setStyle("Fusion")
        for mode in ("light", "dark"):
            apply_colors(app, is_dark=mode == "dark")
            photographer = Photographer(app, place / "catalog.db", place / "disks")
            window = photographer.window
            window.show_page(window.roots_page)
            photographer.take(f"roots-{mode}")
            window.show_page(window.similar_folders_page)
            photographer.take(f"similar-folders-{mode}")
            window.show_page(window.duplicates_page)
            photographer.take(f"duplicates-{mode}")
            window.check_folder("documents:Letters")
            photographer.take(f"backup-check-{mode}")
            window.clean_up_folder("usb-disk:Old backup", "nas-photos:")
            photographer.take(f"clean-up-{mode}")
            window.compare_folders("nas-photos:", "usb-disk:")
            photographer.take(f"structure-{mode}")
            window.compare_folders("nas-photos:2024 Garden", "usb-disk:Old backup/Garden")
            window.compare_page.kind.choose("only in A")
            photographer.take(f"compare-{mode}")
            window.show_page(window.backup_check_page)
            window.backup_check_page.tabs.setCurrentWidget(window.backup_check_page.disks_tab)
            window.backup_check_page.disks_tab.check()
            photographer.take(f"disks-{mode}")
            window.show_page(window.find_file_page)
            window.find_file_page.search_tab.words.setText("norway *.jpg")
            photographer.take(f"find-{mode}")
            window.close()
    sys.stdout.flush()
    os._exit(0)  # without waiting for Qt to take down the windows


if __name__ == "__main__":
    main()
