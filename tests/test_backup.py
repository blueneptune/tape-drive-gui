import datetime as dt
import os
import time
from pathlib import Path

from tapegui.backup import (BackupJob, BackupStore, DEFAULT_EXCLUDES, is_excluded, run_backup,
                            scan_source, verify_run_on_tape)
from tapegui.catalog import Catalog

DAY1 = dt.datetime(2026, 12, 16, 9, 0)
DAY2 = dt.datetime(2026, 12, 17, 9, 0)


def make_src(root: Path):
    (root / "a").mkdir(parents=True)
    (root / "a" / "one.txt").write_bytes(b"1" * 1000)
    (root / "a" / "two.txt").write_bytes(b"2" * 2000)
    (root / "b.txt").write_bytes(b"b" * 500)
    (root / "Thumbs.db").write_bytes(b"x")
    (root / "cache").mkdir()
    (root / "cache" / "junk.bin").write_bytes(b"j" * 100)


def setup(tmp_path, capacity=10**12, verify=True):
    src, tape = tmp_path / "src", tmp_path / "tape"
    make_src(src)
    tape.mkdir()
    cat = Catalog(tmp_path / "c.db")
    store = BackupStore(cat)
    job = BackupJob(0, "Docs", str(src), "Docs", DEFAULT_EXCLUDES + ["cache"], verify)
    job.id = store.save_job(job)
    tid = cat.ensure_tape(serial="S1", volume_name="V1")

    def usage():
        used = sum(p.stat().st_size for p in tape.rglob("*") if p.is_file())
        return capacity, capacity - used
    return src, tape, cat, store, job, tid, usage


def test_excludes():
    pats = DEFAULT_EXCLUDES + ["cache", "a/skip/*"]
    assert is_excluded("Thumbs.db", pats) and is_excluded("x/THUMBS.DB", pats)
    assert is_excluded("cache", pats) and is_excluded("a/skip/f", pats)
    assert is_excluded("~$doc.docx", pats) and not is_excluded("a/keep.txt", pats)


def test_scan_and_incremental(tmp_path):
    src, tape, cat, store, job, tid, usage = setup(tmp_path)
    files, problems = scan_source(str(src), job.excludes)
    assert [f.rel for f in files] == ["a/one.txt", "a/two.txt", "b.txt"] and not problems

    out = run_backup(store, job, tape_id=tid, tape_root=str(tape), usage=usage, now=DAY1)
    assert out.status == "done" and out.copied == 3 and out.verified == 3
    assert (tape / "Docs" / "2026-12-16" / "a" / "one.txt").read_bytes() == b"1" * 1000
    assert not (tape / "Docs" / "2026-12-16" / "Thumbs.db").exists()

    # nothing changed: an empty dated run
    out = run_backup(store, job, tape_id=tid, tape_root=str(tape), usage=usage, now=DAY1)
    assert out.copied == 0 and out.unchanged == 3

    # change one, add one -> only those, in a new dated folder
    (src / "b.txt").write_bytes(b"B" * 600)
    (src / "a" / "new.txt").write_bytes(b"n")
    out = run_backup(store, job, tape_id=tid, tape_root=str(tape), usage=usage, now=DAY2)
    assert out.copied == 2 and out.folder == "Docs/2026-12-17"
    assert sorted(p.name for p in (tape / "Docs" / "2026-12-17").rglob("*.txt")) == ["b.txt", "new.txt"]
    runs = store.runs(job.id)
    assert [r.files for r in runs] == [2, 0, 3] and runs[-1].verified == 3


def test_tape_full_then_continue(tmp_path):
    src, tape, cat, store, job, tid, usage = setup(tmp_path, verify=False)
    import tapegui.backup as b
    reserve = b.min_reserve(0)
    small = lambda: (reserve + 2500, reserve + 2500 - sum(  # noqa: E731
        p.stat().st_size for p in tape.rglob("*") if p.is_file()))
    out = run_backup(store, job, tape_id=tid, tape_root=str(tape), usage=small, now=DAY1)
    # a/one (1000) fits; a/two (2000) doesn't
    assert out.status == "needs-tape" and out.copied == 1 and out.remaining_files == 2
    assert store.unfinished_run(job.id).id == out.run_id

    tape2 = tmp_path / "tape2"
    tape2.mkdir()
    tid2 = cat.ensure_tape(serial="S2")
    out2 = run_backup(store, job, tape_id=tid2, tape_root=str(tape2), run_id=out.run_id,
                      usage=lambda: (10**12, 10**12), now=DAY2)
    assert out2.status == "done" and out2.copied == 2 and out2.unchanged == 1
    assert (tape2 / "Docs" / "2026-12-16" / "a" / "two.txt").exists()   # same run folder name
    run = store.runs(job.id)[0]
    assert run.files == 3 and sorted(run.tapes) == sorted([tid, tid2]) and run.status == "done"

    # removing a tape from the catalog forgets what it held -> backed up again next time
    cat.delete_tape(tid)
    out3 = run_backup(store, job, tape_id=tid2, tape_root=str(tape2), usage=lambda: (10**12, 10**12),
                      now=DAY2)
    assert out3.copied == 1


def test_verify_detects_damage(tmp_path):
    src, tape, cat, store, job, tid, usage = setup(tmp_path, verify=False)
    out = run_backup(store, job, tape_id=tid, tape_root=str(tape), usage=usage, now=DAY1)
    (tape / "Docs" / "2026-12-16" / "b.txt").write_bytes(b"corrupt")
    ok, bad, elsewhere = verify_run_on_tape(store, out.run_id, tid, str(tape))
    assert ok == 2 and len(bad) == 1 and "b.txt" in bad[0] and elsewhere == 0
    # the damaged file no longer counts as backed up
    out2 = run_backup(store, job, tape_id=tid, tape_root=str(tape), usage=usage, now=DAY2)
    assert out2.copied == 1


def test_unreadable_file_is_reported(tmp_path, monkeypatch):
    src, tape, cat, store, job, tid, usage = setup(tmp_path)
    import tapegui.backup as b
    real = b._copy_hashing

    def flaky(srcp, *a, **k):
        if srcp.endswith("b.txt"):
            raise PermissionError(13, "Permission denied")
        return real(srcp, *a, **k)
    monkeypatch.setattr(b, "_copy_hashing", flaky)
    out = run_backup(store, job, tape_id=tid, tape_root=str(tape), usage=usage, now=DAY1)
    assert out.status == "partial" and out.copied == 2 and "b.txt" in out.errors[0]
    assert store.runs(job.id)[0].errors == 1


def test_catalog_restore_keeps_backup_tables(tmp_path):
    src, tape, cat, store, job, tid, usage = setup(tmp_path)
    run_backup(store, job, tape_id=tid, tape_root=str(tape), usage=usage, now=DAY1)
    bk = cat.backup_to(tmp_path / "bk.db")
    store.delete_job(job.id)
    assert store.jobs() == []
    cat.restore_from(bk)
    assert [j.name for j in store.jobs()] == ["Docs"] and store.runs(store.jobs()[0].id)[0].files == 3


def ltfs_like_mkdir(real):
    """Like the IBM LTFS driver: a missing parent gives 'The parameter is incorrect', not ENOENT."""
    def fake(path, *a, **k):
        if not os.path.isdir(os.path.dirname(os.fspath(path))):
            raise OSError(22, "The parameter is incorrect")
        return real(path, *a, **k)
    return fake


def test_folders_created_top_down_on_ltfs_like_driver(tmp_path, monkeypatch):
    src, tape, cat, store, job, tid, usage = setup(tmp_path)
    monkeypatch.setattr(os, "mkdir", ltfs_like_mkdir(os.mkdir))
    import pytest
    with pytest.raises(OSError):                     # the shortcut that broke on the real drive
        (tape / "x" / "y").mkdir(parents=True, exist_ok=True)
    out = run_backup(store, job, tape_id=tid, tape_root=str(tape), usage=usage, now=DAY1)
    assert out.status == "done" and out.copied == 3, out.errors
    assert (tape / "Docs" / "2026-12-16" / "a" / "two.txt").exists()


def test_browse_copy_on_ltfs_like_driver(tmp_path, monkeypatch):
    from tapegui.copier import copy_items, plan_copy
    src = tmp_path / "src"
    make_src(src)
    dest = tmp_path / "tape" / "deep" / "er"
    monkeypatch.setattr(os, "mkdir", ltfs_like_mkdir(os.mkdir))
    items, dirs = plan_copy([str(src)], dest)
    res = copy_items(items, dirs)
    assert not res.errors and (dest / "src" / "a" / "one.txt").exists()


def test_stops_early_when_every_file_fails(tmp_path, monkeypatch):
    src, tape, cat, store, job, tid, usage = setup(tmp_path)
    import tapegui.backup as b
    monkeypatch.setattr(b, "FAIL_FAST", 2)

    def broken(path):
        raise OSError(22, "The parameter is incorrect")
    monkeypatch.setattr(b, "make_dirs", broken)
    out = run_backup(store, job, tape_id=tid, tape_root=str(tape), usage=usage, now=DAY1)
    assert out.status == "failed" and out.copied == 0 and len(out.errors) == 2
    assert "creating folder on tape: The parameter is incorrect" in out.errors[0]
    assert "first 2 files all failed" in out.message and out.remaining_files == 1
    run = store.runs(job.id)[0]
    assert run.status == "failed" and "Last error" in run.message
    # nothing is recorded as backed up, so the next run tries them all again
    monkeypatch.undo()
    out2 = run_backup(store, job, tape_id=tid, tape_root=str(tape), usage=usage, now=DAY2)
    assert out2.copied == 3


def test_verify_update_uses_index(tmp_path):
    """Saving verify results must look rows up by path, not scan the whole run:
    a full LTO-6 run has ~800k files and the scan made it take days."""
    from contextlib import closing
    cat = Catalog(tmp_path / "c.db")
    with closing(cat._conn()) as c:
        plan = " ".join(str(r) for r in c.execute(
            "EXPLAIN QUERY PLAN UPDATE backup_files SET status=?, message=? WHERE run_id=? AND tape_id=? "
            "AND tape_path=?", ("verified", "", 1, 1, "a/b")))
    assert "backup_files_tape_path" in plan
