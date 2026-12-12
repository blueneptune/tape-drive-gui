from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (QFormLayout, QGroupBox, QHBoxLayout, QInputDialog, QLabel,
                               QListWidget, QListWidgetItem, QMessageBox, QProgressBar,
                               QPushButton, QVBoxLayout, QWidget)

from ..backend import AlertSeverity, DriveState, DriveStatus
from ..copier import fmt_bytes
from .tasks import Task

SEVERITY_COLORS = {
    AlertSeverity.CRITICAL: QColor("#d64545"),
    AlertSeverity.WARNING: QColor("#d9a400"),
    AlertSeverity.INFO: QColor("#4a90d9"),
}

STATE_COLORS = {
    DriveState.READY: "#2e9d57",
    DriveState.NO_MEDIA: "#888888",
    DriveState.IN_USE: "#4a90d9",
    DriveState.BUSY: "#d9a400",
    DriveState.NOT_READY: "#d9a400",
}


def _mib(n: int | None) -> str:
    return "—" if n is None else fmt_bytes(n * 1024 * 1024)


class DriveTab(QWidget):
    status_changed = Signal(object)   # DriveStatus

    def __init__(self, ctx):
        super().__init__()
        self.ctx = ctx
        self.busy = False
        self._refreshing = False

        # ---- header: state + actions
        self.state_label = QLabel("—")
        f = QFont()
        f.setPointSize(f.pointSize() + 4)
        f.setBold(True)
        self.state_label.setFont(f)
        self.state_detail = QLabel("")
        self.state_detail.setWordWrap(True)
        self.state_detail.setStyleSheet("color: gray")

        self.btn_refresh = QPushButton("Refresh")
        self.btn_load = QPushButton("Load")
        self.btn_eject = QPushButton("Eject")
        self.btn_rewind = QPushButton("Rewind")
        self.btn_erase = QPushButton("Erase…")
        self.btn_refresh.clicked.connect(self.refresh)
        self.btn_load.clicked.connect(lambda: self._op("Loading", self.ctx.backend.load))
        self.btn_eject.clicked.connect(lambda: self._op("Ejecting", self.ctx.backend.eject))
        self.btn_rewind.clicked.connect(lambda: self._op("Rewinding", self.ctx.backend.rewind))
        self.btn_erase.clicked.connect(self._erase)

        self.busy_bar = QProgressBar()
        self.busy_bar.setRange(0, 0)
        self.busy_bar.setMaximumHeight(8)
        self.busy_bar.setTextVisible(False)
        self.busy_bar.hide()

        head = QHBoxLayout()
        title = QVBoxLayout()
        title.addWidget(self.state_label)
        title.addWidget(self.state_detail)
        head.addLayout(title, 1)
        for b in (self.btn_refresh, self.btn_load, self.btn_eject, self.btn_rewind, self.btn_erase):
            head.addWidget(b)

        # ---- drive info
        self.drive_form = QFormLayout()
        self.f_drive = {k: QLabel("—") for k in ("Model", "Firmware", "Serial", "Device")}
        for k, w in self.f_drive.items():
            w.setTextInteractionFlags(Qt.TextSelectableByMouse)
            self.drive_form.addRow(k + ":", w)
        drive_box = QGroupBox("Drive")
        drive_box.setLayout(self.drive_form)

        # ---- cartridge info
        self.f_cart = {k: QLabel("—") for k in (
            "Barcode", "Cartridge serial", "Type", "Manufacturer", "Manufactured",
            "Written by", "Write protected", "Partitions", "Load count",
            "Lifetime written", "Lifetime read", "Position")}
        cart_form = QFormLayout()
        for k, w in self.f_cart.items():
            w.setTextInteractionFlags(Qt.TextSelectableByMouse)
            cart_form.addRow(k + ":", w)
        self.capacity_bar = QProgressBar()
        self.capacity_bar.setFormat("%p% used")
        self.capacity_label = QLabel("—")
        cart_form.addRow("Space:", self.capacity_label)
        cart_form.addRow("", self.capacity_bar)
        cart_box = QGroupBox("Cartridge")
        cart_box.setLayout(cart_form)

        # ---- health
        self.alerts = QListWidget()
        health_box = QGroupBox("Health (TapeAlert)")
        hl = QVBoxLayout(health_box)
        hl.addWidget(self.alerts)

        left = QVBoxLayout()
        left.addWidget(drive_box)
        left.addWidget(health_box, 1)
        body = QHBoxLayout()
        body.addLayout(left, 1)
        body.addWidget(cart_box, 1)

        lay = QVBoxLayout(self)
        lay.addLayout(head)
        lay.addWidget(self.busy_bar)
        lay.addLayout(body, 1)

        self._apply(None)

    # ------------------------------------------------------------ refresh

    def refresh(self):
        if self.busy or self._refreshing:
            return
        self._refreshing = True
        t = Task("status", self.ctx.backend.status, self.ctx.device)
        t.done.connect(self._apply)
        t.failed.connect(lambda m: self.ctx.log(f"Status failed: {m}"))
        t.finished.connect(lambda: setattr(self, "_refreshing", False))
        self.ctx.runner.start(t)

    def _apply(self, st: DriveStatus | None):
        if st is None:
            self.state_label.setText("—")
            self._set_buttons(None)
            return
        self.state_label.setText(st.state.value)
        self.state_label.setStyleSheet(f"color: {STATE_COLORS.get(st.state, '#d64545')}")
        self.state_detail.setText(st.message)

        d = st.drive
        self.f_drive["Model"].setText(f"{d.vendor} {d.product}" if d else "—")
        self.f_drive["Firmware"].setText(d.firmware if d else "—")
        self.f_drive["Serial"].setText(d.serial if d else "—")
        self.f_drive["Device"].setText(st.device)

        c = st.cartridge
        if c:
            yesno = {True: "Yes", False: "No", None: "—"}
            vals = {
                "Barcode": c.barcode or "—", "Cartridge serial": c.serial or "—",
                "Type": c.medium_type or "—", "Manufacturer": c.manufacturer or "—",
                "Manufactured": c.manufacture_date or "—", "Written by": c.application or "—",
                "Write protected": yesno[c.write_protected],
                "Partitions": str(c.partitions) if c.partitions else "—",
                "Load count": "—" if c.load_count is None else str(c.load_count),
                "Lifetime written": _mib(c.lifetime_written_mib),
                "Lifetime read": _mib(c.lifetime_read_mib),
                "Position": "—" if st.position_block is None else f"block {st.position_block}",
            }
            for k, v in vals.items():
                self.f_cart[k].setText(v)
            cap, rem = c.total_capacity_mib, c.total_remaining_mib
            if cap:
                self.capacity_bar.setRange(0, 1000)
                self.capacity_bar.setValue(int(1000 * (cap - rem) / cap))
                parts = ""
                if len(c.capacity_mib) > 1:
                    parts = "  (" + ", ".join(
                        f"p{i}: {_mib(r)} free of {_mib(t)}"
                        for i, (t, r) in enumerate(zip(c.capacity_mib, c.remaining_mib))) + ")"
                self.capacity_label.setText(f"{_mib(rem)} free of {_mib(cap)}{parts}")
            else:
                self.capacity_bar.setValue(0)
                self.capacity_label.setText("—")
        else:
            for w in self.f_cart.values():
                w.setText("—")
            self.capacity_bar.setValue(0)
            self.capacity_label.setText("—")

        self.alerts.clear()
        if st.alerts:
            for a in sorted(st.alerts, key=lambda a: list(AlertSeverity).index(a.severity), reverse=True):
                it = QListWidgetItem(f"[{a.severity.value}] {a.name}  (flag {a.flag})")
                it.setForeground(SEVERITY_COLORS[a.severity])
                self.alerts.addItem(it)
        elif st.drive is not None:
            self.alerts.addItem("No active alerts")
        else:
            self.alerts.addItem("Health data unavailable")

        self._set_buttons(st.state)
        self.status_changed.emit(st)

    def _set_buttons(self, state: DriveState | None):
        free = not self.busy
        has_tape = state == DriveState.READY
        self.btn_refresh.setEnabled(free)
        self.btn_load.setEnabled(free and state in (DriveState.NO_MEDIA, DriveState.NOT_READY))
        self.btn_eject.setEnabled(free and state in (DriveState.READY, DriveState.NOT_READY))
        self.btn_rewind.setEnabled(free and has_tape)
        self.btn_erase.setEnabled(free and has_tape)

    # ------------------------------------------------------------ operations

    def _op(self, verb: str, fn, *args):
        self.busy = True
        self.busy_bar.show()
        self.state_label.setText(verb + "…")
        self.state_label.setStyleSheet(f"color: {STATE_COLORS[DriveState.BUSY]}")
        self._set_buttons(DriveState.BUSY)
        self.ctx.log(f"{verb} {self.ctx.device}")
        t = Task(verb, fn, self.ctx.device, *args)
        t.done.connect(lambda _: self.ctx.log(f"{verb}: done"))
        t.failed.connect(lambda m: (self.ctx.log(f"{verb} failed: {m}"),
                                    QMessageBox.warning(self, verb, m)))

        def finished():
            self.busy = False
            self.busy_bar.hide()
            self.refresh()
        t.finished.connect(finished)
        self.ctx.runner.start(t)

    def _erase(self):
        st = self.ctx.last_status
        c = st.cartridge if st else None
        name = (c.barcode or c.serial) if c else "this tape"
        ltfs_note = ""
        if c and "LTFS" in (c.application or "").upper():
            ltfs_note = ("\n\nThis tape was written by LTFS. A short erase leaves the LTFS "
                         "partitions in place. To reuse the tape with LTFS, use Format in the "
                         "Browse tab instead.")
        choice = QMessageBox(self)
        choice.setIcon(QMessageBox.Warning)
        choice.setWindowTitle("Erase tape")
        choice.setText(f"Erase {name}? Everything on the tape will be lost.{ltfs_note}")
        quick = choice.addButton("Quick erase (seconds)", QMessageBox.DestructiveRole)
        full = choice.addButton("Full erase (several hours)", QMessageBox.DestructiveRole)
        choice.addButton(QMessageBox.Cancel)
        choice.exec()
        clicked = choice.clickedButton()
        if clicked not in (quick, full):
            return
        text, ok = QInputDialog.getText(self, "Confirm erase", "Type ERASE to confirm:")
        if not ok or text.strip() != "ERASE":
            return
        long = clicked is full
        self._op("Erasing (full)" if long else "Erasing", self.ctx.backend.erase, long)
