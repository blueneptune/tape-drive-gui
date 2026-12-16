from __future__ import annotations

import datetime as dt
import json
import os
import sys

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDockWidget,
                               QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
                               QMainWindow, QMessageBox, QPlainTextEdit, QPushButton, QSizePolicy, QSpinBox,
                               QTabWidget, QToolBar, QWidget)

from ..backend import DriveState, DriveStatus
from ..config import DEFAULT_LTFS_COMMANDS
from .backup_tab import BackupTab
from .browse_tab import BrowseTab
from .catalog_tab import CatalogTab
from .drive_tab import DriveTab
from .tasks import Task, TaskRunner


def is_admin() -> bool | None:
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001
        return None


class MainWindow(QMainWindow):
    def __init__(self, config, backend, ltfs, catalog, mock: bool = False):
        super().__init__()
        self.config, self.backend, self.ltfs, self.catalog = config, backend, ltfs, catalog
        self.runner = TaskRunner(self)
        self.last_status: DriveStatus | None = None
        self.last_cartridge = None   # sticky: survives LTFS taking the drive
        self.last_cartridge_time = None
        self._pause = 0

        self.setWindowTitle("Tape Drive Manager" + ("  [MOCK DRIVE]" if mock else ""))
        self.resize(1150, 760)

        # ---- log dock (create first: tabs log during construction)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(5000)
        dock = QDockWidget("Log", self)
        dock.setObjectName("log")
        dock.setWidget(self.log_view)
        self.addDockWidget(Qt.BottomDockWidgetArea, dock)

        # ---- toolbar
        tb = QToolBar("Main")
        tb.setMovable(False)
        self.addToolBar(tb)
        tb.addWidget(QLabel(" Drive: "))
        self.device_combo = QComboBox()
        self.device_combo.setEditable(True)
        self.device_combo.setMinimumWidth(140)
        self.device_combo.addItem(config["device"])
        self.device_combo.currentTextChanged.connect(self._device_changed)
        tb.addWidget(self.device_combo)
        b = QPushButton("Scan")
        b.setToolTip("Look for \\\\.\\Tape0 … Tape7")
        b.clicked.connect(self.scan_devices)
        tb.addWidget(b)
        tb.addSeparator()
        self.auto_refresh = QCheckBox("Auto-refresh")
        self.auto_refresh.setChecked(config["auto_refresh_seconds"] > 0)
        tb.addWidget(self.auto_refresh)
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        tb.addWidget(spacer)
        b = QPushButton("Settings…")
        b.clicked.connect(self.open_settings)
        tb.addWidget(b)

        # ---- tabs
        self.drive_tab = DriveTab(self)
        self.browse_tab = BrowseTab(self)
        self.catalog_tab = CatalogTab(self)
        self.backup_tab = BackupTab(self)
        self.tabs = QTabWidget()
        self.tabs.addTab(self.drive_tab, "Drive")
        self.tabs.addTab(self.browse_tab, "Browse (LTFS)")
        self.tabs.addTab(self.backup_tab, "Backup")
        self.tabs.addTab(self.catalog_tab, "Catalog")
        self.setCentralWidget(self.tabs)
        self.drive_tab.status_changed.connect(self._on_status)
        self.tabs.currentChanged.connect(self._tab_changed)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(max(3, int(config["auto_refresh_seconds"] or 10)) * 1000)

        admin = is_admin()
        if admin is False:
            self.statusBar().showMessage(
                "Not running as Administrator: drive health and cartridge details need admin rights.")
        self.log(f"Catalog: {catalog.path}")
        self.log(f"Settings: {config.path}")
        QTimer.singleShot(0, self.refresh_drive)

    # ------------------------------------------------------------ context API (used by tabs)

    @property
    def device(self) -> str:
        return self.device_combo.currentText().strip()

    def log(self, msg: str):
        ts = dt.datetime.now().strftime("%H:%M:%S")
        for line in str(msg).splitlines() or [""]:
            self.log_view.appendPlainText(f"{ts}  {line}")

    def pause_polling(self, on: bool):
        self._pause = max(0, self._pause + (1 if on else -1))

    def refresh_drive(self):
        self.drive_tab.refresh()

    def forget_cartridge(self):
        self.last_cartridge = None

    # ------------------------------------------------------------ internals

    def _tick(self):
        if self.auto_refresh.isChecked() and self._pause == 0:
            self.refresh_drive()
        if self.tabs.currentWidget() is self.browse_tab and not self.browse_tab.copy_task:
            self.browse_tab.refresh_mount()

    def _tab_changed(self, _):
        if self.tabs.currentWidget() is self.browse_tab:
            self.browse_tab.refresh_mount()
        elif self.tabs.currentWidget() is self.backup_tab:
            self.backup_tab.refresh()

    def _on_status(self, st: DriveStatus):
        self.last_status = st
        if st.cartridge and (st.cartridge.serial or st.cartridge.barcode):
            self.last_cartridge = st.cartridge
            self.last_cartridge_time = dt.datetime.now()
        elif st.state == DriveState.NO_MEDIA:
            self.last_cartridge = None
        crit = [a for a in st.alerts if a.severity.name == "CRITICAL"]
        if crit:
            self.statusBar().showMessage("Drive alert: " + ", ".join(a.name for a in crit))

    def _device_changed(self, text: str):
        if text.strip():
            self.config["device"] = text.strip()
            self.config.save()
            self.last_cartridge = None
            self.refresh_drive()

    def scan_devices(self):
        t = Task("scan", self.backend.list_devices)

        def done(devs):
            cur = self.device
            self.device_combo.blockSignals(True)
            self.device_combo.clear()
            self.device_combo.addItems(devs)
            self.device_combo.setCurrentText(cur if cur in devs else devs[0])
            self.device_combo.blockSignals(False)
            self.log("Found: " + ", ".join(devs))
            self._device_changed(self.device)
        t.done.connect(done)
        t.failed.connect(self.log)
        self.runner.start(t)

    # ------------------------------------------------------------ catalog → tape

    def mounted_tape_matches(self, tape) -> bool:
        """Is `tape` (a catalog record) the LTFS volume mounted right now?"""
        if not self.ltfs.is_mounted():
            return False
        c = self.last_cartridge
        if c and c.serial and tape.serial:
            return c.serial.upper() == tape.serial.upper()
        label = self.ltfs.volume_label()
        return bool(label and tape.volume_name and label == tape.volume_name)

    def restore_from_catalog(self, tape, rel_paths: list[str]):
        name = tape.display_name
        barcode = f" (barcode {tape.barcode})" if tape.barcode and tape.barcode != name else ""
        if not self.mounted_tape_matches(tape):
            QMessageBox.information(
                self, "Copy from tape",
                f"These files are on tape “{name}”{barcode}.\n\n"
                "Insert that tape, click Assign / Mount on the Browse tab, then try again.")
            return
        root = self.ltfs.root()
        sources = [os.path.join(root, *p.split("/")) for p in rel_paths]
        missing = [p for p, s in zip(rel_paths, sources) if not os.path.exists(s)]
        if missing:
            QMessageBox.warning(
                self, "Copy from tape",
                "Some items in the catalog aren't on the mounted tape (the catalog may be out of date; "
                "use Add to catalog to refresh it):\n\n" + "\n".join("/" + m for m in missing[:15]))
            sources = [s for s in sources if os.path.exists(s)]
            if not sources:
                return
        dest = QFileDialog.getExistingDirectory(self, "Copy from tape to…")
        if dest:
            self.tabs.setCurrentWidget(self.browse_tab)   # progress shows there
            self.browse_tab._start_copy("Restore", sources, dest)

    # ------------------------------------------------------------ catalog indexing

    def ask_tape_identity(self, title: str, intro: str = "") -> tuple[str, str, str] | None:
        """Ask for (serial, barcode, volume name) of the mounted tape, prefilled from the drive."""
        c = self.last_cartridge
        dlg = QDialog(self)
        dlg.setWindowTitle(title)
        form = QFormLayout(dlg)
        if intro:
            lbl = QLabel(intro)
            lbl.setWordWrap(True)
            form.addRow(lbl)
        serial = QLineEdit(c.serial if c else "")
        barcode = QLineEdit(c.barcode if c else "")
        volume = QLineEdit(self.ltfs.volume_label())
        if c:
            when = self.last_cartridge_time.strftime("%H:%M")
            note = (f"Cartridge details were read from the drive at {when}, before LTFS took it over. "
                    "Check they belong to the tape that is mounted now.")
        else:
            note = ("The cartridge serial is unknown, because LTFS holds the drive. Enter the barcode "
                    "from the label, or unassign, refresh the Drive tab, and assign again.")
        lbl = QLabel(note)
        lbl.setWordWrap(True)
        form.addRow(lbl)
        form.addRow("Cartridge serial:", serial)
        form.addRow("Barcode / label:", barcode)
        form.addRow("LTFS volume name:", volume)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        form.addRow(bb)
        while True:
            if not dlg.exec():
                return None
            ident = (serial.text().strip(), barcode.text().strip(), volume.text().strip())
            if any(ident):
                return ident
            QMessageBox.warning(self, title, "Enter at least one way to identify the tape.")

    def index_current_volume(self):
        if not self.ltfs.is_mounted():
            return
        ident = self.ask_tape_identity("Add tape to catalog")
        if ident:
            self.index_tape(*ident)

    def index_tape(self, serial: str, barcode: str, volume: str, then=None, key: str = ""):
        """Re-read the mounted LTFS volume's file list into the catalog."""
        c = self.last_cartridge
        cap = c.total_capacity_mib if c else 0
        root = self.ltfs.root()
        self.log(f"Indexing {root} …")
        t = Task("index", lambda task: self.catalog.index_volume(
            root, serial=serial, barcode=barcode, volume_name=volume, capacity_mib=cap, key=key,
            progress=lambda n, d: task.report((n, d)), cancelled=task.is_cancelled),
            with_task=True)
        t.progress.connect(lambda p: self.statusBar().showMessage(f"Indexing… {p[0]:,} files  {p[1]}"))
        t.done.connect(lambda n: (self.log(f"Indexed {n:,} files"),
                                  self.statusBar().showMessage(f"Indexed {n:,} files", 5000),
                                  self.catalog_tab.reload()))
        t.failed.connect(lambda m: (self.log(f"Index failed: {m}"), QMessageBox.warning(self, "Catalog", m)))
        if then:
            t.finished.connect(then)
        self.runner.start(t)

    def identify_mounted_tape(self, why: str):
        """Catalog record of the mounted tape, asking for its details if it's new. None if cancelled."""
        if not self.ltfs.is_mounted():
            return None
        for t in self.catalog.tapes():
            if self.mounted_tape_matches(t):
                return t
        ident = self.ask_tape_identity(
            "Which tape is this?",
            f"This tape isn't in the catalog yet. {why} Enter the barcode from the label so you can "
            "find it on the shelf later.")
        if not ident:
            return None
        c = self.last_cartridge
        tid = self.catalog.ensure_tape(serial=ident[0], barcode=ident[1], volume_name=ident[2],
                                       capacity_mib=c.total_capacity_mib if c else 0)
        return self.catalog.tape(tid)

    def tape_busy(self) -> str:
        """Why the tape can't take another job right now ("" if it can)."""
        if self.browse_tab.copy_task:
            return "A copy is running on the Browse tab."
        if self.backup_tab.task:
            return "A backup is running."
        return ""

    # ------------------------------------------------------------ settings

    def open_settings(self):
        dlg = SettingsDialog(self.config, self)
        if dlg.exec():
            self.config.save()
            self.timer.setInterval(max(3, int(self.config["auto_refresh_seconds"] or 10)) * 1000)
            self.browse_tab.refresh_mount()
            self.log("Settings saved")

    def closeEvent(self, ev):
        busy = self.tape_busy()
        if busy and QMessageBox.question(
                self, "Quit", f"{busy} Cancel it and quit?") != QMessageBox.Yes:
            ev.ignore()
            return
        for t in (self.browse_tab.copy_task, self.backup_tab.task):
            if t:
                t.cancel()
        self.runner.pool.waitForDone(10_000)
        ev.accept()


class SettingsDialog(QDialog):
    def __init__(self, config, parent=None):
        super().__init__(parent)
        self.config = config
        self.setWindowTitle("Settings")
        self.resize(640, 520)
        form = QFormLayout(self)

        self.ltfs_dir = QLineEdit(config["ltfs_dir"])
        browse = QPushButton("…")
        browse.setFixedWidth(30)
        browse.clicked.connect(self._pick_dir)
        row = QHBoxLayout()
        row.addWidget(self.ltfs_dir)
        row.addWidget(browse)
        form.addRow("LTFS tools folder:", row)

        self.letter = QLineEdit(config["ltfs_letter"])
        self.letter.setMaxLength(1)
        self.letter.setFixedWidth(40)
        form.addRow("LTFS drive letter:", self.letter)

        self.address = QLineEdit(config.data.get("ltfs_address", ""))
        self.address.setPlaceholderText("auto-detect with LtfsCmdDrives (e.g. 0.0.2.0)")
        form.addRow("LTFS drive address:", self.address)

        self.refresh = QSpinBox()
        self.refresh.setRange(3, 600)
        self.refresh.setSuffix(" s")
        self.refresh.setValue(int(config["auto_refresh_seconds"] or 10))
        form.addRow("Auto-refresh every:", self.refresh)

        self.buffer = QSpinBox()
        self.buffer.setRange(1, 256)
        self.buffer.setSuffix(" MiB")
        self.buffer.setValue(int(config["copy_buffer_mib"]))
        form.addRow("Copy buffer:", self.buffer)

        self.cmds = QPlainTextEdit(json.dumps(config["ltfs_commands"], indent=2))
        self.cmds.setStyleSheet("font-family: Consolas, monospace")
        hint = QLabel("LTFS command templates. Placeholders: {letter}, {address}, {device}, "
                      "{device_name}, {volume_name}. Run each tool with no arguments to see its exact syntax.")
        hint.setWordWrap(True)
        reset = QPushButton("Reset commands to defaults")
        reset.clicked.connect(lambda: self.cmds.setPlainText(json.dumps(DEFAULT_LTFS_COMMANDS, indent=2)))
        form.addRow(hint)
        form.addRow(self.cmds)
        form.addRow(reset)

        bb = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        bb.accepted.connect(self._save)
        bb.rejected.connect(self.reject)
        form.addRow(bb)

    def _pick_dir(self):
        d = QFileDialog.getExistingDirectory(self, "LTFS tools folder", self.ltfs_dir.text())
        if d:
            self.ltfs_dir.setText(d)

    def _save(self):
        try:
            cmds = json.loads(self.cmds.toPlainText())
            assert isinstance(cmds, dict) and all(
                isinstance(v, list) and all(isinstance(x, str) for x in v) for v in cmds.values())
        except (ValueError, AssertionError):
            QMessageBox.warning(self, "Settings", "LTFS commands must be a JSON object of string lists.")
            return
        self.config["ltfs_dir"] = self.ltfs_dir.text().strip()
        self.config["ltfs_letter"] = (self.letter.text().strip() or "L").upper()
        self.config["ltfs_address"] = self.address.text().strip()
        self.config["auto_refresh_seconds"] = self.refresh.value()
        self.config["copy_buffer_mib"] = self.buffer.value()
        self.config["ltfs_commands"] = cmds
        self.accept()
