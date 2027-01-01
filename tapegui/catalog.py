"""SQLite catalog of what is on each tape, searchable while the tape is on the shelf.

Indexing an LTFS volume only walks directory metadata, which LTFS keeps in
memory, so it does not move the tape.
"""
from __future__ import annotations

import datetime as dt
import os
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

SCHEMA = """
CREATE TABLE IF NOT EXISTS tapes (
    id           INTEGER PRIMARY KEY,
    key          TEXT UNIQUE NOT NULL,   -- cartridge serial, or volume name if unknown
    serial       TEXT,
    barcode      TEXT,
    volume_name  TEXT,
    label        TEXT,                   -- your own name for it
    notes        TEXT,
    capacity_mib INTEGER,
    file_count   INTEGER,
    total_bytes  INTEGER,
    indexed_at   REAL
);
CREATE TABLE IF NOT EXISTS files (
    tape_id     INTEGER NOT NULL REFERENCES tapes(id) ON DELETE CASCADE,
    path        TEXT NOT NULL,              -- relative, "/"-separated, e.g. "Photos/2019/a.jpg"
    size        INTEGER NOT NULL,           -- folders: total bytes of everything inside
    mtime       REAL,
    is_dir      INTEGER NOT NULL DEFAULT 0,
    parent      TEXT,                       -- folder path, "" for the top of the tape
    files_below INTEGER                     -- folders: number of files inside (recursive)
);
CREATE INDEX IF NOT EXISTS files_tape ON files(tape_id);
CREATE INDEX IF NOT EXISTS files_path ON files(path);

-- Backup jobs (see backup.py). They live here so one catalog backup covers everything.
CREATE TABLE IF NOT EXISTS backup_jobs (
    id          INTEGER PRIMARY KEY,
    name        TEXT UNIQUE NOT NULL,
    source      TEXT NOT NULL,              -- folder on disk, e.g. D:\\Photos
    tape_folder TEXT NOT NULL,              -- folder on tape, e.g. "Photos"
    excludes    TEXT NOT NULL DEFAULT '',   -- one pattern per line
    verify      INTEGER NOT NULL DEFAULT 1,
    created_at  REAL
);
CREATE TABLE IF NOT EXISTS backup_runs (
    id           INTEGER PRIMARY KEY,
    job_id       INTEGER NOT NULL REFERENCES backup_jobs(id) ON DELETE CASCADE,
    folder       TEXT NOT NULL,             -- dated folder on tape, e.g. "2026-12-16"
    started_at   REAL,
    finished_at  REAL,
    status       TEXT NOT NULL,             -- running, done, partial, needs-tape, cancelled, failed
    source_files INTEGER,
    unchanged    INTEGER,
    message      TEXT
);
-- One row per file a run wrote (or failed to). A file counts as backed up for
-- later runs while a row says ok/verified; removing a tape from the catalog
-- removes its rows, so those files get backed up again.
CREATE TABLE IF NOT EXISTS backup_files (
    run_id    INTEGER NOT NULL REFERENCES backup_runs(id) ON DELETE CASCADE,
    tape_id   INTEGER REFERENCES tapes(id) ON DELETE CASCADE,
    rel_path  TEXT NOT NULL,                -- path inside the job's source, "/"-separated
    size      INTEGER,
    mtime     REAL,
    sha256    TEXT,
    tape_path TEXT,                         -- path on the tape, "/"-separated
    status    TEXT NOT NULL,                -- ok, verified, verify-failed, error
    message   TEXT,
    at        REAL
);
CREATE INDEX IF NOT EXISTS backup_files_run ON backup_files(run_id);
-- Verify updates rows by path: without this each update scans the whole run,
-- which on a run of ~800k files takes days.
CREATE INDEX IF NOT EXISTS backup_files_tape_path ON backup_files(run_id, tape_id, tape_path);
"""
# Created after the upgrade below, because older catalogs lack the column.
PARENT_INDEX = "CREATE INDEX IF NOT EXISTS files_parent ON files(tape_id, parent)"


def parent_of(path: str) -> str:
    return path.rsplit("/", 1)[0] if "/" in path else ""


def with_rollups(rows: list[tuple]) -> list[tuple]:
    """(path, size, mtime, is_dir) -> (path, size, mtime, is_dir, parent, files_below),
    where a folder's size and files_below cover everything beneath it."""
    sizes: dict[str, int] = {}
    counts: dict[str, int] = {}
    for path, size, _m, is_dir in rows:
        if is_dir:
            continue
        d = parent_of(path)
        while d:
            sizes[d] = sizes.get(d, 0) + size
            counts[d] = counts.get(d, 0) + 1
            d = parent_of(d)
    return [(path, sizes.get(path, 0) if is_dir else size, mtime, is_dir, parent_of(path),
             counts.get(path, 0) if is_dir else None)
            for path, size, mtime, is_dir in rows]


@dataclass
class TapeRecord:
    id: int
    key: str
    serial: str
    barcode: str
    volume_name: str
    label: str
    notes: str
    capacity_mib: int
    file_count: int
    total_bytes: int
    indexed_at: float

    @property
    def display_name(self) -> str:
        return self.label or self.barcode or self.volume_name or self.serial or self.key


@dataclass
class Entry:
    """One item in a folder listing."""
    path: str
    size: int          # folders: total size of contents
    mtime: float
    is_dir: bool
    files_below: int   # folders only

    @property
    def name(self) -> str:
        return self.path.rsplit("/", 1)[-1]


@dataclass
class FileHit:
    tape: str
    path: str
    size: int
    mtime: float
    is_dir: bool
    tape_id: int


class Catalog:
    AUTO_BACKUPS_KEPT = 20

    def __init__(self, path: Path):
        self.path = Path(path)
        with closing(self._conn()) as c:
            c.executescript(SCHEMA)
            self._upgrade(c)
            c.execute(PARENT_INDEX)
            c.commit()

    @staticmethod
    def _upgrade(c: sqlite3.Connection):
        """Add parent/files_below to catalogs made by older versions."""
        cols = {r[1] for r in c.execute("PRAGMA table_info(files)")}
        if "parent" in cols:
            return
        with c:
            c.execute("ALTER TABLE files ADD COLUMN parent TEXT")
            c.execute("ALTER TABLE files ADD COLUMN files_below INTEGER")
            for (tape_id,) in c.execute("SELECT id FROM tapes").fetchall():
                rows = c.execute("SELECT path, size, mtime, is_dir FROM files WHERE tape_id=?",
                                 (tape_id,)).fetchall()
                c.executemany(
                    "UPDATE files SET size=?, parent=?, files_below=? WHERE tape_id=? AND path=?",
                    ((size, parent, below, tape_id, path)
                     for path, size, _m, _d, parent, below in with_rollups(rows)))

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=30)
        c.execute("PRAGMA foreign_keys = ON")
        c.execute("PRAGMA journal_mode = WAL")
        return c

    # ---------------------------------------------------------------- tapes

    def tapes(self) -> list[TapeRecord]:
        with closing(self._conn()) as c:
            rows = c.execute("SELECT id, key, serial, barcode, volume_name, label, notes, "
                             "capacity_mib, file_count, total_bytes, indexed_at FROM tapes "
                             "ORDER BY COALESCE(NULLIF(label,''), NULLIF(barcode,''), key)").fetchall()
        return [TapeRecord(id=r[0], key=r[1], serial=r[2] or "", barcode=r[3] or "",
                           volume_name=r[4] or "", label=r[5] or "", notes=r[6] or "",
                           capacity_mib=r[7] or 0, file_count=r[8] or 0,
                           total_bytes=r[9] or 0, indexed_at=r[10] or 0.0) for r in rows]

    def tape(self, tape_id: int) -> TapeRecord | None:
        return next((t for t in self.tapes() if t.id == tape_id), None)

    def backup_file_count(self, tape_id: int) -> int:
        with closing(self._conn()) as c:
            return c.execute("SELECT COUNT(*) FROM backup_files WHERE tape_id=?", (tape_id,)).fetchone()[0]

    def update_tape(self, tape_id: int, label: str, notes: str):
        with closing(self._conn()) as c, c:
            c.execute("UPDATE tapes SET label=?, notes=? WHERE id=?", (label, notes, tape_id))

    def delete_tape(self, tape_id: int):
        self.auto_backup("before-remove")
        with closing(self._conn()) as c, c:
            c.execute("DELETE FROM tapes WHERE id=?", (tape_id,))

    @staticmethod
    def _upsert_tape(c, key, serial, barcode, volume_name, capacity_mib) -> int:
        c.execute(
            "INSERT INTO tapes (key, serial, barcode, volume_name, capacity_mib) VALUES (?,?,?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET serial=COALESCE(NULLIF(excluded.serial,''), serial), "
            "barcode=COALESCE(NULLIF(excluded.barcode,''), barcode), "
            "volume_name=COALESCE(NULLIF(excluded.volume_name,''), volume_name), "
            "capacity_mib=COALESCE(NULLIF(excluded.capacity_mib,0), capacity_mib)",
            (key, serial, barcode, volume_name, capacity_mib))
        return c.execute("SELECT id FROM tapes WHERE key=?", (key,)).fetchone()[0]

    def ensure_tape(self, *, serial: str = "", barcode: str = "", volume_name: str = "",
                    capacity_mib: int = 0) -> int:
        """Id of this tape's catalog record, creating it (with no files yet) if needed."""
        key = serial or barcode or volume_name
        if not key:
            raise ValueError("Need a cartridge serial, barcode or volume name to identify the tape")
        with closing(self._conn()) as c, c:
            return self._upsert_tape(c, key, serial, barcode, volume_name, capacity_mib)

    # ---------------------------------------------------------------- index

    def index_volume(self, root: str, *, serial: str = "", barcode: str = "",
                     volume_name: str = "", capacity_mib: int = 0, key: str = "",
                     progress: Callable[[int, str], None] | None = None,
                     cancelled: Callable[[], bool] = lambda: False) -> int:
        """Walk `root` and replace this tape's file list. Returns file count.
        key picks an existing record; by default it's the serial, else barcode, else volume name."""
        key = key or serial or barcode or volume_name
        if not key:
            raise ValueError("Need a cartridge serial, barcode or volume name to identify the tape")

        root_path = Path(root)
        rows: list[tuple] = []
        stack = [root_path]
        count = total = 0
        while stack:
            if cancelled():
                raise InterruptedError("Indexing cancelled")
            d = stack.pop()
            try:
                entries = list(os.scandir(d))
            except OSError:
                continue
            for e in entries:
                try:
                    st = e.stat(follow_symlinks=False)
                    is_dir = e.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                rel = Path(e.path).relative_to(root_path).as_posix()
                if is_dir:
                    stack.append(Path(e.path))
                    rows.append((rel, 0, st.st_mtime, 1))
                else:
                    rows.append((rel, st.st_size, st.st_mtime, 0))
                    count += 1
                    total += st.st_size
            if progress:
                progress(count, d.as_posix())

        self.auto_backup("before-index")
        with closing(self._conn()) as c, c:
            tape_id = self._upsert_tape(c, key, serial, barcode, volume_name, capacity_mib)
            c.execute("UPDATE tapes SET file_count=?, total_bytes=?, indexed_at=? WHERE id=?",
                      (count, total, time.time(), tape_id))
            c.execute("DELETE FROM files WHERE tape_id=?", (tape_id,))
            c.executemany("INSERT INTO files (tape_id, path, size, mtime, is_dir, parent, files_below) "
                          "VALUES (?,?,?,?,?,?,?)",
                          ((tape_id, *r) for r in with_rollups(rows)))
        return count

    # ---------------------------------------------------------------- browse

    def list_dir(self, tape_id: int, folder: str = "", dirs_only: bool = False) -> list[Entry]:
        """Direct children of `folder` ("" = top of the tape), folders first."""
        sql = ("SELECT path, size, mtime, is_dir, files_below FROM files "
               "WHERE tape_id=? AND parent=?" + (" AND is_dir=1" if dirs_only else "") +
               " ORDER BY is_dir DESC, path COLLATE NOCASE")
        with closing(self._conn()) as c:
            rows = c.execute(sql, (tape_id, folder.strip("/"))).fetchall()
        return [Entry(r[0], r[1], r[2] or 0, bool(r[3]), r[4] or 0) for r in rows]

    def has_subfolders(self, tape_id: int, folder: str) -> bool:
        with closing(self._conn()) as c:
            return c.execute("SELECT 1 FROM files WHERE tape_id=? AND parent=? AND is_dir=1 LIMIT 1",
                             (tape_id, folder)).fetchone() is not None

    # ---------------------------------------------------------------- search

    def search(self, text: str, tape_id: int | None = None, limit: int = 2000) -> list[FileHit]:
        terms = [t for t in text.split() if t]
        where, args = ["1=1"], []
        for t in terms:
            where.append("f.path LIKE ? ESCAPE '\\'")
            args.append("%" + t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
        if tape_id is not None:
            where.append("f.tape_id = ?")
            args.append(tape_id)
        sql = ("SELECT COALESCE(NULLIF(t.label,''), NULLIF(t.barcode,''), NULLIF(t.volume_name,''), t.key), "
               "f.path, f.size, f.mtime, f.is_dir, f.tape_id FROM files f JOIN tapes t ON t.id = f.tape_id "
               f"WHERE {' AND '.join(where)} ORDER BY f.tape_id, f.path LIMIT ?")
        with closing(self._conn()) as c:
            rows = c.execute(sql, (*args, limit)).fetchall()
        return [FileHit(r[0], r[1], r[2], r[3] or 0, bool(r[4]), r[5]) for r in rows]

    # ---------------------------------------------------------------- backup

    @property
    def backup_dir(self) -> Path:
        return self.path.parent / "catalog-backups"

    def backup_to(self, dest: str | Path) -> Path:
        """Consistent copy of the catalog (safe while it's in use)."""
        dest = Path(dest)
        tmp = dest.with_name(dest.name + ".partial")
        tmp.unlink(missing_ok=True)
        with closing(self._conn()) as src, closing(sqlite3.connect(tmp)) as dst:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode = DELETE")   # single self-contained file
        os.replace(tmp, dest)
        return dest

    def auto_backup(self, reason: str = "auto") -> Path | None:
        """Timestamped copy in catalog-backups/, keeping the newest AUTO_BACKUPS_KEPT."""
        with closing(self._conn()) as c:
            if c.execute("SELECT COUNT(*) FROM tapes").fetchone()[0] == 0:
                return None          # nothing worth keeping yet
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        out = self.backup_to(self.backup_dir / f"catalog-{stamp}-{reason}.db")
        old = sorted(self.backup_dir.glob("catalog-*.db"))
        for f in old[:-self.AUTO_BACKUPS_KEPT]:
            f.unlink(missing_ok=True)
        return out

    @staticmethod
    def check_backup(path: str | Path) -> int:
        """Validate a catalog file; returns its tape count or raises ValueError."""
        try:
            with closing(sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True)) as c:
                tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not {"tapes", "files"} <= tables:
                    raise ValueError("This file isn't a tape catalog.")
                if c.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError("This catalog file is damaged.")
                return c.execute("SELECT COUNT(*) FROM tapes").fetchone()[0]
        except sqlite3.DatabaseError as e:
            raise ValueError(f"Can't read this file as a catalog: {e}") from e

    def restore_from(self, src: str | Path) -> int:
        """Replace the catalog with a backup (the current one is backed up first)."""
        n = self.check_backup(src)
        self.auto_backup("before-restore")
        with closing(sqlite3.connect(f"file:{Path(src).as_posix()}?mode=ro", uri=True)) as s, \
                closing(self._conn()) as d:
            s.backup(d)
        with closing(self._conn()) as c:       # backups from older versions
            c.executescript(SCHEMA)
            self._upgrade(c)
            c.execute(PARENT_INDEX)
            c.commit()
        return n
