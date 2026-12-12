"""SQLite catalog of what is on each tape, searchable while the tape is on the shelf.

Indexing an LTFS volume only walks directory metadata, which LTFS keeps in
memory, so it does not move the tape.
"""
from __future__ import annotations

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
    tape_id INTEGER NOT NULL REFERENCES tapes(id) ON DELETE CASCADE,
    path    TEXT NOT NULL,
    size    INTEGER NOT NULL,
    mtime   REAL,
    is_dir  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS files_tape ON files(tape_id);
CREATE INDEX IF NOT EXISTS files_path ON files(path);
"""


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
class FileHit:
    tape: str
    path: str
    size: int
    mtime: float
    is_dir: bool
    tape_id: int


class Catalog:
    def __init__(self, path: Path):
        self.path = Path(path)
        with closing(self._conn()) as c:
            c.executescript(SCHEMA)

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

    def update_tape(self, tape_id: int, label: str, notes: str):
        with closing(self._conn()) as c, c:
            c.execute("UPDATE tapes SET label=?, notes=? WHERE id=?", (label, notes, tape_id))

    def delete_tape(self, tape_id: int):
        with closing(self._conn()) as c, c:
            c.execute("DELETE FROM tapes WHERE id=?", (tape_id,))

    # ---------------------------------------------------------------- index

    def index_volume(self, root: str, *, serial: str = "", barcode: str = "",
                     volume_name: str = "", capacity_mib: int = 0,
                     progress: Callable[[int, str], None] | None = None,
                     cancelled: Callable[[], bool] = lambda: False) -> int:
        """Walk `root` and replace this tape's file list. Returns file count."""
        key = serial or barcode or volume_name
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

        with closing(self._conn()) as c, c:
            c.execute(
                "INSERT INTO tapes (key, serial, barcode, volume_name, capacity_mib, file_count, "
                "total_bytes, indexed_at) VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET serial=excluded.serial, "
                "barcode=COALESCE(NULLIF(excluded.barcode,''), barcode), "
                "volume_name=excluded.volume_name, capacity_mib=excluded.capacity_mib, "
                "file_count=excluded.file_count, total_bytes=excluded.total_bytes, "
                "indexed_at=excluded.indexed_at",
                (key, serial, barcode, volume_name, capacity_mib, count, total, time.time()))
            tape_id = c.execute("SELECT id FROM tapes WHERE key=?", (key,)).fetchone()[0]
            c.execute("DELETE FROM files WHERE tape_id=?", (tape_id,))
            c.executemany("INSERT INTO files (tape_id, path, size, mtime, is_dir) VALUES (?,?,?,?,?)",
                          ((tape_id, *r) for r in rows))
        return count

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
