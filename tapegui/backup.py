"""Backup jobs: copy a folder on disk to tape, only what is new or changed.

A job says "back up <source> into tape folder <tape_folder>". Each run writes
into a dated folder of its own, <tape_folder>/<YYYY-MM-DD>, mirroring the source
tree but holding only files that no earlier run has stored (same size and
modification time). So older versions stay on tape, and nothing is overwritten,
which suits LTFS: it never gives back the space of an overwritten file anyway.

Every file written is recorded in the catalog (backup_files) with its SHA-256,
computed while copying. That record is what makes the next run incremental, and
it lets a run carry on onto another tape when one fills up: continuing simply
copies whatever is still not recorded, into the same dated folder name on the
new tape. Verification reads the files back from tape and compares hashes.
"""
from __future__ import annotations

import datetime as dt
import errno
import fnmatch
import hashlib
import os
import stat as stat_mod
import sys
import time
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .catalog import Catalog
from .copier import make_dirs

DEFAULT_EXCLUDES = [
    "Thumbs.db", "desktop.ini", ".DS_Store", "~$*", "*.tmp", "@eaDir",
    "$RECYCLE.BIN", "System Volume Information", "pagefile.sys", "hiberfil.sys", "swapfile.sys",
]
FAIL_FAST = 25             # stop a run whose first this-many files all fail the same way
MTIME_SLACK = 2.0          # seconds; FAT and some copies round timestamps
CHECK_FREE_EVERY = 1 << 30  # re-read the tape's free space after this many bytes


def min_reserve(total_bytes: int) -> int:
    """Space left unused at the end of a tape, for LTFS's own index writes."""
    return max(1 << 30, total_bytes // 1000)


# ---------------------------------------------------------------------- data

@dataclass
class BackupJob:
    id: int
    name: str
    source: str
    tape_folder: str
    excludes: list[str]
    verify: bool
    created_at: float = 0.0


@dataclass
class RunInfo:
    id: int
    job_id: int
    folder: str
    started_at: float
    finished_at: float
    status: str
    source_files: int
    unchanged: int
    message: str
    files: int = 0          # written to tape (any outcome but error)
    bytes: int = 0
    errors: int = 0
    verified: int = 0
    verify_failed: int = 0
    tapes: list[int] = field(default_factory=list)


@dataclass
class SourceFile:
    rel: str        # "/"-separated, relative to the job source
    path: str
    size: int
    mtime: float


@dataclass
class Progress:
    phase: str          # scan, copy, verify
    done_bytes: int = 0
    total_bytes: int = 0
    files_done: int = 0
    files_total: int = 0
    current: str = ""
    bytes_per_sec: float = 0.0


@dataclass
class Outcome:
    run_id: int
    status: str             # done, partial, needs-tape, cancelled
    folder: str             # the run folder on tape, "/"-separated from the tape root
    source_files: int = 0
    unchanged: int = 0
    copied: int = 0
    copied_bytes: int = 0
    errors: list[str] = field(default_factory=list)
    verified: int = 0
    verify_failed: list[str] = field(default_factory=list)
    remaining_files: int = 0
    remaining_bytes: int = 0
    message: str = ""


# ---------------------------------------------------------------------- source scan

def parse_excludes(text: str) -> list[str]:
    return [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]


def is_excluded(rel: str, patterns: list[str]) -> bool:
    """Patterns without "/" match any single name (a folder name prunes the
    whole folder); patterns with "/" match the path from the source top.
    Case-insensitive, like Windows."""
    rel_l = rel.lower()
    name = rel_l.rsplit("/", 1)[-1]
    for p in patterns:
        p_l = p.lower().replace("\\", "/").strip("/")
        if "/" in p_l:
            if fnmatch.fnmatchcase(rel_l, p_l) or rel_l.startswith(p_l + "/"):
                return True
        elif fnmatch.fnmatchcase(name, p_l):
            return True
    return False


def _is_link_or_junction(entry: os.DirEntry) -> bool:
    if entry.is_symlink():
        return True
    if sys.platform == "win32":
        try:
            attrs = entry.stat(follow_symlinks=False).st_file_attributes
            return bool(attrs & stat_mod.FILE_ATTRIBUTE_REPARSE_POINT)
        except (OSError, AttributeError):
            return False
    return False


def scan_source(source: str, excludes: list[str], *,
                progress: Callable[[Progress], None] | None = None,
                cancelled: Callable[[], bool] = lambda: False) -> tuple[list[SourceFile], list[str]]:
    """All files under `source` (sorted by path), plus folders that couldn't be read.
    Symlinks and junctions are not followed, so profile folders can't loop."""
    root = Path(source)
    if not root.is_dir():
        raise FileNotFoundError(f"Source folder not found: {source}")
    files: list[SourceFile] = []
    problems: list[str] = []
    stack = [("", str(root))]
    last = 0.0
    total = 0
    while stack:
        if cancelled():
            raise InterruptedError("Backup cancelled")
        rel_dir, d = stack.pop()
        try:
            entries = sorted(os.scandir(d), key=lambda e: e.name.lower())
        except OSError as e:
            problems.append(f"{d}: {e.strerror or e}")
            continue
        for e in entries:
            rel = f"{rel_dir}/{e.name}" if rel_dir else e.name
            if is_excluded(rel, excludes):
                continue
            try:
                if _is_link_or_junction(e):
                    continue
                if e.is_dir(follow_symlinks=False):
                    stack.append((rel, e.path))
                elif e.is_file(follow_symlinks=False):
                    st = e.stat(follow_symlinks=False)
                    files.append(SourceFile(rel, e.path, st.st_size, st.st_mtime))
                    total += st.st_size
            except OSError as err:
                problems.append(f"{e.path}: {err.strerror or err}")
        now = time.monotonic()
        if progress and now - last > 0.2:
            last = now
            progress(Progress("scan", total, 0, len(files), 0, d))
    files.sort(key=lambda f: f.rel.lower())
    return files, problems


# ---------------------------------------------------------------------- store

class BackupStore:
    """Jobs, runs and per-file records, in the catalog database."""

    def __init__(self, catalog: Catalog):
        self.catalog = catalog

    def _conn(self):
        return self.catalog._conn()

    # jobs
    def jobs(self) -> list[BackupJob]:
        with closing(self._conn()) as c:
            rows = c.execute("SELECT id, name, source, tape_folder, excludes, verify, created_at "
                             "FROM backup_jobs ORDER BY name COLLATE NOCASE").fetchall()
        return [BackupJob(r[0], r[1], r[2], r[3], parse_excludes(r[4] or ""), bool(r[5]), r[6] or 0)
                for r in rows]

    def job(self, job_id: int) -> BackupJob | None:
        return next((j for j in self.jobs() if j.id == job_id), None)

    def save_job(self, job: BackupJob) -> int:
        with closing(self._conn()) as c, c:
            ex = "\n".join(job.excludes)
            if job.id:
                c.execute("UPDATE backup_jobs SET name=?, source=?, tape_folder=?, excludes=?, verify=? "
                          "WHERE id=?", (job.name, job.source, job.tape_folder, ex, int(job.verify), job.id))
                return job.id
            cur = c.execute("INSERT INTO backup_jobs (name, source, tape_folder, excludes, verify, created_at) "
                            "VALUES (?,?,?,?,?,?)",
                            (job.name, job.source, job.tape_folder, ex, int(job.verify), time.time()))
            return cur.lastrowid

    def delete_job(self, job_id: int):
        self.catalog.auto_backup("before-delete-job")
        with closing(self._conn()) as c, c:
            c.execute("DELETE FROM backup_jobs WHERE id=?", (job_id,))

    # runs
    def runs(self, job_id: int) -> list[RunInfo]:
        with closing(self._conn()) as c:
            rows = c.execute(
                "SELECT r.id, r.job_id, r.folder, r.started_at, r.finished_at, r.status, r.source_files, "
                "r.unchanged, r.message, "
                "SUM(f.status != 'error'), SUM(CASE WHEN f.status != 'error' THEN f.size END), "
                "SUM(f.status = 'error'), SUM(f.status = 'verified'), SUM(f.status = 'verify-failed'), "
                "GROUP_CONCAT(DISTINCT f.tape_id) "
                "FROM backup_runs r LEFT JOIN backup_files f ON f.run_id = r.id "
                "WHERE r.job_id=? GROUP BY r.id ORDER BY r.started_at DESC", (job_id,)).fetchall()
        return [RunInfo(r[0], r[1], r[2], r[3] or 0, r[4] or 0, r[5], r[6] or 0, r[7] or 0, r[8] or "",
                        r[9] or 0, r[10] or 0, r[11] or 0, r[12] or 0, r[13] or 0,
                        [int(t) for t in (r[14] or "").split(",") if t])
                for r in rows]

    def run(self, run_id: int) -> RunInfo | None:
        with closing(self._conn()) as c:
            row = c.execute("SELECT job_id FROM backup_runs WHERE id=?", (run_id,)).fetchone()
        return next((r for r in self.runs(row[0]) if r.id == run_id), None) if row else None

    def unfinished_run(self, job_id: int) -> RunInfo | None:
        """The latest run if it stopped because the tape filled up."""
        runs = self.runs(job_id)
        return runs[0] if runs and runs[0].status == "needs-tape" else None

    def start_run(self, job_id: int, folder: str) -> int:
        with closing(self._conn()) as c, c:
            return c.execute("INSERT INTO backup_runs (job_id, folder, started_at, status) "
                             "VALUES (?,?,?, 'running')", (job_id, folder, time.time())).lastrowid

    def finish_run(self, run_id: int, status: str, source_files: int, unchanged: int, message: str = ""):
        with closing(self._conn()) as c, c:
            c.execute("UPDATE backup_runs SET status=?, finished_at=?, source_files=?, unchanged=?, message=? "
                      "WHERE id=?", (status, time.time(), source_files, unchanged, message, run_id))

    def run_files(self, run_id: int, statuses: tuple[str, ...] | None = None) -> list[tuple]:
        """(rel_path, size, sha256, tape_id, tape_path, status, message) rows of a run."""
        sql = ("SELECT rel_path, size, sha256, tape_id, tape_path, status, message FROM backup_files "
               "WHERE run_id=?")
        args: list = [run_id]
        if statuses:
            sql += f" AND status IN ({','.join('?' * len(statuses))})"
            args += list(statuses)
        with closing(self._conn()) as c:
            return c.execute(sql + " ORDER BY rel_path", args).fetchall()

    def backed_up(self, job_id: int) -> dict[str, tuple[int, float]]:
        """rel_path -> (size, mtime) of every file a run of this job has stored safely."""
        with closing(self._conn()) as c:
            rows = c.execute(
                "SELECT f.rel_path, f.size, f.mtime FROM backup_files f JOIN backup_runs r ON r.id = f.run_id "
                "WHERE r.job_id=? AND f.status IN ('ok', 'verified') ORDER BY f.at", (job_id,)).fetchall()
        return {r[0]: (r[1], r[2]) for r in rows}

    def tape_names(self) -> dict[int, str]:
        return {t.id: t.display_name for t in self.catalog.tapes()}

    def mark_stale_runs(self):
        """Runs left 'running' by a crash or a forced quit."""
        with closing(self._conn()) as c, c:
            c.execute("UPDATE backup_runs SET status='cancelled', message='Interrupted (app closed)' "
                      "WHERE status='running'")


# ---------------------------------------------------------------------- planning

def changed_files(files: list[SourceFile], backed: dict[str, tuple[int, float]]) -> list[SourceFile]:
    out = []
    for f in files:
        prev = backed.get(f.rel)
        if prev and prev[0] == f.size and abs((prev[1] or 0) - f.mtime) < MTIME_SLACK:
            continue
        out.append(f)
    return out


def run_folder_name(base: Path, when: dt.datetime | None = None) -> str:
    """Today's date, with _2, _3 … if a run already used it."""
    day = (when or dt.datetime.now()).strftime("%Y-%m-%d")
    name, n = day, 1
    while (base / name).exists():
        n += 1
        name = f"{day}_{n}"
    return name


def _is_disk_full(e: BaseException) -> bool:
    if isinstance(e, StepError):
        e = e.err
    return isinstance(e, OSError) and (e.errno == errno.ENOSPC or getattr(e, "winerror", None) in (39, 112))


@dataclass
class Preview:
    files: list[SourceFile]
    problems: list[str]
    todo: list[SourceFile]

    @property
    def todo_bytes(self) -> int:
        return sum(f.size for f in self.todo)

    @property
    def scanned(self) -> tuple[list[SourceFile], list[str]]:
        return self.files, self.problems


def preview(store: BackupStore, job: BackupJob, *, progress=None, cancelled=lambda: False) -> Preview:
    """Scan the source and work out what a run would copy."""
    files, problems = scan_source(job.source, job.excludes, progress=progress, cancelled=cancelled)
    return Preview(files, problems, changed_files(files, store.backed_up(job.id)))


# ---------------------------------------------------------------------- copy + verify

class StepError(Exception):
    """An OSError, labelled with the step it happened in."""

    def __init__(self, step: str, err: OSError):
        super().__init__(f"{step}: {err}")
        self.step, self.err = step, err

    def describe(self) -> str:
        e = self.err
        text = e.strerror or str(e)
        code = getattr(e, "winerror", None)
        return f"{self.step}: {text}" + (f" (Windows error {code})" if code else "")


def describe_error(e: BaseException) -> str:
    if isinstance(e, StepError):
        return e.describe()
    if isinstance(e, OSError):
        code = getattr(e, "winerror", None)
        return (e.strerror or str(e)) + (f" (Windows error {code})" if code else "")
    return str(e)


def _copy_hashing(src: str, dst: Path, buf: bytearray, on_bytes: Callable[[int], None],
                  cancelled: Callable[[], bool]) -> str:
    view = memoryview(buf)
    h = hashlib.sha256()
    try:
        fi = open(src, "rb", buffering=0)
    except OSError as e:
        raise StepError("opening source file", e) from e
    created = False
    try:
        with fi:
            try:
                fo = open(dst, "wb", buffering=0)
            except OSError as e:
                raise StepError("creating file on tape", e) from e
            created = True
            with fo:
                while True:
                    if cancelled():
                        raise InterruptedError("Backup cancelled")
                    try:
                        r = fi.readinto(buf)
                    except OSError as e:
                        raise StepError("reading source file", e) from e
                    if not r:
                        break
                    h.update(view[:r])
                    try:
                        fo.write(view[:r])
                    except OSError as e:
                        raise StepError("writing to tape", e) from e
                    on_bytes(r)
    except BaseException:
        if created:
            try:
                dst.unlink(missing_ok=True)   # never leave a partial file behind
            except OSError:
                pass
        raise
    try:
        st = os.stat(src)
        os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
    except OSError:
        pass
    return h.hexdigest()


def hash_file(path: str | Path, buffer_bytes: int, on_bytes: Callable[[int], None] = lambda n: None,
              cancelled: Callable[[], bool] = lambda: False) -> str:
    h = hashlib.sha256()
    buf = bytearray(buffer_bytes)
    view = memoryview(buf)
    with open(path, "rb", buffering=0) as f:
        while True:
            if cancelled():
                raise InterruptedError("Verify cancelled")
            r = f.readinto(buf)
            if not r:
                break
            h.update(view[:r])
            on_bytes(r)
    return h.hexdigest()


class _Meter:
    def __init__(self, phase: str, total_bytes: int, files_total: int,
                 progress: Callable[[Progress], None] | None):
        self.p = Progress(phase, 0, total_bytes, 0, files_total)
        self.start = time.monotonic()
        self.last = 0.0
        self.cb = progress

    def add(self, n: int):
        self.p.done_bytes += n
        self.emit()

    def file(self, name: str, done: bool = False):
        if done:
            self.p.files_done += 1
        self.p.current = name
        self.emit(force=done)

    def emit(self, force: bool = False):
        now = time.monotonic()
        if self.cb and (force or now - self.last > 0.2):
            self.last = now
            self.p.bytes_per_sec = self.p.done_bytes / max(now - self.start, 1e-6)
            self.cb(Progress(**vars(self.p)))


VERIFY_SAVE_EVERY = 1000


def verify_files(store: BackupStore, rows: list[tuple], tape_root: str, *, run_id: int, tape_id: int,
                 buffer_bytes: int, progress=None, cancelled=lambda: False) -> tuple[int, list[str]]:
    """Read files back from the mounted tape and compare SHA-256 with what was written.
    rows are (rel_path, size, sha256, tape_id, tape_path, status, message). Results are
    saved to the catalog as it goes, so a cancel or crash keeps what was checked."""
    meter = _Meter("verify", sum(r[1] or 0 for r in rows), len(rows), progress)
    ok, bad = 0, []
    updates: list[tuple] = []
    try:
        for rel, _size, sha, _tid, tape_path, _st, _msg in rows:
            meter.file(rel)
            path = os.path.join(tape_root, *tape_path.split("/"))
            try:
                got = hash_file(path, buffer_bytes, meter.add, cancelled)
                good, why = got == sha, "" if got == sha else "checksum differs from what was written"
            except InterruptedError:
                break
            except OSError as e:
                good, why = False, f"can't read back: {describe_error(e)}"
            updates.append(("verified" if good else "verify-failed", why, tape_path))
            if len(updates) >= VERIFY_SAVE_EVERY:
                _apply_verify(store, run_id, tape_id, updates)
                updates = []
            if good:
                ok += 1
            else:
                bad.append(f"{rel}: {why}")
            meter.file(rel, done=True)
    finally:
        _apply_verify(store, run_id, tape_id, updates)
    return ok, bad


def _apply_verify(store: BackupStore, run_id: int, tape_id: int, updates: list[tuple]):
    if not updates:
        return
    with closing(store._conn()) as c, c:
        c.executemany("UPDATE backup_files SET status=?, message=? WHERE run_id=? AND tape_id=? "
                      "AND tape_path=?", ((st, msg, run_id, tape_id, tp) for st, msg, tp in updates))


def verify_run_on_tape(store: BackupStore, run_id: int, tape_id: int, tape_root: str, *,
                       buffer_bytes: int = 8 << 20, progress=None,
                       cancelled=lambda: False) -> tuple[int, list[str], int]:
    """Verify the files of a run that are on this tape. Returns (ok, problems, files on other tapes)."""
    rows = [r for r in store.run_files(run_id, ("ok", "verified", "verify-failed")) if r[2]]
    here = [r for r in rows if r[3] == tape_id]
    ok, bad = verify_files(store, here, tape_root, run_id=run_id, tape_id=tape_id,
                           buffer_bytes=buffer_bytes, progress=progress, cancelled=cancelled)
    if cancelled():
        raise InterruptedError("Verify cancelled")
    return ok, bad, len(rows) - len(here)


def run_backup(store: BackupStore, job: BackupJob, *, tape_id: int, tape_root: str,
               usage: Callable[[], tuple[int, int] | None], run_id: int | None = None,
               buffer_bytes: int = 8 << 20, progress: Callable[[Progress], None] | None = None,
               cancelled: Callable[[], bool] = lambda: False, now: dt.datetime | None = None,
               scanned: tuple[list[SourceFile], list[str]] | None = None) -> Outcome:
    """Copy what's new or changed in job.source to the mounted tape.

    With run_id, continue that run (it stopped on a full tape) on this tape,
    into a folder of the same name. usage() gives (total, free) bytes of the tape.
    scanned is a scan_source() result to reuse (e.g. from preview()).
    """
    files, problems = scanned or scan_source(job.source, job.excludes, progress=progress,
                                             cancelled=cancelled)
    todo = changed_files(files, store.backed_up(job.id))
    unchanged = len(files) - len(todo)

    base = Path(tape_root, *job.tape_folder.strip("/").split("/")) if job.tape_folder.strip("/") \
        else Path(tape_root)
    if run_id is None:
        folder = run_folder_name(base, now)
        run_id = store.start_run(job.id, folder)
    else:
        with closing(store._conn()) as c, c:
            folder = c.execute("SELECT folder FROM backup_runs WHERE id=?", (run_id,)).fetchone()[0]
            c.execute("UPDATE backup_runs SET status='running' WHERE id=?", (run_id,))
    dest = base / folder
    tape_folder = "/".join(p for p in (job.tape_folder.strip("/"), folder) if p)
    out = Outcome(run_id, "done", tape_folder, len(files), unchanged)

    # Unreadable folders are reported once per run (not on continuation).
    now_ts = time.time()
    with closing(store._conn()) as c, c:
        seen = {r[0] for r in c.execute("SELECT rel_path FROM backup_files WHERE run_id=? AND status='error'",
                                        (run_id,))}
        new_problems = [p for p in problems if p not in seen]
        c.executemany("INSERT INTO backup_files (run_id, rel_path, status, message, at) "
                      "VALUES (?,?, 'error', ?, ?)", ((run_id, p, "could not read", now_ts) for p in new_problems))
    out.errors += problems

    u = usage() or (0, 0)
    reserve = min_reserve(u[0])
    free = u[1] - reserve
    since_check = 0

    meter = _Meter("copy", sum(f.size for f in todo), len(todo), progress)
    buf = bytearray(buffer_bytes)
    written: list[tuple] = []         # rows to verify later
    pending: list[tuple] = []         # rows not yet committed
    last_commit = time.monotonic()

    def commit():
        nonlocal pending, last_commit
        if pending:
            with closing(store._conn()) as c, c:
                c.executemany("INSERT INTO backup_files (run_id, tape_id, rel_path, size, mtime, sha256, "
                              "tape_path, status, message, at) VALUES (?,?,?,?,?,?,?,?,?,?)", pending)
            pending = []
        last_commit = time.monotonic()

    def record(f: SourceFile, sha, tape_path, status, msg=""):
        pending.append((run_id, tape_id if status != "error" else None, f.rel, f.size, f.mtime, sha,
                        tape_path, status, msg, time.time()))
        if len(pending) >= 500 or time.monotonic() - last_commit > 5:
            commit()

    status = "done"
    stopped_at = len(todo)
    made: set[Path] = set()           # folders known to exist on tape
    failures = 0                      # files that failed before any succeeded
    try:
        for i, f in enumerate(todo):
            if cancelled():
                raise InterruptedError
            if f.size > free or since_check > CHECK_FREE_EVERY:
                u = usage() or u          # LTFS's figure includes the effect of compression
                free, since_check = u[1] - reserve, 0
            if f.size > free:
                if f.size > u[0] - reserve:
                    msg = "too large to fit on any single tape"
                    out.errors.append(f"{f.rel}: {msg}")
                    record(f, None, None, "error", msg)
                    meter.file(f.rel, done=True)
                    continue
                status, stopped_at = "needs-tape", i
                break
            meter.file(f.rel)
            target = dest.joinpath(*f.rel.split("/"))
            tape_path = f"{tape_folder}/{f.rel}"
            try:
                if target.parent not in made:
                    try:
                        make_dirs(target.parent)
                    except OSError as e:
                        raise StepError("creating folder on tape", e) from e
                    made.add(target.parent)
                sha = _copy_hashing(f.path, target, buf, meter.add, cancelled)
            except InterruptedError:
                raise
            except (OSError, StepError) as e:
                if _is_disk_full(e):
                    status, stopped_at = "needs-tape", i
                    break
                msg = describe_error(e)
                out.errors.append(f"{f.rel}: {msg}")
                record(f, None, None, "error", msg)
                meter.file(f.rel, done=True)
                if out.copied == 0:
                    failures += 1
                    if failures >= FAIL_FAST:
                        status, stopped_at = "failed", i + 1
                        out.message = (f"Stopped: the first {FAIL_FAST} files all failed. "
                                       f"Last error: {msg}")
                        break
                continue
            free -= f.size
            since_check += f.size
            out.copied += 1
            out.copied_bytes += f.size
            record(f, sha, tape_path, "ok")
            written.append((f.rel, f.size, sha, tape_id, tape_path, "ok", ""))
            meter.file(f.rel, done=True)
    except InterruptedError:
        status, stopped_at = "cancelled", i
    finally:
        commit()

    if status in ("needs-tape", "failed"):
        rest = todo[stopped_at:]
        out.remaining_files, out.remaining_bytes = len(rest), sum(f.size for f in rest)

    if job.verify and written and status != "cancelled":
        ok, bad = verify_files(store, written, tape_root, run_id=run_id, tape_id=tape_id,
                               buffer_bytes=buffer_bytes, progress=progress, cancelled=cancelled)
        out.verified, out.verify_failed = ok, bad
        if cancelled():
            status = "cancelled"

    if status == "done" and (out.errors or out.verify_failed):
        status = "partial"
    out.status = status
    msg = {"needs-tape": f"Tape full: {out.remaining_files} files still to back up",
           "cancelled": "Cancelled", "failed": out.message}.get(status, "")
    store.finish_run(run_id, status, len(files), unchanged, msg)
    return out
