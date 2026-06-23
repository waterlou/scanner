"""Unit tests for the canon_dr protocol module.

These don't need a real scanner — they verify that the SCSI command
builders produce the byte sequences expected by the SANE canon_dr
backend. Useful for catching regressions when the protocol layer is
touched.
"""

import struct
import sys
from pathlib import Path

# Allow running this file directly (`python tests/test_canon_dr.py`) without
# the package being installed.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scanner_cli.canon_dr import protocol as P
from scanner_cli.canon_dr.usb import _wrap_header, PKT_TYPE_CMD, PKT_FLAG_CMD


def test_standard_opcodes():
    assert P.cdb_inquiry(36)[0] == 0x12
    assert P.cdb_test_unit_ready()[0] == 0x00
    assert P.cdb_reserve_unit()[0] == 0x16
    assert P.cdb_release_unit()[0] == 0x17
    assert P.cdb_scan(2)[0] == 0x1B
    assert P.cdb_set_window(0x30)[0] == 0x24
    assert P.cdb_read_image(0x10000)[0] == 0x28
    assert P.cdb_object_position(P.OP_FEED)[0] == 0x31
    assert P.cdb_cancel()[0] == 0xD8
    assert P.cdb_cor_cal_v3()[0] == 0xE1
    print("standard opcodes OK")


def test_cdb_lengths():
    """All CDBs should be exactly 12 bytes (SCSI standard CDB size used
    by Canon's 12-byte USB transport)."""
    for cdb in (
        P.cdb_inquiry(36),
        P.cdb_test_unit_ready(),
        P.cdb_reserve_unit(),
        P.cdb_release_unit(),
        P.cdb_scan(1),
        P.cdb_set_window(0),
        P.cdb_read_image(0),
        P.cdb_object_position(0),
        P.cdb_cancel(),
        P.cdb_cor_cal_v3(),
    ):
        assert len(cdb) == 12, f"CDB length: {len(cdb)}"
    print("cdb lengths OK")


def test_object_position_bits():
    """OBJECT_POSITION has OP_autofeed at byte 1, bits 0-2."""
    feed = P.cdb_object_position(P.OP_FEED)
    discharge = P.cdb_object_position(P.OP_DISCHARGE)
    assert feed[1] & 0x07 == 0x01
    assert discharge[1] & 0x07 == 0x00
    print("object_position OK")


def test_window_descriptor_size():
    """Window descriptors are 0x2C bytes (matches SW_desc_len)."""
    d = P.build_window_desc(
        wid=0, x_res=300, y_res=300, ul_x=0, ul_y=0,
        width=8 * P.DPI_1200, length=11 * P.DPI_1200,
        composition=P.WD_COMP_COLOR, bits_per_pixel=8,
        compress_type=P.WD_CMP_JPEG, compress_arg=5,
    )
    assert len(d) == 0x2C
    # width and length should be encoded as 4-byte big-endian integers
    width = struct.unpack(">I", d[0x0E:0x12])[0]
    length = struct.unpack(">I", d[0x12:0x16])[0]
    assert width == 8 * P.DPI_1200
    assert length == 11 * P.DPI_1200
    # JPEG compression
    assert d[0x20] == P.WD_CMP_JPEG
    assert d[0x21] == 5
    # P-215 reserved byte
    assert d[0x2A] == 0x88
    print("window desc OK")


def test_set_window_wire_format():
    """encode_set_window should produce a 12-byte CDB with opcode 0x24
    and a payload with the descriptor embedded."""
    d = P.build_window_desc(
        wid=0, x_res=300, y_res=300, ul_x=0, ul_y=0,
        width=8 * P.DPI_1200, length=11 * P.DPI_1200,
        composition=P.WD_COMP_COLOR, bits_per_pixel=8,
    )
    cdb, payload = P.encode_set_window(d)
    assert len(cdb) == 12
    assert cdb[0] == 0x24
    # The descriptor should appear somewhere in the payload
    assert d in payload
    print("set_window wire format OK")


def test_usb_header():
    """12-byte header: byte 0 is 0, bytes 1-3 are 3-byte LE length,
    byte 5 is type, byte 6 is flag."""
    h = _wrap_header(20, PKT_TYPE_CMD, PKT_FLAG_CMD)
    assert len(h) == 12
    assert h[0] == 0x00
    length_field = h[1] | (h[2] << 8) | (h[3] << 16)
    # xfer_length = (header + payload) - 4 = 12 + 20 - 4 = 28? or
    # the function takes payload_length and adds USB_HEADER_LEN - 4
    # so xfer = 20 + 12 - 4 = 28
    assert length_field == 20 + 12 - 4
    assert h[5] == PKT_TYPE_CMD
    assert h[6] == PKT_FLAG_CMD
    print("USB header OK")


def test_ssm_payloads():
    """SSM and SSM2 payloads should have the right length and the
    page code at offset 4 (SSM) or offset 2 (SSM2)."""
    cdb, pay = P.cdb_set_scan_mode_v3(P.SSM_PC_DF, P.build_ssm_df_page_v3())
    assert cdb[0] == 0xD6
    assert pay[4] == P.SSM_PC_DF
    assert len(pay) == 0x14

    cdb, pay = P.cdb_set_scan_mode2(P.SSM2_PC_DF, P.build_ssm2_df_page())
    assert cdb[0] == 0xE5
    assert pay[2] == P.SSM2_PC_DF
    assert len(pay) == 0x10
    print("SSM payloads OK")


def test_scan_options_jpeg_quality():
    """JPEG quality arg is 0-7 (k parameter for the MR/JPEG Q factor)."""
    from scanner_cli.canon_dr import ScanOptions
    assert ScanOptions().jpeg_quality == 5
    opts = ScanOptions(jpeg_quality=0)
    assert opts.jpeg_quality == 0
    print("ScanOptions OK")


if __name__ == "__main__":
    test_standard_opcodes()
    test_cdb_lengths()
    test_object_position_bits()
    test_window_descriptor_size()
    test_set_window_wire_format()
    test_usb_header()
    test_ssm_payloads()
    test_scan_options_jpeg_quality()
    print("\nall tests passed")
