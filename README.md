# Tape Drive Manager

A small desktop GUI for an LTO tape drive on Windows: drive status and health,
load/eject/rewind/erase, browsing and copying files on LTFS tapes, and a
searchable catalog of what's on every tape.

## Setup (Windows)

Needs [uv](https://docs.astral.sh/uv/). In Git Bash:

```bash
git clone https://github.com/blueneptune/tape-drive-gui.git
cd tape-drive-gui
uv sync          # creates .venv with Python + PySide6, from uv.lock
./run.bat        # or: cmd //c run.bat
```

`run.bat` asks for **Administrator** rights and runs `uv sync` first, so after a
`git pull` it picks up any dependency changes on its own. Without admin, the
basic tape operations still work, but health data (TapeAlert), cartridge memory
(serial, barcode, load count) and accurate capacity need SCSI pass-through,
which Windows only allows for admins.

### Desktop / Start menu shortcut

```bash
./make-shortcut.bat       # or: uv run tapegui --install-shortcuts
```

This puts a **Tape Drive Manager** icon on the Desktop and in the Start menu.
It opens the app with no console window, already set to *Run as administrator*
(so you get one UAC prompt). To pin it, right-click the Start menu entry and
choose **Pin to taskbar**. The shortcut starts the app directly, so after a
`git pull`, run `uv sync` (or `run.bat` once) to pick up any new dependencies.
`uv run tapegui --remove-shortcuts` removes both shortcuts.

Other ways to start it:

| Command | What it does |
|---|---|
| `uv run tapegui` | Runs in the terminal (not elevated), so errors show there |
| `uv run tapegui --mock` | Simulated drive, no hardware needed (any OS) |
| `.venv/Scripts/tapegui-w.exe` | No console window, handy as a shortcut target |

Development: `uv run pytest` runs the tests. Add a dependency with
`uv add <package>`, which updates `pyproject.toml` and `uv.lock`.

## Tabs

- **Drive**: model, firmware, cartridge info read from the tape's memory chip,
  per-partition free space, TapeAlert health flags, and Load / Eject / Rewind /
  Erase. Quick erase takes seconds. Full erase takes hours on LTO-6.
- **Browse (LTFS)**: runs the IBM LTFS tools (Assign/Mount, Load, Eject,
  Unassign, Format, Check), then shows the mounted volume. Copies run in a
  single stream with large buffers, which suits tape, and report progress,
  speed and ETA. Unchanged files are skipped.
- **Catalog**: an offline, Explorer-style view of every tape you've added
  with "Add to catalog" on the Browse tab. Tapes and folders are on the left,
  and the folder contents on the right, with sizes and file counts per folder.
  Search runs across all tapes, and double-clicking a result opens its folder.
  Right-click → "Copy from tape…" restores straight off the tape if it's the one
  mounted; otherwise it tells you which tape to insert. Indexing only reads
  LTFS's in-memory index, so the tape doesn't move.

### Backing up the catalog

The catalog is a single SQLite file, `%APPDATA%\TapeGUI\catalog.db`.
**Catalog file → Back up catalog…** writes a consistent copy (safe while the app
is running). Keep one somewhere other than this PC. The app also makes automatic
copies in `%APPDATA%\TapeGUI\catalog-backups\` (the newest 20) before
re-indexing a tape, removing one, or restoring. **Restore from backup…** checks
the file, saves the current catalog first, and then swaps it in.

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

Files: `%APPDATA%\TapeGUI\settings.json`, `catalog.db` and `catalog-backups\`.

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
  shortcut.py         Windows shortcut creation (icon, run as admin, taskbar ID)
  assets/             app icon (.ico/.png), drawn by tools/make_icon.py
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
