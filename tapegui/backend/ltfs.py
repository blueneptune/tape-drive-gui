"""Thin wrapper around the IBM LTFS command-line tools on Windows.

LTFS does the heavy lifting (it presents the tape as a drive letter); this app
drives the assign / load / eject / format tools and then browses the volume
with normal file APIs. Command lines come from the config so they can be
adjusted to whatever LTFS release is installed.
"""
from __future__ import annotations

import ctypes
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .base import TapeError


@dataclass
class CommandResult:
    argv: list[str]
    returncode: int
    output: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


class LtfsManager:
    def __init__(self, config):
        self.config = config

    # -------------------------------------------------------------- paths

    @property
    def letter(self) -> str:
        return self.config["ltfs_letter"].strip(":\\ ").upper()[:1] or "L"

    def root(self) -> str:
        return f"{self.letter}:\\"

    def is_mounted(self) -> bool:
        try:
            os.listdir(self.root())
            return True
        except OSError:
            return False

    def volume_label(self) -> str:
        if sys.platform != "win32":
            return ""
        buf = ctypes.create_unicode_buffer(261)
        ok = ctypes.windll.kernel32.GetVolumeInformationW(
            self.root(), buf, len(buf), None, None, None, None, 0)
        return buf.value if ok else ""

    def usage(self) -> tuple[int, int] | None:
        """(total_bytes, free_bytes) of the mounted volume."""
        try:
            import shutil
            u = shutil.disk_usage(self.root())
            return u.total, u.free
        except OSError:
            return None

    # -------------------------------------------------------------- commands

    def build(self, action: str, **values) -> list[str]:
        template = self.config["ltfs_commands"].get(action)
        if not template:
            raise TapeError(f"No LTFS command configured for '{action}'")
        device = values.pop("device", self.config["device"])
        m = re.search(r"(tape\d+)$", device, re.I)
        subs = {
            "letter": self.letter,
            "device": device,
            "device_name": m.group(1).upper() if m else device,
            "volume_name": "",
            **values,
        }
        argv = [part.format(**subs) for part in template]
        exe = Path(argv[0])
        if not exe.is_absolute():
            argv[0] = str(Path(self.config["ltfs_dir"]) / exe)
        # Drop options whose placeholder came out empty (e.g. "/N:").
        return [a for a in argv if not re.fullmatch(r"[-/][A-Za-z]+:?", a) or a in template]

    def run(self, action: str, timeout: int | None = None, **values) -> CommandResult:
        argv = self.build(action, **values)
        if not Path(argv[0]).exists():
            raise TapeError(f"LTFS tool not found: {argv[0]}\n"
                            "Check the LTFS folder in Settings.")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                               creationflags=flags, errors="replace")
        except subprocess.TimeoutExpired as e:
            raise TapeError(f"{Path(argv[0]).name} timed out") from e
        return CommandResult(argv, p.returncode, (p.stdout or "") + (p.stderr or ""))
