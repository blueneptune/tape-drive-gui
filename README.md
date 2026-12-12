# Tape Drive Manager

A small desktop GUI for an LTO tape drive on Windows: drive status and health,
load/eject/rewind/erase, browsing and copying files on LTFS tapes, and a
searchable catalog of what's on every tape.

## Setup (Windows)

```bat
py -m venv .venv
.venv\Scripts\pip install -r requirements.txt
run.bat
```

`run.bat` asks for **Administrator** rights. Without admin, the basic tape
operations still work, but the health data (TapeAlert), cartridge memory
(serial, barcode, load count) and accurate capacity need SCSI pass-through,
which Windows only allows for admins.

Try it with no drive: `python -m tapegui --mock` (on any OS).

## Tabs

- **Drive**: model, firmware, cartridge info read from the tape's memory chip,
  per-partition free space, TapeAlert health flags, and Load / Eject / Rewind /
  Erase. Quick erase takes seconds. Full erase takes hours on LTO-6.
- **Browse (LTFS)**: runs the IBM LTFS tools (Assign/Mount, Load, Eject,
  Unassign, Format, Check), then shows the mounted volume. Copies run in a
  single stream with large buffers, which suits tape, and report progress,
  speed and ETA. Unchanged files are skipped.
- **Catalog**: "Add to catalog" on a mounted tape records its file list in
  SQLite. Indexing only reads LTFS's in-memory index, so the tape doesn't move.
  You can then search every tape you've indexed, with nothing loaded.

## The drive can only have one owner

Windows tape devices are exclusive. While LTFS has the drive **assigned**, the
Drive tab shows *In use* and can't read health or cartridge data. The app
remembers the last cartridge it read, so to catalog a tape:

1. Insert the tape and wait for the Drive tab to show the cartridge.
2. In Browse, click Assign / Mount.
3. Click Add to catalog. The serial and barcode are pre-filled.

## LTFS command syntax

The IBM LTFS command-line syntax varies between releases. The defaults are in
Settings → LTFS command templates. If a command fails, run the tool with no
arguments in a terminal (for example `"C:\Program Files\IBM\LTFS\LtfsCmdAssign.exe"`)
and adjust the template. The exact command line and its output are shown
in the Log panel.

Files: `%APPDATA%\TapeGUI\settings.json` and `%APPDATA%\TapeGUI\catalog.db`.

## Layout

```
tapegui/
  backend/base.py     data model + TapeBackend interface (the Rust-port boundary)
  backend/scsi.py     CDB builders/parsers: INQUIRY, LOG SENSE, READ ATTRIBUTE (pure, tested)
  backend/windows.py  Win32 tape API + IOCTL_SCSI_PASS_THROUGH_DIRECT via ctypes
  backend/ltfs.py     LTFS CLI wrapper
  backend/mock.py     simulated drive + LTFS
  catalog.py          SQLite catalog
  copier.py           tape-friendly copy engine
  ui/                 PySide6 widgets
tests/                pytest
```

### Porting to Rust later

The UI only uses `TapeBackend`, `LtfsManager`, `Catalog` and `copier`. `scsi.py`
is plain byte handling and ports directly to Rust. A natural path is a Rust crate
(`windows` crate for `DeviceIoControl` and the tape APIs) exposed to Python with
PyO3, used first as a drop-in backend, before replacing the UI as well.

## Not yet supported

- Raw tar tapes on Windows (`TapeDevice` read/write streaming). The backend
  layout leaves room for it.
- Verify after write, and storing checksums in the catalog.
