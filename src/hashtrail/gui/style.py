"""The look of the GUI: a light and a dark set of colors, and one style sheet that uses them.

Widgets only get object names (e.g. "Card", "Primary"); how those look is decided here.
"""

import sys
from dataclasses import dataclass
from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import QApplication

# A gray that is readable on light and dark backgrounds, so one icon fits both.
ICONS = (Path(__file__).parent / "icons").as_posix()

# The order of the buttons in dialogs: on a Mac, the one for going ahead is on the right.
BUTTON_LAYOUT = 1 if sys.platform == "darwin" else 0


@dataclass(frozen=True)
class Colors:
    """All colors of the window. There is a set for the light mode, and one for the dark mode."""

    window: str  # background of the pages
    surface: str  # cards, tables, input fields
    alternate_row: str
    border: str
    text: str
    muted_text: str
    accent: str  # main buttons, focus, progress
    accent_text: str
    selection: str
    good: str  # e.g. "everything is backed up"
    bad: str  # e.g. "these files have no other copy"
    same_place: str  # quiet, in the picture of two folders: nothing to see here
    sidebar: str
    sidebar_text: str
    sidebar_selected: str
    sidebar_bad: str  # the sidebar is always dark, so this is a lighter one

    def muted_text_color(self) -> QColor:
        """For text that is painted by hand, where the style sheet has no influence."""
        return QColor(self.muted_text)


LIGHT = Colors(
    window="#f4f5f8",
    surface="#ffffff",
    alternate_row="#f8f9fb",
    border="#e1e4ea",
    text="#1b2130",
    muted_text="#687083",
    accent="#3566ee",
    accent_text="#ffffff",
    selection="#dce6fd",
    good="#1d8348",
    bad="#c2410c",
    same_place="#8b94a7",
    sidebar="#1c2130",
    sidebar_text="#b4bccb",
    sidebar_selected="#2c3446",
    sidebar_bad="#fb923c",
)

DARK = Colors(
    window="#15171c",
    surface="#1e2128",
    alternate_row="#22262e",
    border="#2f333d",
    text="#e5e7eb",
    muted_text="#8d95a5",
    accent="#5b86ff",
    accent_text="#ffffff",
    selection="#2a3961",
    good="#4ade80",
    bad="#fb923c",
    same_place="#6b7385",
    sidebar="#0f1115",
    sidebar_text="#a2aaba",
    sidebar_selected="#252a35",
    sidebar_bad="#fb923c",
)


_current_colors = LIGHT


def current_colors() -> Colors:
    """The set of colors in use right now."""
    return _current_colors


def follow_system_style(app: QApplication) -> None:
    """Give the application its look, in the system's light or dark mode, also when that changes."""
    app.setStyle("Fusion")  # a clean base that looks the same on every system
    hints = app.styleHints()
    apply_colors(app, is_dark=hints.colorScheme() == Qt.ColorScheme.Dark)
    hints.colorSchemeChanged.connect(lambda scheme: apply_colors(app, is_dark=scheme == Qt.ColorScheme.Dark))


def apply_colors(app: QApplication, is_dark: bool) -> None:
    global _current_colors
    _current_colors = DARK if is_dark else LIGHT
    app.setStyleSheet(style_sheet(_current_colors))


def style_sheet(colors: Colors) -> str:
    """The look of all widgets, in the language of Qt (similar to CSS)."""
    return f"""
    QWidget {{ color: {colors.text}; font-size: 13px; }}
    QMainWindow, QWidget#Content, QWidget#Page, QDialog {{ background: {colors.window}; }}

    QWidget#Sidebar {{ background: {colors.sidebar}; }}
    QLabel#AppTitle {{ color: #ffffff; font-size: 19px; font-weight: 600; padding: 22px 20px 14px 22px; }}
    QListWidget#Navigation {{
        background: transparent; border: none; outline: 0; color: {colors.sidebar_text}; font-size: 14px;
    }}
    QListWidget#Navigation::item {{ padding: 9px 12px; margin: 2px 10px; border-radius: 8px; }}
    QListWidget#Navigation::item:hover {{ background: {colors.sidebar_selected}; }}
    QListWidget#Navigation::item:selected {{ background: {colors.sidebar_selected}; color: #ffffff; }}
    QLabel#SidebarFooter {{ color: {colors.sidebar_text}; font-size: 11px; padding: 0 22px; }}
    QPushButton#SidebarButton {{
        background: transparent; color: {colors.sidebar_text}; border: 1px solid {colors.sidebar_selected};
        margin: 6px 18px 18px 18px;
    }}
    QPushButton#SidebarButton:hover {{ color: #ffffff; }}
    QPushButton#SidebarLink {{
        background: transparent; color: {colors.sidebar_text}; border: none; border-radius: 0; font-size: 11px;
        padding: 0 25px; text-align: left; text-decoration: underline;
    }}
    QPushButton#SidebarLink:hover {{ color: #ffffff; }}
    QPushButton#SidebarLink[tone="bad"] {{ color: {colors.sidebar_bad}; }}

    QLabel#PageTitle {{ font-size: 24px; font-weight: 600; }}
    QLabel#Hint {{ color: {colors.muted_text}; }}
    QLabel#Hint[tone="bad"] {{ color: {colors.bad}; }}
    QLabel#Advice {{ font-weight: 600; }}
    QLabel#SectionTitle {{ color: {colors.muted_text}; font-weight: 600; }}
    QLabel#Verdict {{ font-size: 15px; font-weight: 600; }}
    QLabel#Verdict[tone="good"] {{ color: {colors.good}; }}
    QLabel#Verdict[tone="bad"] {{ color: {colors.bad}; }}

    QTabWidget::pane {{ border: none; }}
    QTabBar::tab {{
        background: transparent; color: {colors.muted_text}; padding: 8px 14px; margin-right: 4px;
        border-bottom: 2px solid transparent;
    }}
    QTabBar::tab:selected {{ color: {colors.text}; border-bottom: 2px solid {colors.accent}; }}

    QScrollArea#Picture {{ background: {colors.surface}; border: 1px solid {colors.border}; border-radius: 10px; }}
    QScrollArea#Picture > QWidget > QWidget {{ background: transparent; }}

    QFrame#Card {{ background: {colors.surface}; border: 1px solid {colors.border}; border-radius: 12px; }}
    QLabel#CardValue {{ font-size: 22px; font-weight: 600; }}
    QLabel#CardTitle {{ font-weight: 600; }}
    QLabel#CardTitle[tone="bad"] {{ color: {colors.bad}; }}
    QLabel#CardCaption {{ color: {colors.muted_text}; font-size: 12px; }}

    QPushButton {{
        background: {colors.surface}; border: 1px solid {colors.border}; border-radius: 8px; padding: 7px 16px;
    }}
    QPushButton:hover {{ border-color: {colors.accent}; }}
    QPushButton:disabled {{ color: {colors.muted_text}; }}
    QPushButton#Primary {{
        background: {colors.accent}; color: {colors.accent_text}; border: 1px solid {colors.accent}; font-weight: 600;
    }}
    QPushButton#Primary:disabled {{ background: {colors.border}; border-color: {colors.border}; color: {colors.muted_text}; }}

    QTableWidget, QTreeWidget, QListWidget#FileList, QPlainTextEdit {{
        background: {colors.surface}; alternate-background-color: {colors.alternate_row};
        border: 1px solid {colors.border}; border-radius: 10px;
        selection-background-color: {colors.selection}; selection-color: {colors.text};
    }}
    QTableWidget, QTreeWidget {{ outline: 0; }}
    QTableWidget::item {{ padding: 0 8px; border: none; }}
    QTreeWidget::item {{ padding: 5px 8px; }}
    QTableWidget::item:selected, QTreeWidget::item:selected {{ background: {colors.selection}; color: {colors.text}; }}
    QHeaderView::section {{
        background: {colors.surface}; color: {colors.muted_text}; border: none;
        border-bottom: 1px solid {colors.border}; padding: 7px 8px; font-weight: 600;
    }}
    QHeaderView {{ background: transparent; }}
    QHeaderView::section:first {{ border-top-left-radius: 9px; }}
    QHeaderView::section:last {{ border-top-right-radius: 9px; }}
    QPlainTextEdit#ActivityLog, QPlainTextEdit#LogEntry {{
        font-family: "Menlo", "Consolas", monospace; font-size: 11px; padding: 5px 8px;
    }}

    QMenu::item:disabled {{ color: {colors.muted_text}; }}

    QDialogButtonBox {{ button-layout: {BUTTON_LAYOUT}; }}
    QLineEdit, QComboBox, QDateEdit {{
        background: {colors.surface}; border: 1px solid {colors.border}; border-radius: 7px; padding: 5px 8px;
    }}
    QLineEdit:focus, QComboBox:focus, QDateEdit:focus {{ border-color: {colors.accent}; }}
    QCheckBox {{ spacing: 7px; }}
    QCheckBox::indicator {{
        width: 14px; height: 14px; background: {colors.surface}; border: 1px solid {colors.muted_text}; border-radius: 4px;
    }}
    QCheckBox::indicator:hover, QCheckBox::indicator:focus {{ border-color: {colors.accent}; }}
    QCheckBox::indicator:checked {{
        background: {colors.accent}; border-color: {colors.accent}; image: url("{ICONS}/check.svg");
    }}
    QCheckBox::indicator:disabled {{ background: {colors.border}; border-color: {colors.border}; }}
    QLineEdit:disabled, QPlainTextEdit:disabled, QComboBox:disabled {{ background: {colors.window}; }}
    QLineEdit:disabled, QPlainTextEdit:disabled, QComboBox:disabled, QCheckBox:disabled {{ color: {colors.muted_text}; }}
    QComboBox::drop-down, QDateEdit::drop-down {{ border: none; width: 22px; }}
    QComboBox::down-arrow, QDateEdit::down-arrow {{ image: url("{ICONS}/chevron-down.svg"); width: 10px; height: 6px; }}
    QComboBox QAbstractItemView {{
        background: {colors.surface}; border: 1px solid {colors.border};
        selection-background-color: {colors.selection}; selection-color: {colors.text};
    }}

    QScrollBar:vertical {{ width: 10px; background: transparent; margin: 2px; }}
    QScrollBar:horizontal {{ height: 10px; background: transparent; margin: 2px; }}
    QScrollBar::handle {{ background: {colors.border}; border-radius: 3px; min-height: 24px; min-width: 24px; }}
    QScrollBar::handle:hover {{ background: {colors.muted_text}; }}
    QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
    QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}

    QProgressBar {{ background: {colors.border}; border: none; border-radius: 3px; max-height: 6px; }}
    QProgressBar::chunk {{ background: {colors.accent}; border-radius: 3px; }}
    QSplitter::handle {{ background: {colors.window}; }}
    """
