"""Tape-friendly file copy: one stream, large buffers, files in path order.

Tape hates seeking ("shoe-shining"), so we never copy in parallel and we use
big reads/writes. LTFS generally lays files out in the order they were
written, so restoring in sorted path order keeps the head moving forward.
"""
from __future__ import annotations

import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable


@dataclass
class CopyItem:
    src: Path
    dst: Path
    size: int


@dataclass
class CopyProgress:
    done_bytes: int
    total_bytes: int
    files_done: int
    files_total: int
    current: str
    bytes_per_sec: float


@dataclass
class CopyResult:
    copied: int
    skipped: int
    bytes: int
    errors: list[str]


def plan_copy(sources: list[str | Path], dest_dir: str | Path) -> tuple[list[CopyItem], list[Path]]:
    """Expand files/folders into (files to copy, directories to create)."""
    dest_dir = Path(dest_dir)
    items: list[CopyItem] = []
    dirs: list[Path] = []
    for s in sources:
        s = Path(s)
        if s.is_dir():
            base = dest_dir / s.name
            dirs.append(base)
            for root, dnames, fnames in os.walk(s):
                dnames.sort()
                rel = Path(root).relative_to(s)
                for d in dnames:
                    dirs.append(base / rel / d)
                for f in sorted(fnames):
                    p = Path(root) / f
                    try:
                        items.append(CopyItem(p, base / rel / f, p.stat().st_size))
                    except OSError:
                        pass
        elif s.exists():
            items.append(CopyItem(s, dest_dir / s.name, s.stat().st_size))
    items.sort(key=lambda i: str(i.src).lower())
    return items, dirs


def make_dirs(path: str | Path) -> None:
    """Create a folder and any missing parents, top-down, one level at a time.

    Path.mkdir(parents=True) relies on Windows answering "path not found" for a
    missing parent; the IBM LTFS driver answers "The parameter is incorrect"
    instead, so that shortcut fails there. Creating each level in order doesn't
    depend on the error code."""
    path = Path(path)
    missing = []
    p = path
    while not os.path.isdir(p):
        missing.append(p)
        if p.parent == p:
            break
        p = p.parent
    for d in reversed(missing):
        try:
            os.mkdir(d)
        except OSError:
            if not os.path.isdir(d):
                raise


def _identical(src: Path, dst: Path) -> bool:
    try:
        a, b = src.stat(), dst.stat()
    except OSError:
        return False
    return a.st_size == b.st_size and abs(a.st_mtime - b.st_mtime) < 2


def copy_items(items: list[CopyItem], dirs: list[Path], *, buffer_bytes: int = 8 << 20,
               skip_identical: bool = True,
               progress: Callable[[CopyProgress], None] | None = None,
               cancelled: Callable[[], bool] = lambda: False) -> CopyResult:
    for d in dirs:
        make_dirs(d)

    total = sum(i.size for i in items)
    done = copied = skipped = 0
    errors: list[str] = []
    start = time.monotonic()
    last_emit = 0.0
    buf = bytearray(buffer_bytes)
    view = memoryview(buf)

    def emit(n_done: int, current: str, force=False):
        nonlocal last_emit
        now = time.monotonic()
        if progress and (force or now - last_emit > 0.2):
            last_emit = now
            rate = done / max(now - start, 1e-6)
            progress(CopyProgress(done, total, n_done, len(items), current, rate))

    for n, item in enumerate(items):
        if cancelled():
            raise InterruptedError("Copy cancelled")
        if skip_identical and item.dst.exists() and _identical(item.src, item.dst):
            skipped += 1
            done += item.size
            emit(n + 1, str(item.src))
            continue
        make_dirs(item.dst.parent)
        try:
            with open(item.src, "rb", buffering=0) as fi, open(item.dst, "wb", buffering=0) as fo:
                while True:
                    if cancelled():
                        raise InterruptedError("Copy cancelled")
                    r = fi.readinto(buf)
                    if not r:
                        break
                    fo.write(view[:r])
                    done += r
                    emit(n, str(item.src))
            shutil.copystat(item.src, item.dst)
            copied += 1
        except InterruptedError:
            item.dst.unlink(missing_ok=True)  # don't leave a partial file
            raise
        except OSError as e:
            errors.append(f"{item.src}: {e}")
        emit(n + 1, str(item.src), force=True)

    return CopyResult(copied, skipped, done, errors)


def fmt_bytes(n: float) -> str:
    """Decimal units, like tape vendors use (LTO-6 = 2.5 TB native)."""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1000
    return f"{n:.2f} TB"
