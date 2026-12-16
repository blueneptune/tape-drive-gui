"""Catalog tab: browse every indexed tape like File Explorer, without loading it."""
from __future__ import annotations

import csv
import datetime as dt
import os
import sys

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QDialog, QDialogButtonBox,
                               QFileDialog, QFormLayout, QHBoxLayout, QHeaderView, QLabel,
                               QLineEdit, QMenu, QMessageBox, QPlainTextEdit, QPushButton,
                               QSplitter, QStyle, QTableView, QTreeWidget, QTreeWidgetItem,
                               QVBoxLayout, QWidget)

from ..catalog import Entry, FileHit, TapeRecord
from ..copier import fmt_bytes

ROLE_KEY = Qt.UserRole          # (tape_id, folder) on tree items
ROLE_LOADED = Qt.UserRole + 1   # children fetched?


def _date(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else ""


def _plural(n: int, word: str) -> str:
    return f"{n:,} {word}" + ("" if n == 1 else "s")


class ListingModel(QAbstractTableModel):
    """Folder contents (Entry rows) or search results (FileHit rows)."""

    BROWSE_COLS = ["Name", "Size", "Items", "Modified"]
    SEARCH_COLS = ["Name", "Tape", "Folder", "Size", "Modified"]

    def __init__(self, style):
        super().__init__()
        self.rows: list = []
        self.search_mode = False
        self.dir_icon = style.standardIcon(QStyle.SP_DirIcon)
        self.file_icon = style.standardIcon(QStyle.SP_FileIcon)

    def set_rows(self, rows: list, search_mode: bool):
        self.beginResetModel()
        self.rows, self.search_mode = rows, search_mode
        self.endResetModel()

    @property
    def cols(self):
        return self.SEARCH_COLS if self.search_mode else self.BROWSE_COLS

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return len(self.cols)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return self.cols[section]
        return None

    def _cell(self, r, col: str):
        name = r.path.rsplit("/", 1)[-1]
        if col == "Name":
            return name
        if col == "Size":
            return fmt_bytes(r.size) if (r.size or not r.is_dir) else ""
        if col == "Items":
            return _plural(r.files_below, "file") if r.is_dir else ""
        if col == "Modified":
            return _date(r.mtime)
        if col == "Tape":
            return r.tape
        if col == "Folder":
            return "/" + (r.path.rsplit("/", 1)[0] if "/" in r.path else "")
        return ""

    def _sort_key(self, col: str):
        if col == "Size":
            return lambda r: (not r.is_dir, r.size)
        if col == "Items":
            return lambda r: (not r.is_dir, getattr(r, "files_below", 0))
        if col == "Modified":
            return lambda r: (not r.is_dir, r.mtime)
        return lambda r: (not r.is_dir, str(self._cell(r, col)).lower())

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        r = self.rows[index.row()]
        col = self.cols[index.column()]
        if role == Qt.DisplayRole:
            return self._cell(r, col)
        if role == Qt.DecorationRole and col == "Name":
            return self.dir_icon if r.is_dir else self.file_icon
        if role == Qt.TextAlignmentRole and col in ("Size", "Items"):
            return int(Qt.AlignRight | Qt.AlignVCenter)
        if role == Qt.ToolTipRole:
            return r.path
        return None

    def sort(self, column, order=Qt.AscendingOrder):
        self.layoutAboutToBeChanged.emit()
        rev = order == Qt.DescendingOrder
        key = self._sort_key(self.cols[column])
        # Folders stay on top in both directions, like Explorer.
        dirs = sorted((r for r in self.rows if r.is_dir), key=key, reverse=rev)
        files = sorted((r for r in self.rows if not r.is_dir), key=key, reverse=rev)
        self.rows = dirs + files
        self.layoutChanged.emit()


class CatalogTab(QWidget):
    def __init__(self, ctx):
        super().__init__()
        self.ctx = ctx
        self.tapes: dict[int, TapeRecord] = {}
        self.tape_id: int | None = None   # where we are
        self.folder = ""                  # "" = top of the tape
        self._syncing = False

        # ---- search bar
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search all tapes (space-separated words)…")
        self.search.setClearButtonEnabled(True)
        self.this_tape_only = QCheckBox("This tape only")
        self.this_tape_only.toggled.connect(self.refresh_listing)
        self._debounce = QTimer(self, singleShot=True, interval=250)
        self._debounce.timeout.connect(self.refresh_listing)
        self.search.textChanged.connect(lambda: self._debounce.start())
        self.btn_csv = QPushButton("Export CSV…")
        self.btn_csv.clicked.connect(self.export_csv)
        top = QHBoxLayout()
        top.addWidget(self.search, 1)
        top.addWidget(self.this_tape_only)
        top.addWidget(self.btn_csv)
        self.btn_file = QPushButton("Catalog file")
        file_menu = QMenu(self)
        file_menu.addAction("Back up catalog…", self.backup_catalog)
        file_menu.addAction("Restore from backup…", self.restore_catalog)
        file_menu.addSeparator()
        file_menu.addAction("Open automatic backups folder", self.open_backups)
        self.btn_file.setMenu(file_menu)
        top.addWidget(self.btn_file)

        # ---- left: tapes and their folders
        self.tree = QTreeWidget()
        self.tree.setHeaderLabel("Tapes")
        self.tree.itemExpanded.connect(self._load_children)
        self.tree.currentItemChanged.connect(self._tree_moved)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._tree_menu)
        self.drive_icon = self.style().standardIcon(QStyle.SP_DriveHDIcon)
        self.dir_icon = self.style().standardIcon(QStyle.SP_DirIcon)

        # ---- right: path bar, tape info, listing
        self.btn_up = QPushButton("Up")
        self.btn_up.clicked.connect(self.go_up)
        self.path_label = QLabel("")
        self.path_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.btn_edit = QPushButton("Edit tape…")
        self.btn_remove = QPushButton("Remove tape")
        self.btn_edit.clicked.connect(self.edit_tape)
        self.btn_remove.clicked.connect(self.delete_tape)
        nav = QHBoxLayout()
        nav.addWidget(self.btn_up)
        nav.addWidget(self.path_label, 1)
        nav.addWidget(self.btn_edit)
        nav.addWidget(self.btn_remove)

        self.info = QLabel("")
        self.info.setWordWrap(True)
        self.info.setStyleSheet("color: gray")
        self.info.setTextInteractionFlags(Qt.TextSelectableByMouse)

        self.model = ListingModel(self.style())
        self.view = QTableView()
        self.view.setModel(self.model)
        self.view.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.view.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.view.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.view.setSortingEnabled(True)
        self.view.setShowGrid(False)
        self.view.setWordWrap(False)
        self.view.verticalHeader().hide()
        self.view.verticalHeader().setDefaultSectionSize(22)
        self.view.horizontalHeader().setHighlightSections(False)
        self.view.doubleClicked.connect(self._activated)
        self.view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self._listing_menu)

        self.status = QLabel("")
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.addLayout(nav)
        rl.addWidget(self.info)
        rl.addWidget(self.view, 1)
        rl.addWidget(self.status)

        split = QSplitter(Qt.Horizontal)
        split.addWidget(self.tree)
        split.addWidget(right)
        split.setStretchFactor(1, 1)
        split.setSizes([260, 800])

        lay = QVBoxLayout(self)
        lay.addLayout(top)
        lay.addWidget(split, 1)

        self.reload()

    # ------------------------------------------------------------ data loading

    def reload(self):
        """Re-read the tape list (after indexing, editing or removing)."""
        self.tapes = {t.id: t for t in self.ctx.catalog.tapes()}
        if self.tape_id not in self.tapes:
            self.tape_id, self.folder = None, ""
        self._syncing = True
        self.tree.clear()
        for t in self.tapes.values():
            it = QTreeWidgetItem([t.display_name])
            it.setIcon(0, self.drive_icon)
            it.setData(0, ROLE_KEY, (t.id, ""))
            it.setToolTip(0, f"Barcode {t.barcode or '—'} · serial {t.serial or '—'} · "
                             f"{t.file_count:,} files · {fmt_bytes(t.total_bytes)}")
            self._add_placeholder(it, t.id, "")
            self.tree.addTopLevelItem(it)
        self._syncing = False
        if self.tape_id is None and self.tapes:
            self.tape_id = next(iter(self.tapes))
        self.navigate(self.tape_id, self.folder)

    def _add_placeholder(self, item, tape_id, folder):
        item.setData(0, ROLE_LOADED, False)
        if self.ctx.catalog.has_subfolders(tape_id, folder):
            item.addChild(QTreeWidgetItem(["…"]))

    def _load_children(self, item):
        if item.data(0, ROLE_LOADED):
            return
        tape_id, folder = item.data(0, ROLE_KEY)
        item.takeChildren()
        for e in self.ctx.catalog.list_dir(tape_id, folder, dirs_only=True):
            child = QTreeWidgetItem([e.name])
            child.setIcon(0, self.dir_icon)
            child.setData(0, ROLE_KEY, (tape_id, e.path))
            self._add_placeholder(child, tape_id, e.path)
            item.addChild(child)
        item.setData(0, ROLE_LOADED, True)

    # ------------------------------------------------------------ navigation

    def navigate(self, tape_id: int | None, folder: str = "", select_name: str | None = None):
        self.tape_id, self.folder = tape_id, folder.strip("/")
        self._sync_tree()
        if self.search.text().strip():
            self._syncing = True
            self.search.clear()          # leaving search mode
            self._syncing = False
        self.refresh_listing(select_name=select_name)

    def go_up(self):
        if self.tape_id is not None and self.folder:
            child = self.folder.rsplit("/", 1)[-1]
            self.navigate(self.tape_id, self.folder.rsplit("/", 1)[0] if "/" in self.folder else "",
                          select_name=child)

    def _tree_moved(self, item, _prev):
        if item is None or self._syncing:
            return
        tape_id, folder = item.data(0, ROLE_KEY)
        self.navigate(tape_id, folder)

    def _sync_tree(self):
        """Select the tree item for the current location, expanding as needed."""
        self._syncing = True
        try:
            item = next((self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())
                         if self.tree.topLevelItem(i).data(0, ROLE_KEY)[0] == self.tape_id), None)
            if item is None:
                return
            if self.folder:
                parts = self.folder.split("/")
                for i in range(len(parts)):
                    want = "/".join(parts[:i + 1])
                    self._load_children(item)
                    item.setExpanded(True)
                    nxt = next((item.child(j) for j in range(item.childCount())
                                if item.child(j).data(0, ROLE_KEY) and
                                item.child(j).data(0, ROLE_KEY)[1] == want), None)
                    if nxt is None:
                        break
                    item = nxt
            self.tree.setCurrentItem(item)
            self.tree.scrollToItem(item)
        finally:
            self._syncing = False

    # ------------------------------------------------------------ listing

    def refresh_listing(self, *_, select_name: str | None = None):
        if self._syncing:
            return
        text = self.search.text().strip()
        tape = self.tapes.get(self.tape_id)
        searching = bool(text)

        self.btn_csv.setEnabled(searching)
        self.btn_edit.setEnabled(tape is not None)
        self.btn_remove.setEnabled(tape is not None)
        self.btn_up.setEnabled(bool(not searching and tape and self.folder))

        if searching:
            only = self.tape_id if (self.this_tape_only.isChecked() and tape) else None
            rows = self.ctx.catalog.search(text, tape_id=only)
            self.model.set_rows(rows, search_mode=True)
            where = f"on {tape.display_name}" if only else "on all tapes"
            self.path_label.setText(f"<b>Search</b> “{text}” {where}")
            self.info.hide()
            more = " (showing the first 2,000)" if len(rows) >= 2000 else ""
            self.status.setText(f"{len(rows):,} results{more} · double-click to open its folder")
        elif tape is None:
            self.model.set_rows([], search_mode=False)
            self.path_label.setText("")
            self.info.setText("No tapes in the catalog yet. Mount an LTFS tape on the Browse tab "
                              "and click “Add to catalog”.")
            self.info.show()
            self.status.setText("")
        else:
            rows = self.ctx.catalog.list_dir(tape.id, self.folder)
            self.model.set_rows(rows, search_mode=False)
            crumbs = [f"<b>{tape.display_name}</b>"] + (self.folder.split("/") if self.folder else [])
            self.path_label.setText("  ›  ".join(crumbs))
            notes = f"<br>Notes: {tape.notes}" if tape.notes else ""
            self.info.setText(
                f"Barcode {tape.barcode or '—'} · serial {tape.serial or '—'} · "
                f"LTFS volume {tape.volume_name or '—'} · {tape.file_count:,} files, "
                f"{fmt_bytes(tape.total_bytes)} · indexed {_date(tape.indexed_at) or '—'}{notes}")
            self.info.show()
            n_dirs = sum(r.is_dir for r in rows)
            size = sum(r.size for r in rows)
            n_files = len(rows) - n_dirs
            self.status.setText(f"{_plural(n_dirs, 'folder')}, {_plural(n_files, 'file')} · {fmt_bytes(size)}")

        self._size_columns()
        if select_name:
            for i, r in enumerate(self.model.rows):
                if r.path.rsplit("/", 1)[-1] == select_name:
                    self.view.selectRow(i)
                    self.view.scrollTo(self.model.index(i, 0))
                    break

    def _size_columns(self):
        h = self.view.horizontalHeader()
        h.setSectionResizeMode(0, QHeaderView.Stretch)
        for c in range(1, self.model.columnCount()):
            h.setSectionResizeMode(c, QHeaderView.ResizeToContents)

    def _row(self, index) -> Entry | FileHit | None:
        return self.model.rows[index.row()] if index.isValid() else None

    def _selected(self) -> list:
        return [self.model.rows[i.row()] for i in self.view.selectionModel().selectedRows()]

    def _activated(self, index):
        r = self._row(index)
        if r is None:
            return
        if isinstance(r, FileHit):     # search result: open its folder, highlight it
            parent = r.path.rsplit("/", 1)[0] if "/" in r.path else ""
            self.navigate(r.tape_id, parent, select_name=r.path.rsplit("/", 1)[-1])
        elif r.is_dir:
            self.navigate(self.tape_id, r.path)

    # ------------------------------------------------------------ menus

    def _listing_menu(self, pos):
        rows = self._selected()
        if not rows:
            return
        menu = QMenu(self)
        first = rows[0]
        if len(rows) == 1 and (first.is_dir or isinstance(first, FileHit)):
            menu.addAction("Open folder" if first.is_dir and not isinstance(first, FileHit)
                           else "Open containing folder",
                           lambda: self._activated(self.view.currentIndex()))
        menu.addAction("Copy from tape…", lambda: self.restore(rows))
        menu.addSeparator()
        menu.addAction("Copy path" if len(rows) == 1 else "Copy paths",
                       lambda: QGuiApplication.clipboard().setText(
                           "\n".join("/" + r.path for r in rows)))
        menu.exec(self.view.viewport().mapToGlobal(pos))

    def _tree_menu(self, pos):
        item = self.tree.itemAt(pos)
        if item is None:
            return
        tape_id, folder = item.data(0, ROLE_KEY)
        menu = QMenu(self)
        if folder:
            menu.addAction("Copy this folder from tape…",
                           lambda: self.restore([Entry(folder, 0, 0, True, 0)], tape_id))
        else:
            self.navigate(tape_id, "")
            menu.addAction("Edit tape…", self.edit_tape)
            menu.addAction("Remove from catalog", self.delete_tape)
        menu.exec(self.tree.viewport().mapToGlobal(pos))

    # ------------------------------------------------------------ actions

    def restore(self, rows: list, tape_id: int | None = None):
        """Copy items off the tape if it's the one mounted; else say which tape to insert."""
        ids = {r.tape_id for r in rows if isinstance(r, FileHit)} or {tape_id or self.tape_id}
        if len(ids) != 1:
            QMessageBox.information(self, "Copy from tape",
                                    "Those items are on different tapes; copy them one tape at a time.")
            return
        tape = self.tapes.get(ids.pop())
        if tape is None:
            return
        self.ctx.restore_from_catalog(tape, [r.path for r in rows])

    def edit_tape(self):
        tape = self.tapes.get(self.tape_id)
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
        tape = self.tapes.get(self.tape_id)
        if not tape:
            return
        text = (f"Remove {tape.display_name} and its file list from the catalog?\n"
                "(Nothing on the tape itself is touched.)")
        n = self.ctx.catalog.backup_file_count(tape.id)
        if n:
            text += (f"\n\nBackup jobs wrote {n:,} files to this tape. Once it's removed, the next run of "
                     "those jobs copies them again (to whichever tape is mounted). Do this if the tape "
                     "was lost, reused or reformatted.")
        if QMessageBox.question(self, "Remove tape", text) == QMessageBox.Yes:
            self.ctx.catalog.delete_tape(tape.id)
            self.tape_id, self.folder = None, ""
            self.reload()

    def export_csv(self):
        rows = self.model.rows
        if not rows or not self.model.search_mode:
            return
        path, _ = QFileDialog.getSaveFileName(self, "Export results", "tape-search.csv", "CSV (*.csv)")
        if path:
            with open(path, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["tape", "path", "size_bytes", "modified", "is_dir"])
                for h in rows:
                    w.writerow([h.tape, h.path, h.size, _date(h.mtime), int(h.is_dir)])

    # ------------------------------------------------------------ catalog file

    def backup_catalog(self):
        stamp = dt.datetime.now().strftime("%Y-%m-%d")
        start = os.path.join(os.path.expanduser("~"), f"tape-catalog-{stamp}.db")
        path, _ = QFileDialog.getSaveFileName(self, "Back up catalog", start,
                                              "Tape catalog (*.db);;All files (*)")
        if not path:
            return
        try:
            out = self.ctx.catalog.backup_to(path)
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "Back up catalog", f"Backup failed: {e}")
            return
        self.ctx.log(f"Catalog backed up to {out}")
        QMessageBox.information(self, "Back up catalog",
                                f"Saved {_plural(len(self.tapes), 'tape')} to:\n{out}\n\n"
                                "Keep a copy somewhere other than this PC (cloud drive, USB stick).")

    def restore_catalog(self):
        cat = self.ctx.catalog
        start = str(cat.backup_dir) if cat.backup_dir.exists() else os.path.expanduser("~")
        path, _ = QFileDialog.getOpenFileName(self, "Restore catalog from backup", start,
                                              "Tape catalog (*.db);;All files (*)")
        if not path:
            return
        try:
            n = cat.check_backup(path)
        except ValueError as e:
            QMessageBox.warning(self, "Restore catalog", str(e))
            return
        if QMessageBox.question(
                self, "Restore catalog",
                f"Replace the current catalog ({len(self.tapes)} tapes) with this backup ({n} tapes)?\n\n"
                "The current catalog is saved to the automatic backups folder first, "
                "so this can be undone.") != QMessageBox.Yes:
            return
        try:
            cat.restore_from(path)
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "Restore catalog", f"Restore failed: {e}")
            return
        self.ctx.log(f"Catalog restored from {path}")
        self.tape_id, self.folder = None, ""
        self.reload()

    def open_backups(self):
        d = self.ctx.catalog.backup_dir
        d.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(d)  # noqa: S606
        else:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(d)))
