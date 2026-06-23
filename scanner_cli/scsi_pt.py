"""SCSI passthrough via macOS DKIOCSCSICOMMAND ioctl.

Bypasses the user-space USB stack entirely. Talks to the scanner through
the kernel mass-storage driver, which forwards SCSI commands over the
bulk endpoints. This is the macOS-native way to send arbitrary SCSI
commands to a USB Mass Storage class device without fighting the driver
for the USB interface.

Use cases:
  * Send START STOP UNIT (eject) to switch the DR-P215 from CD-ROM
    emulation to scanner mode.
  * Issue INQUIRY / TEST_UNIT_READY to verify the device is responsive.
  * (Future) drive the whole scan via SCSI passthrough if pyusb access
    continues to be blocked.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import struct
import sys
from typing import Optional

# ---- ioctl encoding ---------------------------------------------------------
# DKIOCSCSICOMMAND is _IOWR('d', 128, struct dk_cdcommand). The numeric
# encoding follows <sys/ioccom.h>:
#   dir  = IOWR -> 0xC0000000
#   grp  = ord('d') << 8  -> 0x00006400
#   num  = 128 << 16     -> 0x00800000
#   size = sizeof(struct) << 16  (already in num's high half; for IOWR
#          the size is in the high half of the third group)
# Easier: just use ctypes to construct it.

_IOC_VOID  = 0x20000000
_IOC_OUT   = 0x40000000
_IOC_IN    = 0x80000000
_IOC_INOUT = 0xC0000000
_IOC_DIRMASK = 0xC0000000
_IOC_SIZEMASK = 0x3FFF0000
_IOC_SIZESHIFT = 16
_IOC_NRMASK = 0xFFFF
_IOC_NRSHIFT = 0
_IOC_GROUPSHIFT = 8

def _IOC(dir_, group, num, size):
    return (
        dir_
        | (size << _IOC_SIZESHIFT)
        | (ord(group) << _IOC_GROUPSHIFT)
        | (num << _IOC_NRSHIFT)
    )

def _IOWR(group, num, struct_type):
    return _IOC(_IOC_INOUT, group, num, ctypes.sizeof(struct_type))


# ---- dk_cdcommand struct ----------------------------------------------------
class dk_cdcommand(ctypes.Structure):
    _fields_ = [
        ("cmd",         ctypes.c_uint8 * 16),
        ("cmdsize",     ctypes.c_uint32),
        ("data_addr",   ctypes.c_void_p),
        ("datasize",    ctypes.c_uint32),
        ("maxdatasize",  ctypes.c_uint32),
        ("sense_addr",  ctypes.c_void_p),
        ("sensesize",   ctypes.c_uint32),
        ("maxsensesize", ctypes.c_uint32),
        ("flags",       ctypes.c_uint32),
        ("timeout",     ctypes.c_int32),
    ]


DK_CDREAD = 1
DK_CDWRITE = 2
DK_CDSENSE = 4  # return sense data even if status is GOOD

DKIOCSCSICOMMAND = _IOWR("d", 128, dk_cdcommand)


# ---- High-level helpers -----------------------------------------------------

def _build_sense_buffer(size: int = 32):
    return (ctypes.c_uint8 * size)()


def scsi_command(
    rdisk: str,
    cdb: bytes,
    *,
    data: Optional[ctypes.Array] = None,
    data_direction: int = 0,  # 1=read, 2=write, 0=no-data
    sense_size: int = 32,
    timeout: int = 10,
) -> tuple[int, bytes, int, bytes]:
    """Issue a SCSI command to ``rdisk`` (e.g. ``/dev/rdisk16``).

    Returns ``(ioctl_return, data_buffer_bytes, scsi_status, sense_data)``.
    """
    if len(cdb) > 16:
        raise ValueError(f"CDB too long ({len(cdb)} > 16)")

    sense = _build_sense_buffer(sense_size)
    cmd = dk_cdcommand()
    for i in range(16):
        cmd.cmd[i] = 0
    for i, b in enumerate(cdb):
        cmd.cmd[i] = b
    cmd.cmdsize = len(cdb)
    cmd.sense_addr = ctypes.cast(sense, ctypes.c_void_p).value
    cmd.sensesize = sense_size
    cmd.maxsensesize = sense_size
    cmd.timeout = timeout

    if data is not None and data_direction:
        cmd.data_addr = ctypes.cast(data, ctypes.c_void_p).value
        cmd.datasize = ctypes.sizeof(data)
        cmd.maxdatasize = ctypes.sizeof(data)
        cmd.flags = data_direction | DK_CDSENSE
    else:
        cmd.flags = DK_CDSENSE

    libc = ctypes.CDLL(ctypes.util.find_library("c") or "libSystem.B.dylib")
    fd = os.open(rdisk, os.O_RDWR)
    try:
        ret = libc.ioctl(fd, DKIOCSCSICOMMAND, ctypes.byref(cmd))
    finally:
        os.close(fd)

    data_bytes = bytes(data) if data is not None else b""
    sense_bytes = bytes(sense[: cmd.sensesize])
    return ret, data_bytes, 0, sense_bytes


# ---- Specific commands ------------------------------------------------------

def scsi_inquiry(rdisk: str) -> tuple[int, bytes, int, bytes]:
    """Issue INQUIRY (36 bytes of response). Returns (ioctl, data, scsi_status, sense)."""
    data = (ctypes.c_uint8 * 36)()
    cdb = bytes([0x12, 0x00, 0x00, 0x00, 36, 0x00])
    return scsi_command(rdisk, cdb, data=data, data_direction=DK_CDREAD, timeout=10)


def scsi_start_stop_eject(rdisk: str) -> tuple[int, bytes, int, bytes]:
    """Send START STOP UNIT with LoEj=1. Switches the DR-P215 from CD-ROM
    mode to scanner mode. Returns the full scsi_command result tuple."""
    cdb = bytes([0x1B, 0x00, 0x00, 0x00, 0x02, 0x00])
    return scsi_command(rdisk, cdb, timeout=15)


# ---- CLI --------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    import argparse
    p = argparse.ArgumentParser(
        description="Talk to a USB mass-storage scanner via DKIOCSCSICOMMAND"
    )
    p.add_argument("rdisk", help="path to raw disk, e.g. /dev/rdisk16")
    p.add_argument("action", choices=["inquiry", "eject"],
                   help="what to do: 'inquiry' (issue INQUIRY) or "
                        "'eject' (START STOP UNIT, switches to scanner mode)")

    args = p.parse_args(argv)

    if not os.path.exists(args.rdisk):
        print(f"error: {args.rdisk} not found", file=sys.stderr)
        return 1

    try:
        if args.action == "inquiry":
            ret, data, _scsi_status, sense = scsi_inquiry(args.rdisk)
            print(f"ioctl return: {ret}")
            if sense[:2] != b"\x00\x00":
                print(f"  sense: {sense[:18].hex()}")
                sk = sense[2] & 0x0F
                asc = sense[12] if len(sense) > 12 else 0
                ascq = sense[13] if len(sense) > 13 else 0
                print(f"  sense key=0x{sk:02x}  ASC=0x{asc:02x}  ASCQ=0x{ascq:02x}")
            print(f"INQUIRY data ({len(data)} bytes): {data.hex()}")
            if any(b != 0 for b in data[:8]):
                print(f"  vendor:  {data[8:16].decode('ascii', errors='replace').rstrip()!r}")
                print(f"  product: {data[16:32].decode('ascii', errors='replace').rstrip()!r}")
                print(f"  version: {data[32:36].decode('ascii', errors='replace').rstrip()!r}")
                print(f"  periph:  0x{data[0] & 0x1f:02x}")
        elif args.action == "eject":
            ret, _data, _scsi_status, sense = scsi_start_stop_eject(args.rdisk)
            print(f"ioctl return: {ret}")
            if sense[:2] != b"\x00\x00":
                print(f"  sense: {sense[:18].hex()}")
                sk = sense[2] & 0x0F
                asc = sense[12] if len(sense) > 12 else 0
                ascq = sense[13] if len(sense) > 13 else 0
                print(f"  sense key=0x{sk:02x}  ASC=0x{asc:02x}  ASCQ=0x{ascq:02x}")
            if ret == 0 and sense[:2] == b"\x00\x00":
                print("eject: GOOD status (sense=0, ret=0)")
            else:
                print("eject: see sense data above")
    except OSError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
