"""Try each step a backup takes, one by one, and report which one fails.

    uv run python tools/diagnose_backup.py "Z:\\Photos"            # tape at L:
    uv run python tools/diagnose_backup.py "\\\\nas\\share\\Photos" M   # tape at M:

Reads from the source only. On the tape it creates a tiny _tapegui_test folder
and deletes it again (a few KB of tape; LTFS never gives deleted space back).
Paste the whole output when asking for help.
"""
from __future__ import annotations

import ctypes
import os
import platform
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def step(name, fn):
    try:
        r = fn()
        print(f"OK    {name} -> {r}")
        return r
    except Exception as e:  # noqa: BLE001 - we want to see everything
        print(f"FAIL  {name} -> {e!r}")
        return None


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    src = sys.argv[1]
    tape = (sys.argv[2].rstrip(":\\/") if len(sys.argv) > 2 else "L") + ":\\"
    print("Python", sys.version.split()[0], "|", platform.platform())
    if sys.platform == "win32":
        print("Running as administrator:", bool(ctypes.windll.shell32.IsUserAnAdmin()))
    print("Source:", repr(src), "| Tape:", tape)
    print()

    step("stat source", lambda: os.stat(src).st_mode)
    step("os.path.isdir", lambda: os.path.isdir(src))
    step("Path.is_dir", lambda: Path(src).is_dir())
    step("list source", lambda: [e.name for e in os.scandir(src)][:10])

    from tapegui.backup import DEFAULT_EXCLUDES, scan_source
    res = None
    try:
        res = scan_source(src, DEFAULT_EXCLUDES)
        print(f"OK    scan whole source -> {len(res[0]):,} files, {len(res[1])} unreadable items")
    except Exception as e:  # noqa: BLE001
        print(f"FAIL  scan whole source -> {e!r}")
    files, problems = res if res else ([], [])
    for p in problems[:10]:
        print("      problem:", p)
    if files:
        f = files[0]
        print("      first file:", f.path, f.size, "bytes")

        def rd():
            with open(f.path, "rb", buffering=0) as fh:
                return fh.readinto(bytearray(8 << 20))
        step("read 8 MB of first file", rd)
        step("stat first file", lambda: os.stat(f.path))

    print()
    step("tape free space", lambda: shutil.disk_usage(tape))
    test_root = os.path.join(tape, "_tapegui_test")
    t = os.path.join(test_root, "2026-12-29", "sub")
    step("mkdir on tape", lambda: os.makedirs(t, exist_ok=True) or t)
    # The shortcut the first backup version used; the LTFS driver is expected to refuse it.
    step("Path.mkdir(parents=True) on tape (expected to FAIL on LTFS)",
         lambda: Path(test_root, "deep", "er").mkdir(parents=True, exist_ok=True))
    from tapegui.copier import make_dirs
    step("make_dirs on tape (what backups use now)",
         lambda: make_dirs(Path(test_root, "deep2", "er")) or "created")

    def wr():
        p = os.path.join(t, "x.bin")
        with open(p, "wb", buffering=0) as fh:
            fh.write(b"x" * 1024)
        return p
    p = step("write on tape", wr)
    if p and files:
        s = os.stat(files[0].path)
        step("copy file times to tape", lambda: os.utime(p, ns=(s.st_atime_ns, s.st_mtime_ns)))
    if os.path.exists(test_root):
        step("clean up", lambda: shutil.rmtree(test_root) or "removed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
