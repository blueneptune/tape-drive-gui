from __future__ import annotations

import csv
import datetime as dt

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QDialog, QDialogButtonBox,
                               QFileDialog, QFormLayout, QHBoxLayout, QHeaderView, QLabel,
                               QLineEdit, QMessageBox, QPlainTextEdit, QPushButton, QSplitter,
                               QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from ..copier import fmt_bytes


def _date(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "—"


class _NumItem(QTableWidgetItem):
    """Sorts by a numeric value instead of the display text."""

    def __init__(self, text: str, value: float):
        super().__init__(text)
        self.setData(Qt.UserRole, value)

    def __lt__(self, other):
        return (self.data(Qt.UserRole) or 0) < (other.data(Qt.UserRole) or 0)


def _table(headers: list[str]) -> QTableWidget:
    t = QTableWidget(0, len(headers))
    t.setHorizontalHeaderLabels(headers)
    t.setSelectionBehavior(QAbstractItemView.SelectRows)
    t.setEditTriggers(QAbstractItemView.NoEditTriggers)
    t.verticalHeader().hide()
    t.setSortingEnabled(True)
    t.horizontalHeader().setStretchLastSection(True)
    return t


class CatalogTab(QWidget):
    def __init__(self, ctx):
        super().__init__()
        self.ctx = ctx
        self.tapes = []
        self.hits = []

        # ---- tapes
        self.tape_table = _table(["Tape", "Barcode", "Serial", "Files", "Size", "Indexed", "Notes"])
        self.tape_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tape_table.itemSelectionChanged.connect(self._tape_selected)
        self.tape_table.itemDoubleClicked.connect(lambda _: self.edit_tape())
        btn_edit = QPushButton("Edit label / notes…")
        btn_del = QPushButton("Remove from catalog")
        btn_edit.clicked.connect(self.edit_tape)
        btn_del.clicked.connect(self.delete_tape)
        tb = QHBoxLayout()
        tb.addWidget(QLabel("<b>Tapes</b>"))
        tb.addStretch(1)
        tb.addWidget(btn_edit)
        tb.addWidget(btn_del)
        top = QWidget()
        tl = QVBoxLayout(top)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.addLayout(tb)
        tl.addWidget(self.tape_table)

        # ---- search
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search file paths on all tapes (space-separated words)…")
        self.search.setClearButtonEnabled(True)
        self.only_selected = QCheckBox("Only selected tape")
        self.only_selected.toggled.connect(self.run_search)
        self._debounce = QTimer(self, singleShot=True, interval=250)
        self._debounce.timeout.connect(self.run_search)
        self.search.textChanged.connect(lambda: self._debounce.start())
        self.hit_count = QLabel("")
        btn_csv = QPushButton("Export CSV…")
        btn_csv.clicked.connect(self.export_csv)
        sb = QHBoxLayout()
        sb.addWidget(self.search, 1)
        sb.addWidget(self.only_selected)
        sb.addWidget(btn_csv)
        self.hit_table = _table(["Tape", "Path", "Size", "Modified"])
        self.hit_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.hit_table.horizontalHeader().setStretchLastSection(False)
        bottom = QWidget()
        bl = QVBoxLayout(bottom)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.addLayout(sb)
        bl.addWidget(self.hit_table)
        bl.addWidget(self.hit_count)

        split = QSplitter(Qt.Vertical)
        split.addWidget(top)
        split.addWidget(bottom)
        split.setSizes([200, 400])
        QVBoxLayout(self).addWidget(split)

        self.reload()

    # ------------------------------------------------------------ data

    def reload(self):
        sel = self._selected_tape()
        self.tapes = self.ctx.catalog.tapes()
        t = self.tape_table
        t.setSortingEnabled(False)
        t.setRowCount(len(self.tapes))
        for r, tp in enumerate(self.tapes):
            name = QTableWidgetItem(tp.display_name)
            name.setData(Qt.UserRole, tp.id)
            t.setItem(r, 0, name)
            t.setItem(r, 1, QTableWidgetItem(tp.barcode))
            t.setItem(r, 2, QTableWidgetItem(tp.serial))
            t.setItem(r, 3, _NumItem(f"{tp.file_count:,}", tp.file_count))
            t.setItem(r, 4, _NumItem(fmt_bytes(tp.total_bytes), tp.total_bytes))
            t.setItem(r, 5, _NumItem(_date(tp.indexed_at), tp.indexed_at))
            t.setItem(r, 6, QTableWidgetItem(tp.notes.replace("\n", " ")))
            if sel and tp.id == sel.id:
                t.selectRow(r)
        t.setSortingEnabled(True)
        t.resizeColumnsToContents()
        self.run_search()

    def _selected_tape(self):
        rows = self.tape_table.selectionModel().selectedRows(0) if self.tape_table.selectionModel() else []
        if not rows:
            return None
        tid = self.tape_table.item(rows[0].row(), 0).data(Qt.UserRole)
        return next((t for t in self.tapes if t.id == tid), None)

    def _tape_selected(self):
        if self.only_selected.isChecked() or not self.search.text().strip():
            self.run_search()

    def run_search(self):
        text = self.search.text().strip()
        tape = self._selected_tape()
        tape_id = tape.id if tape and (self.only_selected.isChecked() or not text) else None
        if not text and tape_id is None:
            self.hits = []
        else:
            self.hits = self.ctx.catalog.search(text, tape_id=tape_id)
        t = self.hit_table
        t.setSortingEnabled(False)
        t.setRowCount(len(self.hits))
        for r, h in enumerate(self.hits):
            t.setItem(r, 0, QTableWidgetItem(h.tape))
            t.setItem(r, 1, QTableWidgetItem(h.path + ("/" if h.is_dir else "")))
            t.setItem(r, 2, _NumItem("" if h.is_dir else fmt_bytes(h.size), h.size))
            t.setItem(r, 3, _NumItem(_date(h.mtime), h.mtime))
        t.setSortingEnabled(True)
        t.resizeColumnToContents(0)
        more = " (showing first 2000)" if len(self.hits) >= 2000 else ""
        self.hit_count.setText(f"{len(self.hits):,} results{more}" if (text or tape_id) else
                               "Type to search, or select a tape to list its files.")

    # ------------------------------------------------------------ actions

    def edit_tape(self):
        tape = self._selected_tape()
        if not tape:
            return
        dlg = QDialog(self)
        dlg.setWindowTitle(f"Tape {tape.display_name}")
        label = QLineEdit(tape.label)
        label.setPlaceholderText("e.g. “Photos 2015-2020 (copy A)”")
        notes = QPlainTextEdit(tape.notes)
        form = QFormLayout(dlg)
        form.addRow("Serial:", QLabel(tape.serial or "—"))
        form.addRow("Barcode:", QLabel(tape.barcode or "—"))
        form.addRow("LTFS volume:", QLabel(tape.volume_name or "—"))
        form.addRow("Label:", label)
        form.addRow("Notes:", notes)
        bb = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        form.addRow(bb)
        if dlg.exec():
            self.ctx.catalog.update_tape(tape.id, label.text().strip(), notes.toPlainText().strip())
            self.reload()

    def delete_tape(self):
        tape = self._selected_tape()
        if tape and QMessageBox.question(
                self, "Remove tape", f"Remove {tape.display_name} and its file list from the catalog?\n"
                "(Nothing on the tape itself is touched.)") == QMessageBox.Yes:
            self.ctx.catalog.delete_tape(tape.id)
            self.reload()

    def export_csv(self):
        if not self.hits:
            return
        path, _ = QFileDialog.getSaveFileName(self, "Export results", "tape-search.csv", "CSV (*.csv)")
        if path:
            with open(path, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["tape", "path", "size_bytes", "modified", "is_dir"])
                for h in self.hits:
                    w.writerow([h.tape, h.path, h.size, _date(h.mtime), int(h.is_dir)])
