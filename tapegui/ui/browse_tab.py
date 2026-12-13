from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from PySide6.QtCore import QDir, Qt, QTimer, QUrl
from PySide6.QtGui import QAbstractFileIconProvider, QDesktopServices
from PySide6.QtWidgets import (QAbstractItemView,
                               QFileDialog, QFileSystemModel, QHBoxLayout, QHeaderView,
                               QInputDialog, QLabel, QMessageBox, QProgressBar,
                               QPushButton, QStackedWidget, QTreeView, QVBoxLayout, QWidget)

from ..copier import copy_items, fmt_bytes, plan_copy
from .tasks import Task


class BrowseTab(QWidget):
    def __init__(self, ctx):
        super().__init__()
        self.ctx = ctx
        self.copy_task: Task | None = None
        self.mounted_root: str | None = None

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

        self.tree = QTreeView()
        self.tree.setModel(self.model)
        self.tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.tree.setSortingEnabled(True)
        self.tree.sortByColumn(0, Qt.AscendingOrder)
        self.tree.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.tree.selectionModel().selectionChanged.connect(self._update_actions)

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
        self.btn_mkdir = QPushButton("New folder")
        self.btn_index = QPushButton("Add to catalog")
        self.btn_explorer = QPushButton("Open in Explorer")
        self.btn_restore.clicked.connect(self.copy_from_tape)
        self.btn_backup_files.clicked.connect(lambda: self.copy_to_tape(folder=False))
        self.btn_backup_dir.clicked.connect(lambda: self.copy_to_tape(folder=True))
        self.btn_mkdir.clicked.connect(self.make_folder)
        self.btn_index.clicked.connect(lambda: self.ctx.index_current_volume())
        self.btn_explorer.clicked.connect(self.open_explorer)
        actions = QHBoxLayout()
        for b in (self.btn_restore, self.btn_backup_files, self.btn_backup_dir, self.btn_mkdir):
            actions.addWidget(b)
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
            self.stack.setCurrentWidget(self.tree)
        else:
            self.ltfs_status.setText(f"LTFS: not mounted (drive letter {ltfs.letter}:)")
            if self.mounted_root is not None:
                self.mounted_root = None
                self.model.setRootPath("")
            self.stack.setCurrentWidget(self.placeholder)
        self._update_actions()

    def _update_actions(self):
        mounted = self.mounted_root is not None
        copying = self.copy_task is not None
        has_sel = bool(self.tree.selectionModel().selectedRows(0))
        self.btn_restore.setEnabled(mounted and has_sel and not copying)
        for b in (self.btn_backup_files, self.btn_backup_dir, self.btn_mkdir):
            b.setEnabled(mounted and not copying)
        self.btn_index.setEnabled(mounted and not copying)
        self.btn_explorer.setEnabled(mounted)
        for b in self.ltfs_buttons.values():
            b.setEnabled(not self.ltfs_running and not copying)

    # ------------------------------------------------------------ LTFS commands

    def ltfs_action(self, action: str):
        values = {}
        if action == "format":
            name, ok = QInputDialog.getText(self, "Format LTFS",
                                            "Volume name (optional):")
            if not ok:
                return
            values["volume_name"] = name.strip()
            argv = self.ctx.ltfs.build(action, **values)
            if QMessageBox.warning(
                    self, "Format LTFS",
                    "This ERASES the loaded tape and formats it as LTFS.\n\n"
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
        idx = self.tree.currentIndex()
        if idx.isValid():
            p = self.model.filePath(idx)
            return p if self.model.isDir(idx) else os.path.dirname(p)
        return self.mounted_root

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
        name, ok = QInputDialog.getText(self, "New folder", f"New folder in {base}:")
        if ok and name.strip():
            try:
                os.makedirs(os.path.join(base, name.strip()), exist_ok=False)
            except OSError as e:
                QMessageBox.warning(self, "New folder", str(e))
            self.refresh_mount(reload=True)

    def open_explorer(self):
        path = self._current_dir()
        if sys.platform == "win32":
            os.startfile(path)  # noqa: S606
        else:
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))
