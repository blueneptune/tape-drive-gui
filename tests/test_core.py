import struct

import pytest

from tapegui.backend import scsi
from tapegui.backend.base import AlertSeverity
import json

from tapegui.backend.base import TapeError
from tapegui.backend.ltfs import CommandResult, LtfsManager, parse_drives
from tapegui.catalog import Catalog
from tapegui.config import Config
from tapegui.copier import copy_items, plan_copy


def log_page(code, params):
    body = b"".join(struct.pack(">HBB", c, 0, len(v)) + v for c, v in params)
    return bytes([code, 0]) + struct.pack(">H", len(body)) + body


def attr(aid, value, fmt=1):
    return struct.pack(">HBH", aid, fmt, len(value)) + value


def test_cdbs():
    assert scsi.cdb_log_sense(0x2E)[:3] == bytes([0x4D, 0, 0x6E])
    c = scsi.cdb_read_attribute(partition=1, first_attr=0x0400, alloc=0x1000)
    assert len(c) == 16 and c[0] == 0x8C and c[7] == 1
    assert c[8:10] == b"\x04\x00" and c[10:14] == b"\x00\x00\x10\x00"


def test_inquiry():
    data = bytearray(96)
    data[8:16] = b"IBM     "
    data[16:32] = b"ULT3580-HH6     "
    data[32:36] = b"J4D1"
    vpd = bytes([1, 0x80, 0, 10]) + b"10WT012345"
    d = scsi.parse_inquiry(bytes(data), vpd)
    assert (d.vendor, d.product, d.firmware, d.serial) == ("IBM", "ULT3580-HH6", "J4D1", "10WT012345")


def test_tape_alerts():
    page = log_page(0x2E, [(i, b"\x00") for i in range(1, 65)])
    assert scsi.parse_tape_alerts(page) == []
    page = log_page(0x2E, [(4, b"\x01"), (20, b"\x01"), (21, b"\x00")])
    alerts = scsi.parse_tape_alerts(page)
    assert [a.flag for a in alerts] == [4, 20]
    assert alerts[1].name == "Clean now" and alerts[1].severity is AlertSeverity.CRITICAL


def test_capacity_two_partitions():
    u32 = lambda n: n.to_bytes(4, "big")  # noqa: E731
    page = log_page(0x31, [(1, u32(30000)), (2, u32(1500000)), (3, u32(35000)), (4, u32(2270000))])
    cap, rem = scsi.parse_tape_capacity(page)
    assert cap == [35000, 2270000] and rem == [30000, 1500000]


def test_capacity_single_partition():
    u32 = lambda n: n.to_bytes(4, "big")  # noqa: E731
    cap, rem = scsi.parse_tape_capacity(log_page(0x31, [(1, u32(100)), (2, u32(0)),
                                                        (3, u32(2400000)), (4, u32(0))]))
    assert cap == [2400000] and rem == [100]


def test_mam_attributes():
    body = (attr(0x0003, (42).to_bytes(8, "big"), 0)
            + attr(0x0401, b"1A2B3C4D5E" + b" " * 22)
            + attr(0x0406, b"20210314")
            + attr(0x0408, b"\x00", 0)
            + attr(0x0806, b"ABC123L6" + b" " * 24)
            + attr(0x0800, b"IBM     ") + attr(0x0801, b"LTFS" + b" " * 28)
            + attr(0x0220, (9000).to_bytes(8, "big"), 0))
    data = struct.pack(">I", len(body)) + body
    c = scsi.cartridge_from_attributes(scsi.parse_attributes(data))
    assert c.serial == "1A2B3C4D5E" and c.barcode == "ABC123L6"
    assert c.load_count == 42 and c.lifetime_written_mib == 9000
    assert c.manufacture_date == "2021-03-14" and c.medium_type == "Data"
    assert c.application == "IBM LTFS"


def test_catalog_index_and_search(tmp_path):
    vol = tmp_path / "vol"
    (vol / "Photos" / "2019").mkdir(parents=True)
    (vol / "Photos" / "2019" / "beach_day.jpg").write_bytes(b"x" * 100)
    (vol / "notes.txt").write_text("hi")
    cat = Catalog(tmp_path / "c.db")
    assert cat.index_volume(str(vol), serial="S1", barcode="AAA001L6") == 2
    tapes = cat.tapes()
    assert len(tapes) == 1 and tapes[0].file_count == 2 and tapes[0].total_bytes == 102
    hits = cat.search("beach 2019")
    assert [h.path for h in hits] == ["Photos/2019/beach_day.jpg"] and hits[0].tape == "AAA001L6"
    assert cat.search("100%") == []          # LIKE wildcards are escaped
    # re-index replaces the file list instead of duplicating it
    (vol / "notes.txt").unlink()
    cat.index_volume(str(vol), serial="S1")
    assert cat.tapes()[0].file_count == 1 and cat.tapes()[0].barcode == "AAA001L6"
    cat.update_tape(tapes[0].id, "Photos A", "offsite")
    assert cat.tapes()[0].display_name == "Photos A"
    cat.delete_tape(tapes[0].id)
    assert cat.tapes() == [] and cat.search("beach") == []


def test_copy(tmp_path):
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "a.bin").write_bytes(b"a" * 5000)
    (src / "sub" / "b.bin").write_bytes(b"b" * 3)
    (src / "sub" / "empty").mkdir()
    dst = tmp_path / "dst"
    dst.mkdir()
    items, dirs = plan_copy([src], dst)
    seen = []
    res = copy_items(items, dirs, buffer_bytes=1024, progress=seen.append)
    assert res.copied == 2 and res.errors == [] and res.bytes == 5003
    assert (dst / "src" / "a.bin").read_bytes() == b"a" * 5000
    assert (dst / "src" / "sub" / "empty").is_dir()
    assert seen[-1].done_bytes == 5003
    res = copy_items(items, dirs)
    assert res.skipped == 2 and res.copied == 0


def test_copy_cancel_removes_partial(tmp_path):
    (tmp_path / "big").write_bytes(b"z" * 10000)
    items, dirs = plan_copy([tmp_path / "big"], tmp_path / "out")
    calls = {"n": 0}

    def cancelled():
        calls["n"] += 1
        return calls["n"] > 2
    with pytest.raises(InterruptedError):
        copy_items(items, dirs, buffer_bytes=1000, cancelled=cancelled)
    assert not (tmp_path / "out" / "big").exists()


def test_ltfs_build(tmp_path):
    cfg = Config(tmp_path / "s.json")
    cfg["ltfs_dir"] = "/opt/ltfs"
    m = LtfsManager(cfg)
    assert m.build("assign") == ["/opt/ltfs/LtfsCmdAssign.exe", "L", "<auto>"]
    assert m.build("assign", address="0.0.2.0")[-1] == "0.0.2.0"
    assert m.build("format", volume_name="BACKUP1")[-1] == "/N:BACKUP1"
    assert m.build("format")[1:] == ["L"]     # empty optional value is dropped


REAL_DRIVES_OUTPUT = """Assigned   Address      Serial                   Status
---------- ------------ ------------------------ --------------------
           0.0.2.0      10WT165426               RESET
"""


def test_parse_drives_real_output():
    d = parse_drives(REAL_DRIVES_OUTPUT)
    assert len(d) == 1
    assert (d[0].address, d[0].serial, d[0].status, d[0].assigned) == ("0.0.2.0", "10WT165426", "RESET", "")
    d = parse_drives("L          0.0.2.0      10WT165426               MOUNTED\n"
                     "           0.0.3.0      10WT999999               RESET")
    assert d[0].assigned == "L" and d[1].address == "0.0.3.0"


class FakeLtfs(LtfsManager):
    def __init__(self, config, drives_output):
        super().__init__(config)
        self.drives_output, self.ran = drives_output, []

    def _exec(self, action, argv, timeout=None):
        self.ran.append(argv)
        return CommandResult(argv, 0, self.drives_output if action == "drives" else "ok")


def test_assign_resolves_address(tmp_path):
    cfg = Config(tmp_path / "s.json")
    m = FakeLtfs(cfg, REAL_DRIVES_OUTPUT)
    res = m.run("assign")
    assert res.argv[1:] == ["L", "0.0.2.0"]
    assert m.run("load").argv[1:] == ["L"] and len(m.ran) == 3  # load needs no lookup

    two = REAL_DRIVES_OUTPUT + "           0.0.3.0      10WT999999               RESET\n"
    m = FakeLtfs(cfg, two)
    assert m.run("assign", drive_serial="10wt999999").argv[-1] == "0.0.3.0"
    with pytest.raises(TapeError, match="Several"):
        m.run("assign")
    cfg["ltfs_address"] = "1.2.3.4"
    assert m.run("assign").argv[-1] == "1.2.3.4"


def test_old_assign_default_is_upgraded(tmp_path):
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"ltfs_commands": {
        "assign": ["LtfsCmdAssign.exe", "{letter}", "{device_name}"],
        "load": ["Custom.exe", "{letter}"]}}))
    cfg = Config(path)
    assert cfg["ltfs_commands"]["assign"][-1] == "{address}"
    assert cfg["ltfs_commands"]["load"] == ["Custom.exe", "{letter}"]   # user edits kept
    assert "{address}" in path.read_text()


def test_folder_name_problem():
    from tapegui.ui.browse_tab import folder_name_problem
    assert folder_name_problem("Tax Records 2025") is None
    assert folder_name_problem("photos.2019") is None
    assert "contain" in folder_name_problem("a/b")
    assert "contain" in folder_name_problem('what?')
    assert "reserved" in folder_name_problem("con")
    assert "reserved" in folder_name_problem("LPT1.txt")
    assert "end with" in folder_name_problem("name.")
    assert folder_name_problem("") is not None
