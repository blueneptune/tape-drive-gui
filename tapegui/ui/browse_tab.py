from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path

from PySide6.QtCore import QDir, QModelIndex, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAbstractFileIconProvider, QDesktopServices
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QDialog, QDialogButtonBox, QFileDialog,
                               QFileSystemModel, QFormLayout, QHBoxLayout, QLineEdit, QHeaderView, QInputDialog, QLabel, QMenu,
                               QMessageBox, QProgressBar,
                               QPushButton, QStackedWidget, QTreeView, QVBoxLayout, QWidget)

from ..copier import copy_items, fmt_bytes, plan_copy
from .tasks import Task


INVALID_NAME_CHARS = set('<>:"/\\|?*')


def serial_from_barcode(barcode: str) -> str:
    """LTFS volume serial = the first 6 characters of the barcode (ABC123L6 -> ABC123)."""
    b = barcode.strip().upper()
    return b[:6] if re.fullmatch(r"[A-Z0-9]{6}", b[:6]) else ""


def format_serial_problem(serial: str) -> str | None:
    if serial and not re.fullmatch(r"[A-Z0-9]{6}", serial):
        return "The tape serial must be exactly 6 characters: capital letters A–Z and digits."
    return None


class FormatDialog(QDialog):
    def __init__(self, barcode: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Format tape as LTFS")
        form = QFormLayout(self)
        warn = QLabel("<b>This erases everything on the loaded tape.</b> The drive must be assigned "
                      "(Assign / Mount) with the tape loaded. Formatting takes a few minutes.")
        warn.setWordWrap(True)
        form.addRow(warn)
        self.serial = QLineEdit(serial_from_barcode(barcode))
        self.serial.setMaxLength(6)
        self.serial.setPlaceholderText("e.g. ABC123")
        self.serial.textEdited.connect(lambda t: self.serial.setText(t.upper()))
        hint = QLabel("Use the first 6 characters of the barcode label (ABC123L6 → ABC123), so the "
                      "tape is known by the same name everywhere." +
                      ("" if barcode else " Leave empty to let LTFS choose."))
        hint.setWordWrap(True)
        hint.setStyleSheet("color: gray")
        self.volume = QLineEdit()
        self.volume.setPlaceholderText("optional, e.g. Photos 2026")
        self.eject = QCheckBox("Eject the tape when formatting is done")
        form.addRow("Tape serial:", self.serial)
        form.addRow("", hint)
        form.addRow("Volume name:", self.volume)
        form.addRow("", self.eject)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("Format…")
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        form.addRow(bb)

    def _ok(self):
        problem = format_serial_problem(self.serial.text().strip())
        if problem:
            QMessageBox.warning(self, self.windowTitle(), problem)
            return
        self.accept()

    def values(self) -> dict:
        return {"tape_serial": self.serial.text().strip(), "volume_name": self.volume.text().strip(),
                "eject": "/E" if self.eject.isChecked() else ""}


def folder_name_problem(name: str) -> str | None:
    """Why `name` can't be a folder name on Windows/LTFS, or None if it's fine."""
    if not name:
        return "Enter a folder name."
    bad = sorted(set(c for c in name if c in INVALID_NAME_CHARS or ord(c) < 32))
    if bad:
        return "A folder name can't contain: " + " ".join(bad)
    if name != name.rstrip(" ."):
        return "A folder name can't end with a space or a dot."
    if name.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                                      *(f"LPT{i}" for i in range(1, 10))}:
        return f"“{name}” is a reserved name on Windows."
    return None


class TapeTree(QTreeView):
    """Tree that clears the selection on a click in empty space (= tape root)
    and accepts files dragged in from Explorer."""
    files_dropped = Signal(list, QModelIndex)

    def __init__(self):
        super().__init__()
        self.user_input = False   # True while handling the user's own clicks/keys
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QAbstractItemView.DropOnly)

    def _as_user(self, fn, *args):
        self.user_input = True
        try:
            fn(*args)
        finally:
            self.user_input = False

    def mousePressEvent(self, e):
        def press():
            if not self.indexAt(e.position().toPoint()).isValid():
                self.clearSelection()
                self.setCurrentIndex(QModelIndex())
            super(TapeTree, self).mousePressEvent(e)
        self._as_user(press)

    def mouseReleaseEvent(self, e):
        self._as_user(super().mouseReleaseEvent, e)

    def keyPressEvent(self, e):
        self._as_user(super().keyPressEvent, e)

    def _local_paths(self, e) -> list[str]:
        md = e.mimeData()
        return [u.toLocalFile() for u in md.urls() if u.isLocalFile()] if md.hasUrls() else []

    def dragEnterEvent(self, e):
        if self._local_paths(e):
            e.acceptProposedAction()
        else:
            e.ignore()

    def dragMoveEvent(self, e):
        if self._local_paths(e):
            e.acceptProposedAction()
        else:
            e.ignore()

    def dropEvent(self, e):
        paths = self._local_paths(e)
        if paths:
            e.acceptProposedAction()
            self.files_dropped.emit(paths, self.indexAt(e.position().toPoint()))


class BrowseTab(QWidget):
    def __init__(self, ctx):
        super().__init__()
        self.ctx = ctx
        self.copy_task: Task | None = None
        self.mounted_root: str | None = None
        self.target_dir: str | None = None      # where "copy to tape" goes; None = root
        self._pending_select: str | None = None

        # ---- LTFS bar
        self.ltfs_status = QLabel("LTFS: —")
        self.ltfs_status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.ltfs_buttons = {}
        bar = QHBoxLayout()
        bar.addWidget(self.ltfs_status, 1)
        for action, label, tip in [
            ("assign", "Assign / Mount", "Assign the drive to the LTFS drive letter (mounts a loaded LTFS tape)"),
            ("load", "Load", "Load the tape through LTFS"),
            ("eject", "Eject", "Unmount and eject through LTFS (flushes the index to tape)"),
            ("unassign", "Unassign", "Release the drive from LTFS so the Drive tab can use it"),
            ("format", "Format…", "Format the loaded tape as LTFS (erases it)"),
            ("check", "Check", "Check / recover the LTFS volume"),
            ("drives", "LTFS drives", "List drives as LTFS sees them"),
        ]:
            b = QPushButton(label)
            b.setToolTip(tip)
            b.clicked.connect(lambda _=False, a=action: self.ltfs_action(a))
            bar.addWidget(b)
            self.ltfs_buttons[action] = b

        # ---- file tree
        self.model = QFileSystemModel(self)
        # Generic icons only: the default provider may read file contents to
        # extract icons, which on tape means seeking all over the place.
        self._icons = QAbstractFileIconProvider()
        self.model.setIconProvider(self._icons)
        self.model.setOption(QFileSystemModel.Option.DontWatchForChanges, True)
        self.model.setOption(QFileSystemModel.Option.DontResolveSymlinks, True)
        self.model.setFilter(QDir.AllEntries | QDir.NoDotAndDotDot | QDir.Hidden | QDir.System)
        self.model.setReadOnly(True)

        self.tree = TapeTree()
        self.tree.setModel(self.model)
        self.tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.tree.setSortingEnabled(True)
        self.tree.sortByColumn(0, Qt.AscendingOrder)
        self.tree.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.tree.selectionModel().selectionChanged.connect(self._update_actions)
        self.tree.selectionModel().currentChanged.connect(self._current_changed)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._context_menu)
        self.tree.files_dropped.connect(self._dropped)
        self.model.directoryLoaded.connect(self._directory_loaded)

        # ---- destination bar: where "copy to tape" writes
        self.target_label = QLabel("")
        self.target_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.btn_up = QPushButton("Up")
        self.btn_root = QPushButton("Tape root")
        self.btn_mkdir = QPushButton("New folder…")
        self.btn_up.setToolTip("Make the parent folder the destination")
        self.btn_root.setToolTip("Make the top of the tape the destination")
        self.btn_mkdir.setToolTip("Create a folder inside the destination and make it the new destination")
        self.btn_up.clicked.connect(self.go_up)
        self.btn_root.clicked.connect(lambda: self.set_target(None))
        self.btn_mkdir.clicked.connect(self.make_folder)
        dest = QHBoxLayout()
        dest.addWidget(QLabel("<b>Copy to tape goes into:</b>"))
        dest.addWidget(self.target_label, 1)
        for b in (self.btn_up, self.btn_root, self.btn_mkdir):
            dest.addWidget(b)
        self.dest_box = QWidget()
        self.dest_box.setLayout(dest)
        self.dest_box.setContentsMargins(0, 0, 0, 0)

        self.placeholder = QLabel("No LTFS volume mounted.\n\n"
                                  "Insert an LTFS tape and click “Assign / Mount”.")
        self.placeholder.setAlignment(Qt.AlignCenter)
        self.placeholder.setStyleSheet("color: gray")
        self.stack = QStackedWidget()
        self.stack.addWidget(self.placeholder)
        self.stack.addWidget(self.tree)

        # ---- file actions
        self.btn_restore = QPushButton("Copy from tape…")
        self.btn_backup_files = QPushButton("Copy files to tape…")
        self.btn_backup_dir = QPushButton("Copy folder to tape…")
        self.btn_index = QPushButton("Add to catalog")
        self.btn_explorer = QPushButton("Open in Explorer")
        self.btn_restore.clicked.connect(self.copy_from_tape)
        self.btn_backup_files.clicked.connect(lambda: self.copy_to_tape(folder=False))
        self.btn_backup_dir.clicked.connect(lambda: self.copy_to_tape(folder=True))
        self.btn_index.clicked.connect(lambda: self.ctx.index_current_volume())
        self.btn_explorer.clicked.connect(self.open_explorer)
        actions = QHBoxLayout()
        for b in (self.btn_restore, self.btn_backup_files, self.btn_backup_dir):
            actions.addWidget(b)
        hint = QLabel("Tip: drag files from Explorer onto a folder, or right-click for more")
        hint.setStyleSheet("color: gray")
        actions.addWidget(hint)
        actions.addStretch(1)
        actions.addWidget(self.btn_index)
        actions.addWidget(self.btn_explorer)

        # ---- copy progress
        self.progress = QProgressBar()
        self.progress_label = QLabel("")
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.clicked.connect(lambda: self.copy_task and self.copy_task.cancel())
        prog = QHBoxLayout()
        prog.addWidget(self.progress, 2)
        prog.addWidget(self.progress_label, 3)
        prog.addWidget(self.btn_cancel)
        self.progress_box = QWidget()
        self.progress_box.setLayout(prog)
        self.progress_box.hide()

        lay = QVBoxLayout(self)
        lay.addLayout(bar)
        lay.addWidget(self.dest_box)
        lay.addWidget(self.stack, 1)
        lay.addLayout(actions)
        lay.addWidget(self.progress_box)

        self.ltfs_running = False
        self.refresh_mount()

    # ------------------------------------------------------------ mount state

    def refresh_mount(self, reload: bool = False):
        ltfs = self.ctx.ltfs
        if reload and self.mounted_root is not None:
            self.model.setRootPath("")
            self.mounted_root = None
        if ltfs.is_mounted():
            root = ltfs.root()
            label = ltfs.volume_label()
            usage = ltfs.usage()
            text = f"LTFS: mounted at {root}"
            if label:
                text += f"  “{label}”"
            if usage:
                text += f"  ·  {fmt_bytes(usage[1])} free of {fmt_bytes(usage[0])}"
            self.ltfs_status.setText(text)
            if self.mounted_root != root:
                self.mounted_root = root
                self.tree.setRootIndex(self.model.setRootPath(root))
                self.tree.setColumnWidth(0, 400)
                if self.target_dir and not os.path.isdir(self.target_dir):
                    self.target_dir = None
                if self.target_dir:
                    self._pending_select = self.target_dir
                    self._try_select_pending()
            self.stack.setCurrentWidget(self.tree)
            self.dest_box.show()
        else:
            self.ltfs_status.setText(f"LTFS: not mounted (drive letter {ltfs.letter}:)")
            if self.mounted_root is not None:
                self.mounted_root = None
                self.model.setRootPath("")
            self.target_dir = None
            self.stack.setCurrentWidget(self.placeholder)
            self.dest_box.hide()
        self._show_target()
        self._update_actions()

    def _update_actions(self):
        mounted = self.mounted_root is not None
        copying = self.copy_task is not None or bool(getattr(self.ctx, "backup_tab", None)
                                                         and self.ctx.backup_tab.task)
        has_sel = bool(self.tree.selectionModel().selectedRows(0))
        self.btn_restore.setEnabled(mounted and has_sel and not copying)
        for b in (self.btn_backup_files, self.btn_backup_dir, self.btn_mkdir, self.btn_root):
            b.setEnabled(mounted and not copying)
        self.btn_up.setEnabled(mounted and not copying and self.target_dir is not None)
        self.btn_index.setEnabled(mounted and not copying)
        self.btn_explorer.setEnabled(mounted)
        for b in self.ltfs_buttons.values():
            b.setEnabled(not self.ltfs_running and not copying)

    # ------------------------------------------------------------ LTFS commands

    def ltfs_action(self, action: str):
        values = {}
        if action == "format":
            c = self.ctx.last_cartridge
            dlg = FormatDialog(c.barcode if c else "", self)
            if not dlg.exec():
                return
            values.update(dlg.values())
            argv = self.ctx.ltfs.build(action, **values)
            mounted = self.ctx.ltfs.is_mounted()
            label = self.ctx.ltfs.volume_label() if mounted else ""
            extra = (f"\n\nThe tape mounted now{f' (“{label}”)' if label else ''} already holds an LTFS "
                     "volume. Its files will be gone.") if mounted else ""
            if QMessageBox.warning(
                    self, "Format LTFS",
                    f"This ERASES the loaded tape and formats it as LTFS.{extra}\n\n"
                    f"Command:\n{subprocess.list2cmdline(argv)}\n\nContinue?",
                    QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) != QMessageBox.Yes:
                return
        if action == "eject" and self.copy_task:
            return

        self.ltfs_running = True
        self.ctx.pause_polling(True)
        self._update_actions()
        st = self.ctx.last_status
        if st and st.drive and st.drive.serial:
            values["drive_serial"] = st.drive.serial   # picks the right drive if several
        t = Task(action, lambda task: self.ctx.ltfs.run(action, on_start=task.report, **values),
                 with_task=True)
        started = time.monotonic()

        def tick():
            s = int(time.monotonic() - started)
            hint = "  (mounting or formatting a tape can take a few minutes)" if s > 20 else ""
            self.ltfs_status.setText(f"LTFS: running {action}… {s // 60}:{s % 60:02}{hint}")
        timer = QTimer(self)
        timer.timeout.connect(tick)
        timer.start(1000)
        tick()

        def on_start(argv):
            self.ctx.log("> " + subprocess.list2cmdline(argv))

        def done(res):
            if action == "eject":
                self.ctx.forget_cartridge()
            if res.output.strip():
                self.ctx.log(res.output.rstrip())
            if not res.ok:
                self.ctx.log(f"{action} exited with code {res.returncode}")
                QMessageBox.warning(self, "LTFS", f"{action} failed (exit code {res.returncode}).\n\n"
                                    f"{res.output.strip()[-1500:]}")

        def failed(msg):
            self.ctx.log(msg)
            QMessageBox.warning(self, "LTFS", msg)

        def finished():
            timer.stop()
            timer.deleteLater()
            self.ltfs_running = False
            self.ctx.pause_polling(False)
            self.refresh_mount()
            self.ctx.refresh_drive()

        t.progress.connect(on_start)
        t.done.connect(done)
        t.failed.connect(failed)
        t.finished.connect(finished)
        self.ctx.runner.start(t)

    # ------------------------------------------------------------ file ops

    def _selected_paths(self) -> list[str]:
        return [self.model.filePath(i) for i in self.tree.selectionModel().selectedRows(0)]

    def _current_dir(self) -> str:
        """The destination for copies to tape and new folders."""
        return self.target_dir or self.mounted_root

    # ------------------------------------------------------------ destination

    def _dir_for_index(self, idx) -> str | None:
        if not idx.isValid():
            return None
        p = self.model.filePath(idx)
        return p if self.model.isDir(idx) else os.path.dirname(p)

    def _current_changed(self, idx, _prev):
        # Clicking a folder makes it the destination; clicking a file, its folder.
        if not self.tree.user_input:
            return   # moved by the model (rows removed/reloaded), not by the user
        self._pending_select = None      # the user's own choice wins
        if idx.isValid():
            self.set_target(self._dir_for_index(idx), select=False)
        elif not self.tree.selectionModel().hasSelection():
            self.set_target(None, select=False)

    def set_target(self, path: str | None, select: bool = True):
        if path and self.mounted_root and os.path.normcase(os.path.normpath(path)) == \
                os.path.normcase(os.path.normpath(self.mounted_root)):
            path = None
        self.target_dir = path
        self._show_target()
        self._update_actions()
        if select:
            if path:
                self._pending_select = path
                self._try_select_pending()
            else:
                self.tree.clearSelection()
                self.tree.setCurrentIndex(QModelIndex())

    def _show_target(self):
        if not self.mounted_root:
            self.target_label.setText("")
            return
        root = self.mounted_root.rstrip("/\\")
        if self.target_dir:
            rel = os.path.relpath(self.target_dir, self.mounted_root).replace("\\", "/")
            self.target_label.setText(root + " / " + " / ".join(rel.split("/")))
        else:
            self.target_label.setText(root + "  (top of the tape)")

    def _try_select_pending(self):
        # The pending path stays set until its parent folder's listing has
        # loaded (see _directory_loaded): a scan that started before the folder
        # existed can still arrive and drop the row we just highlighted.
        path = self._pending_select
        if path:
            idx = self.model.index(path)
            if idx.isValid():
                self._select_index(idx)

    def _directory_loaded(self, loaded: str):
        path = self._pending_select
        if not path:
            return
        norm = lambda p: os.path.normcase(os.path.normpath(p))  # noqa: E731
        self._try_select_pending()
        if norm(loaded) == norm(os.path.dirname(os.path.normpath(path))) and \
                self.tree.currentIndex().isValid():
            self._pending_select = None

    def _select_index(self, idx):
        """Highlight idx in the tree without re-triggering destination changes."""
        parent = idx.parent()
        while parent.isValid() and parent != self.tree.rootIndex():
            self.tree.expand(parent)
            parent = parent.parent()
        sm = self.tree.selectionModel()
        sm.blockSignals(True)
        self.tree.setCurrentIndex(idx)
        sm.blockSignals(False)
        self.tree.viewport().update()
        self.tree.scrollTo(idx)

    def go_up(self):
        if self.target_dir:
            self.set_target(os.path.dirname(os.path.normpath(self.target_dir)))

    def _context_menu(self, pos):
        if not self.mounted_root or self.copy_task:
            return
        idx = self.tree.indexAt(pos)
        folder = self._dir_for_index(idx) if idx.isValid() else None
        if idx.isValid():
            self.set_target(folder, select=False)
        else:
            self.set_target(None)
        where = os.path.basename(os.path.normpath(folder)) if folder else "tape root"
        menu = QMenu(self)
        menu.addAction(f"New folder in “{where}”…", self.make_folder)
        menu.addAction(f"Copy files into “{where}”…", lambda: self.copy_to_tape(folder=False))
        menu.addAction(f"Copy a folder into “{where}”…", lambda: self.copy_to_tape(folder=True))
        if self._selected_paths():
            menu.addSeparator()
            menu.addAction("Copy selected from tape…", self.copy_from_tape)
        menu.exec(self.tree.viewport().mapToGlobal(pos))

    def _dropped(self, paths: list[str], idx):
        if not self.mounted_root or self.copy_task:
            return
        root = os.path.normcase(os.path.abspath(self.mounted_root))
        if any(os.path.normcase(os.path.abspath(p)).startswith(root) for p in paths):
            QMessageBox.information(self, "Copy to tape", "Those files are already on the tape.")
            return
        target = self._dir_for_index(idx) if idx.isValid() else None
        self.set_target(target)
        self._start_copy("Backup", paths, self._current_dir(), to_tape=True)

    def copy_from_tape(self):
        sources = self._selected_paths()
        if not sources:
            return
        dest = QFileDialog.getExistingDirectory(self, "Copy from tape to…")
        if dest:
            self._start_copy("Restore", sources, dest)

    def copy_to_tape(self, folder: bool):
        target = self._current_dir()
        if folder:
            d = QFileDialog.getExistingDirectory(self, "Folder to copy to tape")
            sources = [d] if d else []
        else:
            sources, _ = QFileDialog.getOpenFileNames(self, "Files to copy to tape")
        if not sources:
            return
        self._start_copy("Backup", sources, target, to_tape=True)

    def _start_copy(self, verb: str, sources: list[str], dest: str, to_tape: bool = False):
        busy = self.ctx.tape_busy()
        if busy:
            QMessageBox.information(self, verb, busy + " Wait for it to finish.")
            return
        items, dirs = plan_copy(sources, dest)
        total = sum(i.size for i in items)
        if to_tape:
            usage = self.ctx.ltfs.usage()
            if usage and total > usage[1]:
                QMessageBox.critical(self, verb, f"Not enough space on tape: need {fmt_bytes(total)}, "
                                     f"{fmt_bytes(usage[1])} free.")
                return
            rel = os.path.relpath(dest, self.mounted_root)
            if QMessageBox.question(
                    self, verb, f"Copy {len(items)} files ({fmt_bytes(total)}) to tape folder "
                    f"“{'/' if rel == '.' else rel}”?") != QMessageBox.Yes:
                return

        self.ctx.log(f"{verb}: {len(items)} files, {fmt_bytes(total)} → {dest}")
        self.progress.setRange(0, 1000)
        self.progress.setValue(0)
        self.progress_label.setText("Starting…")
        self.progress_box.show()
        self.ctx.pause_polling(True)

        buf = int(self.ctx.config["copy_buffer_mib"]) << 20
        t = Task(verb, lambda task: copy_items(items, dirs, buffer_bytes=buf,
                                               progress=task.report,
                                               cancelled=task.is_cancelled),
                 with_task=True)
        self.copy_task = t
        self._update_actions()

        def on_progress(p):
            if p.total_bytes:
                self.progress.setValue(int(1000 * p.done_bytes / p.total_bytes))
            eta = ""
            if p.bytes_per_sec > 0:
                s = int((p.total_bytes - p.done_bytes) / p.bytes_per_sec)
                eta = f" · {s // 3600}:{s // 60 % 60:02}:{s % 60:02} left"
            self.progress_label.setText(
                f"{p.files_done}/{p.files_total} files · {fmt_bytes(p.done_bytes)} of "
                f"{fmt_bytes(p.total_bytes)} · {fmt_bytes(p.bytes_per_sec)}/s{eta}\n"
                f"{Path(p.current).name}")

        def done(res):
            msg = (f"{verb} finished: {res.copied} copied, {res.skipped} unchanged/skipped, "
                   f"{len(res.errors)} errors")
            self.ctx.log(msg)
            for e in res.errors:
                self.ctx.log("  " + e)
            if res.errors:
                QMessageBox.warning(self, verb, msg + "\n\n" + "\n".join(res.errors[:20]))

        def failed(m):
            self.ctx.log(f"{verb}: {m}")
            if "cancel" not in m.lower():
                QMessageBox.warning(self, verb, m)

        def finished():
            self.copy_task = None
            self.progress_box.hide()
            self.ctx.pause_polling(False)
            self.refresh_mount(reload=to_tape)

        t.progress.connect(on_progress)
        t.done.connect(done)
        t.failed.connect(failed)
        t.finished.connect(finished)
        self.ctx.runner.start(t)

    def make_folder(self):
        base = self._current_dir()
        rel = os.path.relpath(base, self.mounted_root)
        where = "the top of the tape" if rel == "." else f"“{rel}”"
        name, ok = QInputDialog.getText(self, "New folder", f"New folder in {where}:")
        if not ok:
            return
        name = name.strip()
        problem = folder_name_problem(name)
        if problem:
            QMessageBox.warning(self, "New folder", problem)
            return
        path = os.path.join(base, name)
        if os.path.exists(path):
            QMessageBox.information(self, "New folder", f"“{name}” already exists; it is now the destination.")
            self.set_target(path)
            return
        try:
            os.mkdir(path)
        except OSError as e:
            QMessageBox.warning(self, "New folder", str(e))
            return
        self.ctx.log(f"Created folder {path}")
        # Reload rather than QFileSystemModel.mkdir(): a directory scan still in
        # flight can drop a node inserted that way, making the folder vanish.
        self.target_dir = path
        self.refresh_mount(reload=True)

    def open_explorer(self):
        path = self._current_dir()
        if sys.platform == "win32":
            os.startfile(path)  # noqa: S606
        else:
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))
