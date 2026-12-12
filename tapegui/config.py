"""User settings, stored as JSON in the per-user config directory."""
from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path

APP_NAME = "TapeGUI"

# Each LTFS command is an argv template. Placeholders: {letter}, {device},
# {device_name} (e.g. TAPE0), {volume_name}. The first element is resolved
# against ltfs_dir when it is not an absolute path.
#
# These match IBM Spectrum Archive / LTFS Single Drive Edition for Windows.
# Syntax differs a little between releases: run each tool with no arguments
# in a terminal to see its usage, and adjust here if needed.
DEFAULT_LTFS_COMMANDS: dict[str, list[str]] = {
    "drives":   ["LtfsCmdDrives.exe"],
    "assign":   ["LtfsCmdAssign.exe", "{letter}", "{device_name}"],
    "unassign": ["LtfsCmdUnassign.exe", "{letter}"],
    "load":     ["LtfsCmdLoad.exe", "{letter}"],
    "eject":    ["LtfsCmdEject.exe", "{letter}"],
    "format":   ["LtfsCmdFormat.exe", "{letter}", "/N:{volume_name}"],
    "check":    ["LtfsCmdCheck.exe", "{letter}"],
}

DEFAULTS = {
    "device": r"\\.\Tape0",
    "ltfs_dir": r"C:\Program Files\IBM\LTFS",
    "ltfs_letter": "L",
    "ltfs_commands": DEFAULT_LTFS_COMMANDS,
    "auto_refresh_seconds": 10,
    "copy_buffer_mib": 8,
}


def config_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home()))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    d = base / APP_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


class Config:
    def __init__(self, path: Path | None = None):
        self.path = path or (config_dir() / "settings.json")
        self.data = copy.deepcopy(DEFAULTS)
        self.load()

    def load(self):
        if self.path.exists():
            try:
                saved = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return
            cmds = {**DEFAULT_LTFS_COMMANDS, **saved.pop("ltfs_commands", {})}
            self.data.update(saved)
            self.data["ltfs_commands"] = cmds
        else:
            self.save()

    def save(self):
        self.path.write_text(json.dumps(self.data, indent=2), encoding="utf-8")

    def __getitem__(self, key):
        return self.data[key]

    def __setitem__(self, key, value):
        self.data[key] = value
