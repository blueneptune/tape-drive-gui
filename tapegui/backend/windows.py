"""Windows tape backend: Win32 tape API + IOCTL_SCSI_PASS_THROUGH_DIRECT.

Works with both the Microsoft tape class driver and the IBM tape driver,
which both expose the drive as \\\\.\\TapeN.

Notes
-----
* SCSI pass-through (health, cartridge memory, capacity) normally requires
  running as Administrator. Basic Win32 tape ops may work without it.
* Tape devices are exclusive. While IBM LTFS has the drive assigned, opening
  it fails with a sharing violation; that is reported as DriveState.IN_USE.
* The handle is opened per operation and closed right away so this app never
  blocks LTFS from grabbing the drive.
"""
from __future__ import annotations

import ctypes
import sys
from contextlib import contextmanager

from . import scsi
from .base import (CartridgeInfo, DriveState, DriveStatus, TapeBackend,
                   TapeError)

c_u8, c_u16, c_u32, c_i64 = ctypes.c_ubyte, ctypes.c_ushort, ctypes.c_uint32, ctypes.c_int64
HANDLE = ctypes.c_void_p

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

ERROR_FILE_NOT_FOUND = 2
ERROR_PATH_NOT_FOUND = 3
ERROR_ACCESS_DENIED = 5
ERROR_WRITE_PROTECT = 19
ERROR_NOT_READY = 21
ERROR_SHARING_VIOLATION = 32
ERROR_BUSY = 170
ERROR_MEDIA_CHANGED = 1110
ERROR_BUS_RESET = 1111
ERROR_NO_MEDIA_IN_DRIVE = 1112

TAPE_LOAD, TAPE_UNLOAD = 0, 1
TAPE_REWIND = 0
TAPE_ERASE_SHORT, TAPE_ERASE_LONG = 0, 1
GET_TAPE_MEDIA_INFORMATION = 0
TAPE_LOGICAL_POSITION = 1

IOCTL_SCSI_PASS_THROUGH_DIRECT = 0x4D014
SCSI_IOCTL_DATA_OUT, SCSI_IOCTL_DATA_IN = 0, 1


class SCSI_PASS_THROUGH_DIRECT(ctypes.Structure):
    _fields_ = [
        ("Length", c_u16), ("ScsiStatus", c_u8), ("PathId", c_u8),
        ("TargetId", c_u8), ("Lun", c_u8), ("CdbLength", c_u8),
        ("SenseInfoLength", c_u8), ("DataIn", c_u8),
        ("DataTransferLength", c_u32), ("TimeOutValue", c_u32),
        ("DataBuffer", ctypes.c_void_p), ("SenseInfoOffset", c_u32),
        ("Cdb", c_u8 * 16),
    ]


class SPTD_WITH_SENSE(ctypes.Structure):
    _fields_ = [("sptd", SCSI_PASS_THROUGH_DIRECT), ("filler", c_u32),
                ("sense", c_u8 * 32)]


class TAPE_GET_MEDIA_PARAMETERS(ctypes.Structure):
    _fields_ = [("Capacity", c_i64), ("Remaining", c_i64),
                ("BlockSize", c_u32), ("PartitionCount", c_u32),
                ("WriteProtected", c_u8)]


_k32 = None


def _kernel32():
    global _k32
    if _k32 is None:
        if sys.platform != "win32":
            raise TapeError("The Windows tape backend only runs on Windows (use --mock to try the UI)")
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateFileW.argtypes = [ctypes.c_wchar_p, c_u32, c_u32, ctypes.c_void_p, c_u32, c_u32, HANDLE]
        k.CreateFileW.restype = HANDLE
        k.CloseHandle.argtypes = [HANDLE]
        k.GetTapeStatus.argtypes = [HANDLE]
        k.GetTapeStatus.restype = c_u32
        k.PrepareTape.argtypes = [HANDLE, c_u32, ctypes.c_int]
        k.PrepareTape.restype = c_u32
        k.SetTapePosition.argtypes = [HANDLE, c_u32, c_u32, c_u32, c_u32, ctypes.c_int]
        k.SetTapePosition.restype = c_u32
        k.EraseTape.argtypes = [HANDLE, c_u32, ctypes.c_int]
        k.EraseTape.restype = c_u32
        k.GetTapeParameters.argtypes = [HANDLE, c_u32, ctypes.POINTER(c_u32), ctypes.c_void_p]
        k.GetTapeParameters.restype = c_u32
        k.GetTapePosition.argtypes = [HANDLE, c_u32, ctypes.POINTER(c_u32),
                                      ctypes.POINTER(c_u32), ctypes.POINTER(c_u32)]
        k.GetTapePosition.restype = c_u32
        k.DeviceIoControl.argtypes = [HANDLE, c_u32, ctypes.c_void_p, c_u32, ctypes.c_void_p,
                                      c_u32, ctypes.POINTER(c_u32), ctypes.c_void_p]
        k.DeviceIoControl.restype = ctypes.c_int
        _k32 = k
    return _k32


def _winerr(code: int) -> str:
    return f"{ctypes.FormatError(code).strip()} (error {code})" if sys.platform == "win32" else f"error {code}"


class _OpenError(Exception):
    def __init__(self, code: int):
        self.code = code


@contextmanager
def _open(device: str):
    k = _kernel32()
    h = k.CreateFileW(device, GENERIC_READ | GENERIC_WRITE, 0, None, OPEN_EXISTING, 0, None)
    if h is None or h == INVALID_HANDLE_VALUE:
        raise _OpenError(ctypes.get_last_error())
    try:
        yield h
    finally:
        k.CloseHandle(h)


def _check(rc: int, what: str):
    if rc != 0:
        raise TapeError(f"{what} failed: {_winerr(rc)}")


def scsi_in(h, cdb: bytes, alloc: int, timeout_s: int = 60) -> bytes | None:
    """Run a data-in SCSI command. Returns data, or None on CHECK CONDITION."""
    k = _kernel32()
    buf = ctypes.create_string_buffer(alloc)
    s = SPTD_WITH_SENSE()
    s.sptd.Length = ctypes.sizeof(SCSI_PASS_THROUGH_DIRECT)
    s.sptd.CdbLength = len(cdb)
    s.sptd.SenseInfoLength = len(s.sense)
    s.sptd.DataIn = SCSI_IOCTL_DATA_IN
    s.sptd.DataTransferLength = alloc
    s.sptd.TimeOutValue = timeout_s
    s.sptd.DataBuffer = ctypes.cast(buf, ctypes.c_void_p)
    s.sptd.SenseInfoOffset = SPTD_WITH_SENSE.sense.offset
    for i, b in enumerate(cdb):
        s.sptd.Cdb[i] = b
    returned = c_u32(0)
    ok = k.DeviceIoControl(h, IOCTL_SCSI_PASS_THROUGH_DIRECT, ctypes.byref(s), ctypes.sizeof(s),
                           ctypes.byref(s), ctypes.sizeof(s), ctypes.byref(returned), None)
    if not ok:
        raise TapeError(f"SCSI pass-through failed: {_winerr(ctypes.get_last_error())}")
    if s.sptd.ScsiStatus != 0:
        return None
    return buf.raw[:s.sptd.DataTransferLength]


class WindowsTapeBackend(TapeBackend):

    def list_devices(self) -> list[str]:
        found = []
        for n in range(8):
            dev = rf"\\.\Tape{n}"
            try:
                with _open(dev):
                    pass
                found.append(dev)
            except _OpenError as e:
                if e.code not in (ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND):
                    found.append(dev)  # exists, but busy / no permission
        return found or [r"\\.\Tape0"]

    def status(self, device: str) -> DriveStatus:
        k = _kernel32()
        try:
            with _open(device) as h:
                return self._status(k, h, device)
        except _OpenError as e:
            state = {
                ERROR_FILE_NOT_FOUND: DriveState.NOT_FOUND,
                ERROR_PATH_NOT_FOUND: DriveState.NOT_FOUND,
                ERROR_SHARING_VIOLATION: DriveState.IN_USE,
                ERROR_BUSY: DriveState.IN_USE,
                ERROR_ACCESS_DENIED: DriveState.ACCESS_DENIED,
            }.get(e.code, DriveState.ERROR)
            return DriveStatus(device, state, _winerr(e.code))

    def _status(self, k, h, device: str) -> DriveStatus:
        st = DriveStatus(device, DriveState.READY)
        notes = []

        try:
            inq = scsi_in(h, scsi.cdb_inquiry(), 96)
            vpd = scsi_in(h, scsi.cdb_inquiry_vpd(0x80), 255)
            if inq:
                st.drive = scsi.parse_inquiry(inq, vpd)
        except TapeError as e:
            notes.append(f"No SCSI pass-through ({e}); run as Administrator for health info")

        rc = k.GetTapeStatus(h)
        if rc in (ERROR_MEDIA_CHANGED, ERROR_BUS_RESET):
            rc = k.GetTapeStatus(h)
        if rc == ERROR_NO_MEDIA_IN_DRIVE:
            st.state = DriveState.NO_MEDIA
        elif rc == ERROR_NOT_READY:
            st.state = DriveState.NOT_READY
        elif rc != 0:
            st.state = DriveState.ERROR
            notes.append(_winerr(rc))

        # TapeAlert is meaningful with or without a tape (e.g. "clean now").
        if st.drive is not None:
            try:
                data = scsi_in(h, scsi.cdb_log_sense(0x2E), 0x400)
                if data:
                    st.alerts = scsi.parse_tape_alerts(data)
            except TapeError:
                pass

        if st.state == DriveState.READY:
            st.cartridge = self._cartridge(k, h, st.drive is not None)
            part, lo, hi = c_u32(), c_u32(), c_u32()
            if k.GetTapePosition(h, TAPE_LOGICAL_POSITION, ctypes.byref(part),
                                 ctypes.byref(lo), ctypes.byref(hi)) == 0:
                st.position_block = (hi.value << 32) | lo.value

        st.message = "; ".join(notes)
        return st

    def _cartridge(self, k, h, have_scsi: bool) -> CartridgeInfo:
        c = CartridgeInfo()
        mp = TAPE_GET_MEDIA_PARAMETERS()
        size = c_u32(ctypes.sizeof(mp))
        if k.GetTapeParameters(h, GET_TAPE_MEDIA_INFORMATION, ctypes.byref(size), ctypes.byref(mp)) == 0:
            c.write_protected = bool(mp.WriteProtected)
            c.partitions = mp.PartitionCount or 1
            c.capacity_mib = [mp.Capacity >> 20]
            c.remaining_mib = [mp.Remaining >> 20]
        if have_scsi:
            try:
                data = scsi_in(h, scsi.cdb_read_attribute(0), 0x2000)
                if data:
                    scsi.cartridge_from_attributes(scsi.parse_attributes(data), c)
                data = scsi_in(h, scsi.cdb_log_sense(0x31), 0x100)
                if data:
                    cap, rem = scsi.parse_tape_capacity(data)
                    if any(cap):
                        c.capacity_mib, c.remaining_mib = cap, rem
            except TapeError:
                pass
        return c

    # ------------------------------------------------------------ operations

    def _op(self, device: str, what: str, fn):
        try:
            with _open(device) as h:
                _check(fn(_kernel32(), h), what)
        except _OpenError as e:
            if e.code == ERROR_SHARING_VIOLATION:
                raise TapeError(f"{what}: drive is in use (unassign it in LTFS first)") from None
            raise TapeError(f"{what}: cannot open {device}: {_winerr(e.code)}") from None

    def load(self, device: str) -> None:
        self._op(device, "Load", lambda k, h: k.PrepareTape(h, TAPE_LOAD, False))

    def eject(self, device: str) -> None:
        self._op(device, "Eject", lambda k, h: k.PrepareTape(h, TAPE_UNLOAD, False))

    def rewind(self, device: str) -> None:
        self._op(device, "Rewind", lambda k, h: k.SetTapePosition(h, TAPE_REWIND, 0, 0, 0, False))

    def erase(self, device: str, long: bool = False) -> None:
        def do(k, h):
            rc = k.SetTapePosition(h, TAPE_REWIND, 0, 0, 0, False)
            if rc:
                return rc
            return k.EraseTape(h, TAPE_ERASE_LONG if long else TAPE_ERASE_SHORT, False)
        self._op(device, "Erase", do)
