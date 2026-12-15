"""Create (or remove) Windows shortcuts to launch the GUI with its icon.

    uv run tapegui --install-shortcuts     # Desktop + Start menu
    uv run tapegui --remove-shortcuts

The shortcuts start .venv\\Scripts\\tapegui-w.exe (no console window), are set
to "Run as administrator" (SCSI health and cartridge info need it), and carry
the same AppUserModelID the running app sets, so a pinned taskbar button and the
open window stay one button with this icon.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

APP_ID = "TapeGUI.TapeDriveManager"
LINK_NAME = "Tape Drive Manager.lnk"
ICON = Path(__file__).resolve().parent / "assets" / "tapegui.ico"

# PowerShell: make the .lnk with WScript.Shell, stamp the AppUserModelID via
# IPropertyStore (best effort), then set the "Run as administrator" flag
# (byte 0x15, bit 0x20 of the link header).
_PS = r"""
param([string]$Target, [string]$Arguments, [string]$WorkDir, [string]$Icon,
      [string]$AppId, [string]$Name, [string]$Mode)
$ErrorActionPreference = 'Stop'
$places = @([Environment]::GetFolderPath('Desktop'),
            (Join-Path ([Environment]::GetFolderPath('Programs')) ''))
if ($Mode -eq 'remove') {
    foreach ($d in $places) {
        $p = Join-Path $d $Name
        if (Test-Path -LiteralPath $p) { Remove-Item -LiteralPath $p; "removed $p" }
    }
    exit 0
}
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
[ComImport, Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IPropertyStore {
    void GetCount(out uint c);
    void GetAt(uint i, out PropertyKey k);
    void GetValue(ref PropertyKey k, out PropVariant v);
    void SetValue(ref PropertyKey k, ref PropVariant v);
    void Commit();
}
[StructLayout(LayoutKind.Sequential, Pack = 4)]
public struct PropertyKey { public Guid fmtid; public uint pid; }
[StructLayout(LayoutKind.Explicit)]
public struct PropVariant { [FieldOffset(0)] public ushort vt; [FieldOffset(8)] public IntPtr p; }
[ComImport, Guid("0000010b-0000-0000-C000-000000000046"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IPersistFile {
    void GetClassID(out Guid g);
    [PreserveSig] int IsDirty();
    void Load([MarshalAs(UnmanagedType.LPWStr)] string f, uint mode);
    void Save([MarshalAs(UnmanagedType.LPWStr)] string f, [MarshalAs(UnmanagedType.Bool)] bool remember);
    void SaveCompleted([MarshalAs(UnmanagedType.LPWStr)] string f);
    void GetCurFile(out IntPtr f);
}
[ComImport, Guid("00021401-0000-0000-C000-000000000046")]
class CShellLink {}
public static class TapeGuiLink {
    public static void SetAppId(string path, string id) {
        object link = new CShellLink();
        ((IPersistFile)link).Load(path, 2);
        IPropertyStore store = (IPropertyStore)link;
        PropertyKey key = new PropertyKey();
        key.fmtid = new Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3");
        key.pid = 5;
        PropVariant v = new PropVariant();
        v.vt = 31;
        v.p = Marshal.StringToCoTaskMemUni(id);
        try { store.SetValue(ref key, ref v); store.Commit(); ((IPersistFile)link).Save(path, true); }
        finally { Marshal.FreeCoTaskMem(v.p); Marshal.ReleaseComObject(link); }
    }
}
'@
$shell = New-Object -ComObject WScript.Shell
foreach ($d in $places) {
    $p = Join-Path $d $Name
    $s = $shell.CreateShortcut($p)
    $s.TargetPath = $Target
    $s.Arguments = $Arguments.Trim()
    $s.WorkingDirectory = $WorkDir
    $s.IconLocation = "$Icon,0"
    $s.Description = 'LTO tape drive manager'
    $s.Save()
    try { [TapeGuiLink]::SetAppId($p, $AppId) }
    catch { "note: could not set taskbar AppUserModelID on ${p}: $($_.Exception.Message)" }
    $b = [IO.File]::ReadAllBytes($p)
    $b[0x15] = $b[0x15] -bor 0x20
    [IO.File]::WriteAllBytes($p, $b)
    "created $p"
}
"""


def launcher() -> tuple[str, str]:
    """(target, arguments) for the windowless launcher in this environment."""
    scripts = Path(sys.executable).resolve().parent
    exe = scripts / "tapegui-w.exe"
    if exe.exists():
        return str(exe), ""
    pyw = scripts / "pythonw.exe"
    return str(pyw if pyw.exists() else Path(sys.executable)), "-m tapegui"


def project_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def set_process_app_id() -> None:
    """Group the window under our AppUserModelID so the taskbar shows our icon, not Python's."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except Exception:  # noqa: BLE001
        pass


def run(mode: str = "install") -> int:
    if sys.platform != "win32":
        print("Shortcuts are only made on Windows.", file=sys.stderr)
        return 1
    target, args = launcher()
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "tapegui-shortcut.ps1"
        script.write_text(_PS, encoding="utf-8-sig")
        cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script),
               "-Target", target, "-Arguments", args or " ", "-WorkDir", str(project_dir()),
               "-Icon", str(ICON), "-AppId", APP_ID, "-Name", LINK_NAME, "-Mode", mode]
        proc = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    out = (proc.stdout + proc.stderr).strip()
    if out:
        print(out)
    if proc.returncode == 0 and mode == "install":
        print("\nDouble-click 'Tape Drive Manager' on the Desktop or in the Start menu.\n"
              "To pin it: right-click the Start menu entry > Pin to taskbar.\n"
              "After 'git pull', run 'uv sync' (or run.bat once) to pick up new dependencies.")
    return proc.returncode


if __name__ == "__main__":
    sys.exit(run(sys.argv[1] if len(sys.argv) > 1 else "install"))
