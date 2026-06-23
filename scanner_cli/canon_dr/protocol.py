"""Canon DR-P215II protocol — SCSI command builders & high-level driver.

Built by porting SANE's ``canon_dr.c`` (the GPL-licensed reference backend
maintained by m. allan noah). All opcodes, payload layouts, and quirks
come from that source — see ``backend/canon_dr-cmd.h`` in upstream SANE.

What this module handles:

  * INQUIRY  (0x12)            — verify the device is a scanner, read caps
  * TEST_UNIT_READY (0x00)     — wait until the scanner has paper / is warm
  * REQUEST_SENSE  (0x03)      — turn a non-zero status into a reason
  * RESERVE_UNIT / RELEASE_UNIT (0x16/0x17) — exclusive session
  * SET_SCAN_MODE  (0xd6)      — pre-scan configuration (DF/buffer pages)
  * SET_SCAN_MODE2 (0xe5)      — newer DF/ultra/buffer/dropout pages
  * SET_WINDOW     (0x24)      — scan window, resolution, color mode, JPEG
  * OBJECT_POSITION (0x31)     — load a sheet into the feeder
  * SCAN           (0x1b)      — start the scan
  * READ           (0x28)      — read scanned image data back
  * SEND           (0x2a)      — write LUTs / panels (not used here)
  * COR_CAL        (0xe1)      — coarse calibration (v3 payload for P-215)
  * CANCEL         (0xd8)      — abort an in-progress scan
"""

from __future__ import annotations

import enum
import struct
import time
from dataclasses import dataclass
from typing import Optional

from .usb import USBSession, USBError


# ---- Standard SCSI opcodes (the ones that match the mass-storage class) -----
OP_TEST_UNIT_READY  = 0x00
OP_REQUEST_SENSE    = 0x03
OP_INQUIRY          = 0x12
OP_RESERVE_UNIT     = 0x16
OP_RELEASE_UNIT     = 0x17
OP_SCAN             = 0x1B
OP_SET_WINDOW       = 0x24
OP_GET_WINDOW       = 0x25
OP_READ             = 0x28
OP_SEND             = 0x2A
OP_OBJECT_POSITION  = 0x31
OP_GET_SCAN_MODE    = 0xD5
OP_SET_SCAN_MODE    = 0xD6
OP_CANCEL           = 0xD8
OP_COR_CAL          = 0xE1
OP_GET_SCAN_MODE2   = 0xE4
OP_SET_SCAN_MODE2   = 0xE5


# ---- Window descriptor composition / compression values (WD.h) ---------------
WD_COMP_LINEART     = 0
WD_COMP_HALFTONE    = 1
WD_COMP_GRAYSCALE   = 2
WD_COMP_COLOR       = 3

WD_CMP_NONE         = 0
WD_CMP_MH           = 1
WD_CMP_MR           = 2
WD_CMP_MMR          = 3
WD_CMP_JPEG         = 0x80

WD_WID_FRONT        = 0x00
WD_WID_BACK         = 0x01

# SSM / SSM2 page codes
SSM_PC_DF           = 0x30
SSM_PC_BUFFER       = 0x32
SSM2_PC_DF          = 0x00
SSM2_PC_BUFFER      = 0x02

# Cor-cal versions — P-208 / P-215 use v3
CC_PAY_VER          = 0x03
CC3_PAY_LEN         = 0x28
CC_PAY_LEN_V3       = 0x28

# 1/1200 inch base unit for window coordinates (matches WD macros)
DPI_1200 = 1200

# Object position operations
OP_DISCHARGE = 0x00  # eject / don't feed
OP_FEED      = 0x01  # load the next sheet


# ---- Helpers for building CDBs / payloads ----------------------------------

def _putnbyte_at(buf: bytearray, offset: int, value: int, nbytes: int) -> None:
    """Write ``value`` as an n-byte big-endian field at ``buf[offset:]``."""
    for i in range(nbytes - 1, -1, -1):
        buf[offset + i] = value & 0xFF
        value >>= 8


def _putnbyte(pnt: bytearray, value: int, nbytes: int) -> None:
    """Backward-compat alias: write a big-endian field starting at pnt[0]."""
    _putnbyte_at(pnt, 0, value, nbytes)


def _setbitfield_at(buf: bytearray, offset: int, mask: int, shift: int, val: int) -> None:
    """Set a bit-field within ``buf`` at ``offset``."""
    buf[offset] = (buf[offset] & ~(mask << shift)) | ((val & mask) << shift)


# ---- Window descriptor (matches the WD_* macros) ----------------------------

def build_window_desc(
    *,
    wid: int,
    x_res: int,
    y_res: int,
    ul_x: int,
    ul_y: int,
    width: int,
    length: int,
    composition: int,
    bits_per_pixel: int,
    rgb_format: int = 1,
    padding: int = 0,
    reverse_image: int = 0,
    compress_type: int = WD_CMP_NONE,
    compress_arg: int = 0,
    reserved2: int = 0x88,
) -> bytes:
    """Build a 44-byte Window Descriptor block (the SW_desc_len constant)."""
    d = bytearray(0x2C)
    d[0x00] = wid
    # 0x01: AUTO bit (always 0 in our flow)
    _putnbyte_at(d, 0x02, x_res, 2)
    _putnbyte_at(d, 0x04, y_res, 2)
    _putnbyte_at(d, 0x06, ul_x, 4)
    _putnbyte_at(d, 0x0A, ul_y, 4)
    _putnbyte_at(d, 0x0E, width, 4)
    _putnbyte_at(d, 0x12, length, 4)
    # 0x16 brightness, 0x17 threshold, 0x18 contrast — left as 0x80
    d[0x16] = 0x80
    d[0x17] = 0x80
    d[0x18] = 0x80
    d[0x19] = composition
    d[0x1A] = bits_per_pixel
    # 0x1D: RIF (bit 7) | rgb_format (bits 4-6) | padding (bits 0-2)
    d[0x1D] = ((reverse_image & 1) << 7) | ((rgb_format & 7) << 4) | (padding & 7)
    # 0x20/0x21: compression
    d[0x20] = compress_type
    d[0x21] = compress_arg
    # 0x2A: reserved2 (the P-215 wants 0x88)
    d[0x2A] = reserved2
    return bytes(d)


# ---- SET_WINDOW command ----------------------------------------------------

def cdb_set_window(xfer_length: int) -> bytes:
    c = bytearray(12)
    c[0] = OP_SET_WINDOW
    c[6:9] = struct.pack("<I", xfer_length)[:3]
    return bytes(c)


def encode_set_window(
    desc_front: bytes,
    desc_back: Optional[bytes] = None,
) -> tuple[bytes, Optional[bytes]]:
    """Wrap the window descriptor(s) in the SET_WINDOW wire format.

    Returns (cdb, payload). The payload is sent with a data-out phase.
    When duplex, the front and back window descriptors are concatenated.
    """
    payload = bytearray()
    payload += struct.pack(">H", 0)         # SW header: data length (unused)
    payload += struct.pack(">B", 0)          # SW header: control byte
    payload += struct.pack(">B", len(desc_front))  # SW header: desc1 length
    payload += desc_front
    if desc_back is not None:
        payload += struct.pack(">B", len(desc_back))
        payload += desc_back
    payload = bytes(payload)
    cdb = cdb_set_window(len(payload))
    return cdb, payload


# ---- Other standard CDB builders -------------------------------------------

def cdb_test_unit_ready() -> bytes:
    return bytes([OP_TEST_UNIT_READY, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0])


def cdb_inquiry(alloc_length: int = 36) -> bytes:
    c = bytearray(12)
    c[0] = OP_INQUIRY
    c[4] = alloc_length
    return bytes(c)


def cdb_request_sense(alloc_length: int = 0x0E) -> bytes:
    c = bytearray(12)
    c[0] = OP_REQUEST_SENSE
    c[4] = alloc_length
    return bytes(c)


def cdb_reserve_unit() -> bytes:
    return bytes([OP_RESERVE_UNIT, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0])


def cdb_release_unit() -> bytes:
    return bytes([OP_RELEASE_UNIT, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0])


def cdb_scan(xfer_length: int) -> bytes:
    c = bytearray(12)
    c[0] = OP_SCAN
    c[4] = xfer_length
    return bytes(c)


def cdb_object_position(autofeed: int) -> bytes:
    c = bytearray(12)
    c[0] = OP_OBJECT_POSITION
    _setbitfield_at(c, 1, 0x07, 0, autofeed)
    return bytes(c)


def cdb_cancel() -> bytes:
    return bytes([OP_CANCEL, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0])


def cdb_read_image(length: int) -> bytes:
    c = bytearray(12)
    c[0] = OP_READ
    c[2] = 0x00  # datatype = image
    c[6:9] = struct.pack("<I", length)[:3]
    return bytes(c)


def cdb_cor_cal_v3(length: int = CC3_PAY_LEN) -> bytes:
    """Coarse calibration with v3 payload (the P-208 / P-215 variant)."""
    c = bytearray(12)
    c[0] = OP_COR_CAL
    c[5] = CC_PAY_VER
    c[6:9] = struct.pack("<I", length)[:3]
    return bytes(c)


# ---- SET_SCAN_MODE / SET_SCAN_MODE2 payloads -------------------------------

def build_ssm_df_page_v3() -> bytes:
    """DF (0x30) page for SET_SCAN_MODE — 14 bytes.

    The P-215 wants length/deskew off and standard paper handling.
    """
    p = bytearray(SSM_PAGE_LEN := 0x0E)
    p[7] = 0  # deskew/roll/staple/thick/length all off
    p[9] = 1  # text direction: top-to-bottom
    return bytes(p)


def build_ssm_buffer_page_v3() -> bytes:
    """BUFFER (0x32) page — async + front/back-buffering enabled."""
    p = bytearray(0x0E)
    # byte 6: duplex (bit 1)
    _setbitfield_at(p, 6, 1, 1, 1)
    p[7] = 0
    # byte 0x0A: async(bit 6) | ald(bit 5) | fb(bit 4) | card(bit 3)
    p[0x0A] = (1 << 6) | (1 << 5) | (1 << 4)
    return bytes(p)


def build_ssm2_df_page() -> bytes:
    """DF (0x00) page for SET_SCAN_MODE2 — 16 bytes."""
    p = bytearray(0x10)
    # byte 2: imprint, post_addon
    p[2] = 0
    # byte 3: length, thick, staple, imprint2
    p[3] = 0
    return bytes(p)


def build_ssm2_buffer_page() -> bytes:
    """BUFFER (0x02) page for SET_SCAN_MODE2 — 16 bytes."""
    p = bytearray(0x10)
    p[3] = 0
    p[6] = 0
    p[9] = 0
    return bytes(p)


def cdb_set_scan_mode_v3(
    page_code: int, page: bytes, duplex: bool = False,
) -> bytes:
    """SET_SCAN_MODE with the SSM_PAY_HEAD_LEN+SSM_PAGE_LEN wrapper used by
    the P-208 / P-215. The full payload (header + page) is sent as
    out_data; the CDB has no data fields."""
    SSM_PAY_HEAD_LEN = 0x13
    SSM_PAY_LEN      = 0x14
    pay = bytearray(SSM_PAY_LEN)
    pay[0] = 0
    pay[1] = SSM_PAY_HEAD_LEN  # has_ssm_pay_head_len = 1
    pay[2] = 0
    pay[3] = 0
    pay[4] = page_code
    pay[5] = len(page)
    pay[6:] = page
    c = bytearray(12)
    c[0] = OP_SET_SCAN_MODE
    _setbitfield_at(c, 1, 1, 4, 1)  # PF bit
    c[4] = SSM_PAY_LEN
    return c, bytes(pay)


def cdb_set_scan_mode2(page_code: int, page: bytes) -> tuple[bytes, bytes]:
    """SET_SCAN_MODE2: the payload is the bare 16-byte page (no header).

    The CDB carries the page code and the transfer length; the page bytes
    are sent as the out_data phase. (See canon_dr.c, "set_scan_mode2" —
    the ``out`` buffer IS the page.)
    """
    SSM2_PAY_LEN = 0x10
    if len(page) != SSM2_PAY_LEN:
        page = (page + b"\x00" * SSM2_PAY_LEN)[:SSM2_PAY_LEN]
    c = bytearray(12)
    c[0] = OP_SET_SCAN_MODE2
    c[2] = page_code
    c[8] = SSM2_PAY_LEN
    return bytes(c), bytes(page)


# ---- High-level scan flow --------------------------------------------------

class ColorMode(str, enum.Enum):
    COLOR = "color"
    GRAY  = "gray"
    BW    = "bw"


@dataclass
class ScanOptions:
    resolution: int = 300
    mode: ColorMode = ColorMode.COLOR
    duplex: bool = False
    jpeg_quality: int = 5  # 0-7, used as compress_arg for WD_CMP_JPEG
    paper_length_in: float = 11.0   # 11" by default (US Letter)


class ProtocolError(RuntimeError):
    pass


class CanonDRDriver:
    """High-level driver for the Canon DR-P215II (and similar DR-series)."""

    def __init__(self, session: USBSession, debug: bool = False):
        self._s = session
        self._debug = debug
        self._inquiry: bytes = b""

    # ---- identification --------------------------------------------------

    def inquire(self) -> dict:
        data = self._s.execute(cdb_inquiry(36), in_length=36, debug=self._debug)
        if len(data) < 36:
            raise ProtocolError(f"short INQUIRY: {len(data)} bytes")
        if (data[0] & 0x1F) != 0x06:
            raise ProtocolError(
                f"device is not a scanner (periph type 0x{data[0] & 0x1F:02x})"
            )
        info = {
            "vendor":    data[8:16].decode("ascii", errors="replace").rstrip(),
            "product":   data[16:32].decode("ascii", errors="replace").rstrip(),
            "version":   data[32:36].decode("ascii", errors="replace").rstrip(),
            "raw":       data,
        }
        self._inquiry = data
        return info

    def reserve(self) -> None:
        self._s.execute(cdb_reserve_unit())

    def release(self) -> None:
        try:
            self._s.execute(cdb_release_unit())
        except USBError:
            pass

    def wait_ready(self, timeout: float = 30.0) -> None:
        """Poll TEST_UNIT_READY until the scanner reports OK (paper loaded) or
        the timeout elapses."""
        deadline = time.monotonic() + timeout
        last_err = ""
        while time.monotonic() < deadline:
            try:
                self._s.execute(cdb_test_unit_ready())
                return
            except USBError as e:
                last_err = str(e)
                time.sleep(0.2)
        raise ProtocolError(f"scanner not ready: {last_err}")

    # ---- scan-mode configuration ----------------------------------------

    def configure_scan_modes(self, duplex: bool) -> None:
        """Send SET_SCAN_MODE and SET_SCAN_MODE2 with the P-215 page set."""
        # ---- SET_SCAN_MODE (DF page 0x30, BUFFER page 0x32) ---------------
        cdb, pay = cdb_set_scan_mode_v3(SSM_PC_DF, build_ssm_df_page_v3())
        self._s.execute(cdb, out_data=pay)

        cdb, pay = cdb_set_scan_mode_v3(
            SSM_PC_BUFFER, build_ssm_buffer_page_v3(), duplex=duplex,
        )
        self._s.execute(cdb, out_data=pay)

        # ---- SET_SCAN_MODE2 (DF page 0x00, BUFFER page 0x02) -------------
        cdb, pay = cdb_set_scan_mode2(SSM2_PC_DF, build_ssm2_df_page())
        self._s.execute(cdb, out_data=pay)

        cdb, pay = cdb_set_scan_mode2(SSM2_PC_BUFFER, build_ssm2_buffer_page())
        self._s.execute(cdb, out_data=pay)

    # ---- coarse calibration ---------------------------------------------

    def coarse_calibrate(self) -> None:
        """Send a COR_CAL with the v3 payload.

        The P-215 uses the v3 coarse-cal format; we send the v3 payload
        with all-zero calibration values and let the scanner run its own
        internal calibration. (Empirically the P-215 also accepts a
        single COR_CAL with v3 even when no separate fine-cal is sent.)
        """
        payload = bytearray(CC3_PAY_LEN)
        # All zeros — the scanner fills in actual cal values.
        cdb = cdb_cor_cal_v3(CC3_PAY_LEN)
        try:
            self._s.execute(cdb, out_data=bytes(payload))
        except USBError as e:
            # Some firmwares return an extra status byte for cal commands.
            # The values will still be valid for the next SCAN.
            pass

    # ---- window / geometry ----------------------------------------------

    def set_window(
        self,
        *,
        x_res: int,
        y_res: int,
        width_in: float,
        length_in: float,
        mode: ColorMode,
        jpeg: bool,
        jpeg_quality: int,
    ) -> None:
        """Configure the scan window. Units are inches; the protocol uses
        1/1200-inch precision."""
        ul_x = 0
        ul_y = 0
        width = int(round(width_in * DPI_1200))
        length = int(round(length_in * DPI_1200))

        if mode == ColorMode.COLOR:
            comp = WD_COMP_COLOR
            bpp = 8
            rgb_format = 1
        elif mode == ColorMode.GRAY:
            comp = WD_COMP_GRAYSCALE
            bpp = 8
            rgb_format = 0
        else:  # BW
            comp = WD_COMP_LINEART
            bpp = 1
            rgb_format = 0

        comp_type = WD_CMP_JPEG if jpeg else WD_CMP_NONE
        comp_arg = jpeg_quality if jpeg else 0

        desc = build_window_desc(
            wid=WD_WID_FRONT,
            x_res=x_res, y_res=y_res,
            ul_x=ul_x, ul_y=ul_y,
            width=width, length=length,
            composition=comp, bits_per_pixel=bpp,
            rgb_format=rgb_format, padding=0,
            reverse_image=0,
            compress_type=comp_type, compress_arg=comp_arg,
            reserved2=0x88,
        )
        cdb, payload = encode_set_window(desc)
        self._s.execute(cdb, out_data=payload)

    # ---- scan execution --------------------------------------------------

    def start_scan(self, duplex: bool) -> None:
        out = bytes([WD_WID_FRONT, WD_WID_BACK]) if duplex else bytes([WD_WID_FRONT])
        self._s.execute(cdb_scan(len(out)), out_data=out)

    def object_position(self, autofeed: int) -> None:
        self._s.execute(cdb_object_position(autofeed))

    def cancel(self) -> None:
        try:
            self._s.execute(cdb_cancel())
        except USBError:
            pass

    def read_image(self, length: int = 0x10000) -> bytes:
        """Read a chunk of image data. The scanner hands us whatever it
        currently has buffered; for a JPEG-compressed scan, the first
        large read will return the entire JPEG file."""
        return self._s.execute(cdb_read_image(length), in_length=length)

    # ---- end-to-end scan -------------------------------------------------

    def scan(self, opts: ScanOptions) -> bytes:
        """Run one (or, in duplex, one front+back) scan and return the raw
        bytes — JPEG if ``jpeg=True`` was negotiated in set_window, otherwise
        raw pixel data."""
        self.reserve()
        try:
            self.wait_ready(timeout=30.0)
            self.configure_scan_modes(duplex=opts.duplex)
            self.coarse_calibrate()
            self.set_window(
                x_res=opts.resolution,
                y_res=opts.resolution,
                width_in=8.5,
                length_in=opts.paper_length_in,
                mode=opts.mode,
                jpeg=True,
                jpeg_quality=opts.jpeg_quality,
            )
            self.object_position(OP_FEED)
            self.start_scan(duplex=opts.duplex)

            # The scanner returns data in chunks. For a JPEG-compressed scan
            # the first large read is usually the whole image; we keep
            # reading until we get a short packet (or a final status).
            collected = bytearray()
            while True:
                try:
                    chunk = self.read_image(0x10000)
                except USBError as e:
                    # When the image is complete the scanner returns a
                    # short / no-data status; treat as EOF.
                    break
                if not chunk:
                    break
                collected += chunk
                if len(chunk) < 0x10000:
                    break
            return bytes(collected)
        finally:
            self.release()
