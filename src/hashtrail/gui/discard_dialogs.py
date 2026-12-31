"""The dialogs about what was discarded on purpose: marking a file, a folder or a hash, and the list of all marks (see catalog/discards.py)."""

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import QCheckBox, QDialog, QFormLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget

from hashtrail.analysis.discarding import DiscardPlan, mark_as_discarded, plan_discarding
from hashtrail.catalog.discards import Discard, DiscardedContent, contents_of, list_discards, take_back
from hashtrail.errors import HashtrailError
from hashtrail.gui.dialogs import confirm, error_text, show_error
from hashtrail.gui.session import LatestSearch, Session
from hashtrail.gui.tables import DataTable
from hashtrail.gui.widgets import VerdictLabel, hint_label, primary_button, row_of
from hashtrail.output import Column
from hashtrail.paths import location, parse_location, split
from hashtrail.timestamps import format_local
from hashtrail.units import format_count, format_size

MAX_ROWS = 2000  # more contents than this are marked, but not listed


class DiscardDialog(QDialog):
    """Belongs to the window, and is only hidden when it is closed: an answer can still be on its way."""

    list_wanted = pyqtSignal()  # show all marks

    def __init__(self, parent: QWidget, session: Session):
        super().__init__(parent)
        self.session = session
        self._search = LatestSearch(session)
        self._plan: DiscardPlan | None = None
        self.setWindowTitle("Discarded on purpose")
        self.resize(860, 540)
        self.what = QLineEdit()
        self.what.setPlaceholderText("A file or folder, e.g. usb:Old/2019, also if it is gone, or a SHA-256")
        self.what.textChanged.connect(self._drop_answer)
        self.what.returnPressed.connect(self.look)
        self.above_button = QPushButton("Folder above")
        self.above_button.setToolTip("Mark the whole folder that this is in.")
        self.above_button.clicked.connect(self._go_up)
        what_row = row_of(self.what, self.above_button)
        what_row.setStretchFactor(self.what, 1)
        self.note = QLineEdit()
        self.note.setPlaceholderText("Why, e.g. all blurred (you can leave that empty)")
        self.also_copies = QCheckBox("also what still exists somewhere else")
        self.also_copies.toggled.connect(self.look)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        form.addRow("What", what_row)
        form.addRow("Note", self.note)
        form.addRow("", self.also_copies)
        self.verdict = VerdictLabel()
        self.remarks = hint_label()
        self.table = DataTable(
            [Column("place", "Was at"), Column("size", "Size", format_size, align_right=True)], stretch=["place"], places=["place"]
        )
        self.mark_button = primary_button("Mark as discarded")
        self.mark_button.clicked.connect(self.mark)
        list_button = QPushButton("What was discarded so far…")
        list_button.clicked.connect(self.list_wanted)
        close_button = QPushButton("Close")
        close_button.clicked.connect(self.close)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 18)
        layout.setSpacing(12)
        layout.addLayout(form)
        layout.addWidget(self.verdict)
        layout.addWidget(self.remarks)
        layout.addWidget(self.table, stretch=1)
        layout.addWidget(
            hint_label(
                "“Lost files” doesn't list it anymore then, and nobody asks for a copy of it. hashtrail recognises it wherever it turns "
                "up again, under any "
                "name. It deletes nothing, and you can take the mark back."
            )
        )
        layout.addLayout(row_of(list_button, None, close_button, self.mark_button))
        session.catalog_changed.connect(self._look_again)

    def ask(self, what: str = "") -> None:
        """`what`: a file or folder (ROOT:PATH), or a hash. "": the user says it."""
        self.what.setText(what)
        self.note.clear()
        self.also_copies.blockSignals(True)
        self.also_copies.setChecked(False)
        self.also_copies.blockSignals(False)
        self.open()
        self.look()

    def look(self) -> None:
        """Show what would be marked."""
        what, also_copies = self.what.text(), self.also_copies.isChecked()
        if not what.strip():
            self._drop_answer()
            return
        self._show("Looking what belongs to it…", None)
        self._search.start(
            lambda db, report_progress, should_stop: plan_discarding(db, what, also_copies, should_stop),
            lambda plan: self._show(plan.verdict, plan),
            on_failure=lambda error: self._show(error_text(error), None, "bad"),
        )

    def _look_again(self) -> None:
        if self.isVisible():
            self.look()

    def _drop_answer(self) -> None:
        """It isn't about what is typed now."""
        self._search.drop()
        self._show("Press Enter to see what will be marked." if self.what.text().strip() else "What was discarded on purpose?", None)

    def _show(self, verdict: str, plan: DiscardPlan | None, tone: str = "neutral") -> None:
        self._plan = plan
        self.verdict.show_verdict(verdict, tone)
        contents = plan.contents if plan else ()
        remarks = list(plan.remarks) if plan else []
        if len(contents) > MAX_ROWS:
            remarks.append(f"The first {MAX_ROWS:,} of {len(contents):,} are listed.")
        self.remarks.setText("\n".join(f"•  {remark}" for remark in remarks))
        self.remarks.setVisible(bool(remarks))
        self.table.set_rows([_row(content) for content in contents[:MAX_ROWS]])
        self.mark_button.setEnabled(bool(contents))
        self.above_button.setEnabled(self._folder_above() is not None)

    def _folder_above(self) -> str | None:
        """Of what is typed now, if it is a place in the catalog."""
        try:
            root_name, path = parse_location(self.what.text())
        except HashtrailError:
            return None
        return location(root_name, split(path)[0]) if path else None

    def _go_up(self) -> None:
        self.what.setText(self._folder_above() or self.what.text())
        self.look()

    def mark(self) -> None:
        plan, note = self._plan, self.note.text()
        self.mark_button.setEnabled(False)

        def fail(error: Exception) -> None:
            show_error(self, error)
            self.mark_button.setEnabled(True)

        def done(mark: Discard) -> None:
            self.close()
            self.session.catalog_changed.emit()

        self.session.run_in_background(lambda db, report_progress, should_stop: mark_as_discarded(db, plan, note), on_success=done, on_failure=fail)


class DiscardsDialog(QDialog):
    """All marks, and what the selected one stands for."""

    marking_wanted = pyqtSignal(str)  # mark something else

    def __init__(self, parent: QWidget, session: Session):
        super().__init__(parent)
        self.session = session
        self._search, self._contents_search = LatestSearch(session), LatestSearch(session)
        self.setWindowTitle("Discarded on purpose")
        self.resize(900, 560)
        self.marks = DataTable(
            [
                Column("discarded_at", "Discarded", format_local),
                Column("what", "What"),
                Column("contents", "Contents", format_count, align_right=True),
                Column("bytes", "Size", format_size, align_right=True),
                Column("still_there", "Still there", format_count, align_right=True),
                Column("note", "Note"),
            ],
            stretch=["what", "note"],
            places=["what"],
        )
        self.marks.itemSelectionChanged.connect(self._list_contents)
        self.table = DataTable(
            [Column("place", "Was at"), Column("size", "Size", format_size, align_right=True)], stretch=["place"], places=["place"]
        )
        self.take_back_button = QPushButton("Take back…")
        self.take_back_button.setToolTip("Its contents matter again.")
        self.take_back_button.clicked.connect(self.take_back)
        mark_button = QPushButton("Mark something…")
        mark_button.clicked.connect(lambda: self.marking_wanted.emit(""))
        close_button = primary_button("Close")
        close_button.clicked.connect(self.close)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 18)
        layout.setSpacing(12)
        explanation = "Nobody has to miss these contents: “Lost files” doesn't list them, and the checks don't ask for a copy of them."
        layout.addWidget(hint_label(explanation))
        layout.addWidget(self.marks, stretch=1)
        self.title = QLabel()
        self.title.setObjectName("SectionTitle")
        layout.addWidget(self.title)
        layout.addWidget(self.table, stretch=1)
        layout.addLayout(row_of(self.take_back_button, mark_button, None, close_button))
        session.catalog_changed.connect(self._look_again)
        self._show([])

    def ask(self) -> None:
        self.open()
        self._look()

    def _look_again(self) -> None:
        if self.isVisible():
            self._look()

    def _look(self) -> None:
        self._search.start(lambda db, report_progress, should_stop: list_discards(db), self._show, on_failure=lambda error: show_error(self, error))

    def _show(self, marks: list[Discard]) -> None:
        self.marks.set_empty_text("Nothing was discarded on purpose so far.")
        self.marks.set_rows([vars(mark) for mark in marks], keys=marks)
        if marks:
            self.marks.selectRow(0)
        else:
            self._list_contents()

    def _list_contents(self) -> None:
        mark: Discard | None = self.marks.selected_key()
        self.take_back_button.setEnabled(mark is not None)
        self.title.setText(f"What {mark.what} stands for" if mark else "")
        self.table.set_rows([])
        if mark is None:
            self._contents_search.drop()
            return
        self._contents_search.start(
            lambda db, report_progress, should_stop: contents_of(db, mark.id),
            lambda contents: self.table.set_rows([_row(content) for content in contents[:MAX_ROWS]]),
            on_failure=lambda error: self.title.setText(error_text(error)),
        )

    def take_back(self) -> None:
        mark: Discard = self.marks.selected_key()
        if not confirm(
            self,
            f"Take back the mark for {mark.what}?",
            "Its contents matter again: what is gone is in “Lost files” then, and the checks ask for a copy of what is still there.",
            "Take back",
        ):
            return
        self.session.run_in_background(
            lambda db, report_progress, should_stop: take_back(db, mark.id),
            on_success=lambda mark: self.session.catalog_changed.emit(),
            on_failure=lambda error: show_error(self, error),
        )


def _row(content: DiscardedContent) -> dict:
    return {"place": content.place or content.sha256.hex(), "size": content.size}
