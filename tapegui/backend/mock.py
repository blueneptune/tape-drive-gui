"""Simulated drive + LTFS so the UI can be developed and tried without hardware."""
from __future__ import annotations

import os
import random
import tempfile
import threading
import time
from pathlib import Path

from .base import (AlertSeverity, CartridgeInfo, DriveInfo, DriveState,
                   DriveStatus, TapeAlert, TapeBackend, TapeError)
from .ltfs import CommandResult, LtfsManager


class MockWorld:
    """Shared state between the mock drive and mock LTFS."""

    def __init__(self):
        self.lock = threading.Lock()
        self.loaded = True
        self.ltfs_assigned = False
        self.serial = "1A2B3C4D5E"
        self.barcode = "ABC123L6"
        self.volume = "MOCKVOL"
        self.root = Path(tempfile.mkdtemp(prefix="tapegui-mock-"))
        self.capacity = 2_300_000 << 20
        self.preused = (2_300_000 - 1_512_345) << 20     # pretend the tape is partly full
        self._make_sample_tree()

    def used(self) -> int:
        return self.preused + sum(p.stat().st_size for p in self.root.rglob("*") if p.is_file())

    def insert_new_tape(self, serial: str, barcode: str, capacity: int):
        """Swap in a blank, already formatted tape (for trying multi-tape backups)."""
        self.root = Path(tempfile.mkdtemp(prefix="tapegui-mock-"))
        self.serial, self.barcode, self.capacity, self.preused = serial, barcode, capacity, 0
        self.volume = barcode

    def _make_sample_tree(self):
        rnd = random.Random(6)
        for folder in ["Photos/2019", "Photos/2020", "Projects/old-site", "Video"]:
            d = self.root / folder
            d.mkdir(parents=True, exist_ok=True)
            for i in range(rnd.randint(3, 8)):
                (d / f"file_{i:03}.bin").write_bytes(os.urandom(rnd.randint(1, 400) * 1024))
        (self.root / "README.txt").write_text("Mock LTFS volume\n")


class MockTapeBackend(TapeBackend):
    def __init__(self, world: MockWorld):
        self.w = world

    def list_devices(self):
        return [r"\\.\Tape0"]

    def status(self, device):
        with self.w.lock:
            if self.w.ltfs_assigned:
                return DriveStatus(device, DriveState.IN_USE, "Held by LTFS (mock)")
            st = DriveStatus(device, DriveState.READY,
                             drive=DriveInfo("IBM", "ULT3580-HH6", "J4D1", "10WT012345"))
            if not self.w.loaded:
                st.state = DriveState.NO_MEDIA
                return st
            st.cartridge = CartridgeInfo(
                serial=self.w.serial, barcode=self.w.barcode, manufacturer="FUJIFILM",
                manufacture_date="2021-03-14", medium_type="Data", user_label="",
                application="IBM LTFS 2.4.5", load_count=42, write_protected=False,
                partitions=2, capacity_mib=[35_000, 2_270_000], remaining_mib=[34_800, 1_512_345],
                lifetime_written_mib=9_812_000, lifetime_read_mib=4_100_000)
            st.alerts = [TapeAlert(21, "Clean periodic", AlertSeverity.WARNING)]
            st.position_block = 0
            return st

    def _busy(self, seconds, need_tape=True):
        with self.w.lock:
            if self.w.ltfs_assigned:
                raise TapeError("Drive is in use (unassign it in LTFS first)")
            if need_tape and not self.w.loaded:
                raise TapeError("No tape loaded")
        time.sleep(seconds)

    def load(self, device):
        self._busy(1.5, need_tape=False)
        self.w.loaded = True

    def eject(self, device):
        self._busy(1.5)
        self.w.loaded = False

    def rewind(self, device):
        self._busy(1.0)

    def erase(self, device, long=False):
        self._busy(5.0 if long else 1.0)


class MockLtfsManager(LtfsManager):
    def __init__(self, config, world: MockWorld):
        super().__init__(config)
        self.w = world

    def root(self):
        return str(self.w.root)

    def is_mounted(self):
        return self.w.ltfs_assigned and self.w.loaded

    def volume_label(self):
        return self.w.volume if self.is_mounted() else ""

    def usage(self):
        if not self.is_mounted():
            return None
        return self.w.capacity, max(0, self.w.capacity - self.w.used())

    def _exec(self, action, argv, timeout=None):
        time.sleep(0.5)
        out = f"(mock) {action} OK"
        if action == "assign":
            self.w.ltfs_assigned = True
        elif action == "unassign":
            self.w.ltfs_assigned = False
        elif action == "eject":
            self.w.loaded = False
        elif action == "load":
            self.w.loaded = True
        elif action == "drives":
            letter = self.letter if self.w.ltfs_assigned else ""
            out = ("Assigned   Address      Serial                   Status\n"
                   "---------- ------------ ------------------------ --------------------\n"
                   f"{letter:<10} 0.0.2.0      10WT012345               "
                   f"{'MOUNTED' if self.w.ltfs_assigned else 'RESET'}")
        return CommandResult(argv, 0, out)
