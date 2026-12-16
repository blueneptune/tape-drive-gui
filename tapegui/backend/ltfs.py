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
from typing import Callable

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
        """Expand a command template. {address} shows as <auto> unless given;
        run() resolves it from LtfsCmdDrives."""
        template = self.config["ltfs_commands"].get(action)
        if not template:
            raise TapeError(f"No LTFS command configured for '{action}'")
        device = values.pop("device", self.config["device"])
        values.pop("drive_serial", None)
        m = re.search(r"(tape\d+)$", device, re.I)
        subs = {
            "letter": self.letter,
            "device": device,
            "device_name": m.group(1).upper() if m else device,
            "address": self.config.data.get("ltfs_address", "").strip() or "<auto>",
            "volume_name": "",
            "tape_serial": "",
            "eject": "",
            **{k: v for k, v in values.items() if v is not None},
        }
        argv = []
        for part in template:
            arg = part.format(**subs)
            # Leave out optional bits whose value came out empty: "{eject}" -> "", "/N:{x}" -> "/N:".
            if "{" in part and (arg == "" or re.fullmatch(r"[-/][A-Za-z]+:", arg)):
                continue
            argv.append(arg)
        exe = Path(argv[0])
        if not exe.is_absolute():
            argv[0] = str(Path(self.config["ltfs_dir"]) / exe)
        return argv

    # -------------------------------------------------------------- drive address

    def drives(self) -> list[LtfsDrive]:
        res = self._exec("drives", self.build("drives"))
        if not res.ok:
            raise TapeError(f"LtfsCmdDrives failed (exit code {res.returncode}):\n{res.output.strip()}")
        return parse_drives(res.output)

    def resolve_address(self, drive_serial: str = "") -> str:
        """The LTFS drive address (e.g. 0.0.2.0): from settings if set, otherwise
        from LtfsCmdDrives, matched by drive serial when several drives exist."""
        fixed = self.config.data.get("ltfs_address", "").strip()
        if fixed:
            return fixed
        found = self.drives()
        if not found:
            raise TapeError("LtfsCmdDrives lists no tape drives. Is the drive powered on, "
                            "and not in use by another program?")
        if drive_serial:
            for d in found:
                if d.serial.upper() == drive_serial.upper():
                    return d.address
        if len(found) == 1:
            return found[0].address
        raise TapeError("Several LTFS drives found; set the address in Settings:\n" +
                        "\n".join(f"  {d.address}  serial {d.serial}" for d in found))

    # -------------------------------------------------------------- running

    # Seconds before a stuck LTFS tool is given up on. Mounting or formatting
    # a tape takes minutes; a full check of a large volume can take hours.
    TIMEOUTS = {"drives": 60, "check": 4 * 3600}
    DEFAULT_TIMEOUT = 30 * 60

    def run(self, action: str, timeout: int | None = None,
            on_start: Callable[[list[str]], None] | None = None, **values) -> CommandResult:
        template = self.config["ltfs_commands"].get(action) or []
        if any("{address}" in part for part in template) and not values.get("address"):
            values["address"] = self.resolve_address(values.get("drive_serial", ""))
        argv = self.build(action, **values)
        if on_start:
            on_start(argv)
        if timeout is None:
            timeout = self.TIMEOUTS.get(action, self.DEFAULT_TIMEOUT)
        return self._exec(action, argv, timeout)

    def _exec(self, action: str, argv: list[str], timeout: int | None = None) -> CommandResult:
        if not Path(argv[0]).exists():
            raise TapeError(f"LTFS tool not found: {argv[0]}\n"
                            "Check the LTFS folder in Settings.")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            # stdin=DEVNULL: if a tool ever prompts (y/n), it gets EOF instead of hanging.
            p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                               stdin=subprocess.DEVNULL,
                               creationflags=flags, errors="replace")
        except subprocess.TimeoutExpired as e:
            raise TapeError(f"{Path(argv[0]).name} gave no result after {timeout // 60} minutes "
                            "and was stopped. Check the drive with “LTFS drives”.") from e
        return CommandResult(argv, p.returncode, (p.stdout or "") + (p.stderr or ""))


@dataclass
class LtfsDrive:
    address: str
    serial: str
    status: str
    assigned: str     # drive letter, or "" if unassigned


_DRIVE_LINE = re.compile(r"^\s*(?:([A-Za-z]):?\s+)?(\d+\.\d+\.\d+\.\d+)\s+(\S+)\s*(.*?)\s*$")


def parse_drives(output: str) -> list[LtfsDrive]:
    """Parse LtfsCmdDrives output:

    Assigned   Address      Serial                   Status
    ---------- ------------ ------------------------ --------------------
               0.0.2.0      10WT165426               RESET
    """
    out = []
    for line in output.splitlines():
        m = _DRIVE_LINE.match(line)
        if m:
            out.append(LtfsDrive(m.group(2), m.group(3), m.group(4),
                                 (m.group(1) or "").upper()))
    return out
