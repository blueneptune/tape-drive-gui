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
- **Backup**: saved jobs that back up a folder to tape (see below).
- **Catalog**: an offline, Explorer-style view of every tape you've added
  with "Add to catalog" on the Browse tab. Tapes and folders are on the left,
  and the folder contents on the right, with sizes and file counts per folder.
  Search runs across all tapes, and double-clicking a result opens its folder.
  Right-click → "Copy from tape…" restores straight off the tape if it's the one
  mounted; otherwise it tells you which tape to insert. Indexing only reads
  LTFS's in-memory index, so the tape doesn't move.

### Backup jobs

A job says "back up `D:\Photos` into tape folder `Photos`". Click **Back up
now** with an LTFS tape mounted and it:

1. Scans the folder, skipping the exclude patterns (Thumbs.db, $RECYCLE.BIN,
   *.tmp and so on, editable per job), and doesn't follow links or junctions.
2. Copies only files that are new or changed since the last run (by size and
   modification time) into a dated folder, such as `/Photos/2026-12-16`. Older
   runs stay as they are, so earlier versions are kept, and nothing on tape is
   overwritten. A second run on the same day goes into `2026-12-16_2`.
3. Records every file in the catalog with its SHA-256, which it computes while
   copying. If **Verify** is on, it then reads each file back from tape and
   compares. A file that fails verification is copied again on the next run.
4. Updates the catalog's file list for that tape.

If the tape fills up, the run stops cleanly and asks for another tape. Eject,
insert the next tape (formatted as LTFS), mount it, and click **Continue on
mounted tape**. The rest goes into the same dated folder on the new tape, and
the history shows which tapes a run used. **History** lists every run. Its
**Report…** button shows totals, the tapes used and any problems, and can save
them to a file. **Verify on mounted tape** re-checks an older run whenever you
like.

Jobs and their history are kept in the catalog database, so a catalog backup
covers them too. If you remove a tape from the catalog (because it was lost or
reformatted), its files count as not backed up, and the next run copies them
again.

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

### Formatting a new tape

Load the tape, click **Assign / Mount** (on a blank tape this just assigns the
drive letter), then **Format…**. The dialog fills in the tape serial from the
barcode's first 6 characters (`ABC123L6` → `ABC123`). You can also give a
volume name, and choose to eject when it's done. It runs
`LtfsCmdFormat L /S:ABC123 /N:<name> [/E]`.

Files: `%APPDATA%\TapeGUI\settings.json`, `catalog.db` and `catalog-backups\`.

## Layout

```
tapegui/
  backend/base.py     data model + TapeBackend interface (the Rust-port boundary)
  backend/scsi.py     CDB builders/parsers: INQUIRY, LOG SENSE, READ ATTRIBUTE (pure, tested)
  backend/windows.py  Win32 tape API + IOCTL_SCSI_PASS_THROUGH_DIRECT via ctypes
  backend/ltfs.py     LTFS CLI wrapper
  backend/mock.py     simulated drive + LTFS
  catalog.py          SQLite catalog (also holds backup jobs and their history)
  backup.py           backup jobs: scan, incremental copy, tape spanning, verify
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
