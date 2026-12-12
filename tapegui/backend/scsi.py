"""Platform-independent SCSI command builders and response parsers.

Only byte-level logic lives here so it can be unit-tested on any OS and
ported 1:1 to Rust. The OS-specific code just ships CDBs to the drive.

References: SPC-4 (INQUIRY, LOG SENSE, READ ATTRIBUTE), SSC-4 (TapeAlert),
LTO SCSI reference (tape capacity log page 0x31).
"""
from __future__ import annotations

import struct

from .base import AlertSeverity, CartridgeInfo, DriveInfo, TapeAlert

# ---------------------------------------------------------------- CDBs


def cdb_inquiry(alloc: int = 96) -> bytes:
    return bytes([0x12, 0, 0, (alloc >> 8) & 0xFF, alloc & 0xFF, 0])


def cdb_inquiry_vpd(page: int, alloc: int = 255) -> bytes:
    return bytes([0x12, 0x01, page, (alloc >> 8) & 0xFF, alloc & 0xFF, 0])


def cdb_log_sense(page: int, alloc: int = 0x400) -> bytes:
    # PC = 01b (current cumulative values)
    return bytes([0x4D, 0, 0x40 | (page & 0x3F), 0, 0, 0, 0,
                  (alloc >> 8) & 0xFF, alloc & 0xFF, 0])


def cdb_read_attribute(partition: int = 0, first_attr: int = 0,
                       alloc: int = 0x2000) -> bytes:
    cdb = bytearray(16)
    cdb[0] = 0x8C           # READ ATTRIBUTE
    cdb[1] = 0x00           # service action: ATTRIBUTE VALUES
    cdb[7] = partition & 0xFF
    struct.pack_into(">H", cdb, 8, first_attr)
    struct.pack_into(">I", cdb, 10, alloc)
    return bytes(cdb)


# ---------------------------------------------------------------- parsers


def _ascii(b: bytes) -> str:
    return b.decode("ascii", errors="replace").strip("\x00 ").strip()


def parse_inquiry(data: bytes, serial_vpd: bytes | None = None) -> DriveInfo:
    info = DriveInfo()
    if len(data) >= 36:
        info.vendor = _ascii(data[8:16])
        info.product = _ascii(data[16:32])
        info.firmware = _ascii(data[32:36])
    if serial_vpd and len(serial_vpd) >= 4 and serial_vpd[1] == 0x80:
        n = serial_vpd[3]
        info.serial = _ascii(serial_vpd[4:4 + n])
    return info


def parse_log_params(data: bytes) -> dict[int, bytes]:
    """LOG SENSE response -> {parameter_code: value_bytes}."""
    if len(data) < 4:
        return {}
    page_len = struct.unpack_from(">H", data, 2)[0]
    end = min(len(data), 4 + page_len)
    out: dict[int, bytes] = {}
    i = 4
    while i + 4 <= end:
        code = struct.unpack_from(">H", data, i)[0]
        plen = data[i + 3]
        out[code] = bytes(data[i + 4:i + 4 + plen])
        i += 4 + plen
    return out


# SSC TapeAlert flags. Flags 40-48 are library/obsolete and omitted.
TAPE_ALERTS: dict[int, tuple[str, AlertSeverity]] = {
    1: ("Read warning", AlertSeverity.WARNING),
    2: ("Write warning", AlertSeverity.WARNING),
    3: ("Hard error", AlertSeverity.WARNING),
    4: ("Media error - copy data off this tape", AlertSeverity.CRITICAL),
    5: ("Read failure", AlertSeverity.CRITICAL),
    6: ("Write failure", AlertSeverity.CRITICAL),
    7: ("Media at end of life", AlertSeverity.WARNING),
    8: ("Not data grade media", AlertSeverity.WARNING),
    9: ("Cartridge is write-protected", AlertSeverity.CRITICAL),
    10: ("Media removal prevented", AlertSeverity.INFO),
    11: ("Cleaning cartridge loaded", AlertSeverity.INFO),
    12: ("Unsupported tape format", AlertSeverity.INFO),
    13: ("Recoverable mechanical cartridge failure", AlertSeverity.CRITICAL),
    14: ("Unrecoverable mechanical cartridge failure", AlertSeverity.CRITICAL),
    15: ("Cartridge memory chip failure", AlertSeverity.WARNING),
    16: ("Forced eject", AlertSeverity.CRITICAL),
    17: ("Read-only format", AlertSeverity.WARNING),
    18: ("Tape directory corrupted on load", AlertSeverity.WARNING),
    19: ("Media nearing end of life", AlertSeverity.INFO),
    20: ("Clean now", AlertSeverity.CRITICAL),
    21: ("Clean periodic", AlertSeverity.WARNING),
    22: ("Expired cleaning cartridge", AlertSeverity.CRITICAL),
    23: ("Invalid cleaning cartridge", AlertSeverity.CRITICAL),
    24: ("Retension requested", AlertSeverity.WARNING),
    25: ("Dual-port interface error", AlertSeverity.WARNING),
    26: ("Cooling fan failure", AlertSeverity.WARNING),
    27: ("Power supply failure", AlertSeverity.WARNING),
    28: ("Power consumption", AlertSeverity.WARNING),
    29: ("Drive maintenance required", AlertSeverity.WARNING),
    30: ("Hardware A failure", AlertSeverity.CRITICAL),
    31: ("Hardware B failure", AlertSeverity.CRITICAL),
    32: ("Interface problem", AlertSeverity.WARNING),
    33: ("Eject media", AlertSeverity.CRITICAL),
    34: ("Firmware download failed", AlertSeverity.WARNING),
    35: ("Drive humidity", AlertSeverity.WARNING),
    36: ("Drive temperature", AlertSeverity.WARNING),
    37: ("Drive voltage", AlertSeverity.WARNING),
    38: ("Predictive failure", AlertSeverity.CRITICAL),
    39: ("Diagnostics required", AlertSeverity.WARNING),
    49: ("Diminished native capacity", AlertSeverity.INFO),
    50: ("Lost statistics", AlertSeverity.WARNING),
    51: ("Tape directory invalid at unload", AlertSeverity.WARNING),
    52: ("Tape system area write failure", AlertSeverity.CRITICAL),
    53: ("Tape system area read failure", AlertSeverity.CRITICAL),
    54: ("No start of data", AlertSeverity.CRITICAL),
    55: ("Loading failure", AlertSeverity.CRITICAL),
    56: ("Unrecoverable unload failure", AlertSeverity.CRITICAL),
    57: ("Automation interface failure", AlertSeverity.CRITICAL),
    58: ("Firmware failure", AlertSeverity.WARNING),
    59: ("WORM integrity check failed", AlertSeverity.WARNING),
    60: ("WORM overwrite attempted", AlertSeverity.WARNING),
}


def parse_tape_alerts(data: bytes) -> list[TapeAlert]:
    alerts = []
    for code, val in sorted(parse_log_params(data).items()):
        if val and (val[0] & 0x01):
            name, sev = TAPE_ALERTS.get(code, (f"TapeAlert flag {code}", AlertSeverity.WARNING))
            alerts.append(TapeAlert(code, name, sev))
    return alerts


def parse_tape_capacity(data: bytes) -> tuple[list[int], list[int]]:
    """Log page 0x31 -> (capacity_mib per partition, remaining_mib per partition).

    Params: 1/2 = remaining p0/p1, 3/4 = maximum p0/p1, in MB (LTO reports
    1 MB = 2^20 bytes)."""
    p = {k: int.from_bytes(v, "big") for k, v in parse_log_params(data).items() if v}
    cap = [p.get(3, 0), p.get(4, 0)]
    rem = [p.get(1, 0), p.get(2, 0)]
    if cap[1] == 0 and rem[1] == 0:
        cap, rem = cap[:1], rem[:1]
    return cap, rem


def parse_attributes(data: bytes) -> dict[int, bytes]:
    """READ ATTRIBUTE response -> {attribute_id: value_bytes}."""
    if len(data) < 4:
        return {}
    avail = struct.unpack_from(">I", data, 0)[0]
    end = min(len(data), 4 + avail)
    out: dict[int, bytes] = {}
    i = 4
    while i + 5 <= end:
        attr_id, _fmt, alen = struct.unpack_from(">HBH", data, i)
        out[attr_id] = bytes(data[i + 5:i + 5 + alen])
        i += 5 + alen
    return out


MEDIUM_TYPES = {0x00: "Data", 0x01: "Cleaning", 0x80: "WORM"}


def cartridge_from_attributes(attrs: dict[int, bytes],
                              into: CartridgeInfo | None = None) -> CartridgeInfo:
    c = into or CartridgeInfo()

    def num(i: int) -> int | None:
        v = attrs.get(i)
        return int.from_bytes(v, "big") if v else None

    def txt(i: int) -> str:
        v = attrs.get(i)
        return _ascii(v) if v else ""

    c.serial = txt(0x0401) or c.serial
    c.manufacturer = txt(0x0400) or c.manufacturer
    d = txt(0x0406)
    if len(d) == 8 and d.isdigit():
        d = f"{d[:4]}-{d[4:6]}-{d[6:]}"
    c.manufacture_date = d or c.manufacture_date
    mt = num(0x0408)
    if mt is not None:
        c.medium_type = MEDIUM_TYPES.get(mt, f"0x{mt:02X}")
    c.barcode = txt(0x0806) or c.barcode
    c.user_label = attrs.get(0x0803, b"").decode("utf-8", "replace").strip("\x00 ") or c.user_label
    app = " ".join(x for x in (txt(0x0800), txt(0x0801), txt(0x0802)) if x)
    c.application = app or c.application
    c.load_count = num(0x0003) if 0x0003 in attrs else c.load_count
    c.lifetime_written_mib = num(0x0220) if 0x0220 in attrs else c.lifetime_written_mib
    c.lifetime_read_mib = num(0x0221) if 0x0221 in attrs else c.lifetime_read_mib
    return c
