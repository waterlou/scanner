"""Low-level USB transport for Canon DR-P215II.

These scanners use a *custom* USB protocol layered on top of the Mass Storage
class (bInterfaceClass=8, SCSI Bulk-Only transport). The wrapper is NOT the
standard USB BOT CBW/CSW — it's Canon's own framing, reverse-engineered from
SANE's `canon_dr.c` (see canon_dr-cmd.h for opcodes & flags).

Packet layout (all sizes little-endian):

    [pad:1] [xfer_len:3 LE] [pad:2] [type:1] [flag:1] [pad:5] | <data>

  - xfer_len = total_packet_length - 4
  - type / flag:
        1 / 0x90  = command (followed by a 12-byte SCSI CDB)
        2 / 0xb0  = data-out (host → scanner, e.g. set_window body)
        3 / 0xd0  = data-in  (scanner → host, e.g. INQUIRY response)
        4 / 0x70  = status   (the only one we read)
  - After every command + optional data phase, the host reads 4 bytes of
    status. The last byte is 0 on success.

This module is the only place that knows about raw USB. Higher-level
protocol modules build SCSI CDBs and hand them to ``USBSession`` here.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Optional

import usb.core
import usb.util


# ---- Packet-type / flag constants (from SANE canon_dr-cmd.h) ----------------
PKT_TYPE_CMD     = 1
PKT_TYPE_DATAOUT = 2
PKT_TYPE_DATAIN  = 3
PKT_TYPE_STATUS  = 4

PKT_FLAG_CMD     = 0x90
PKT_FLAG_DATAOUT = 0xb0
PKT_FLAG_DATAIN  = 0xd0
PKT_FLAG_STATUS  = 0x70

USB_HEADER_LEN = 12
USB_STATUS_LEN = 4
USB_PACKET_TIMEOUT_MS = 30_000


@dataclass
class USBScannerDevice:
    """A discovered, but-not-yet-opened USB scanner."""
    vendor_id: int
    product_id: int
    bus: int
    address: int
    serial: Optional[str]
    product_string: str
    manufacturer_string: str

    def matches(self, vendor_id: int, product_id: int) -> bool:
        return self.vendor_id == vendor_id and self.product_id == product_id


def list_usb_scanners() -> list[USBScannerDevice]:
    """Enumerate USB devices matching known Canon DR-series vendor/product IDs."""
    # Vendor: Canon Inc. = 0x1083
    # Add more product IDs as we test them.
    known = {
        0x1642: "DR-P215 / P-215",
        0x1643: "P-208",
        0x1908: "DR-P215II (some revs)",
    }
    out: list[USBScannerDevice] = []
    for dev in usb.core.find(find_all=True):
        pid = dev.idProduct
        if dev.idVendor != 0x1083 or pid not in known:
            continue
        try:
            product = dev.product or known[pid]
        except (NotImplementedError, usb.core.USBError):
            product = known[pid]
        try:
            manufacturer = dev.manufacturer or "Canon"
        except (NotImplementedError, usb.core.USBError):
            manufacturer = "Canon"
        try:
            serial = dev.serial_number
        except (NotImplementedError, usb.core.USBError):
            serial = None
        out.append(USBScannerDevice(
            vendor_id=dev.idVendor,
            product_id=pid,
            bus=dev.bus,
            address=dev.address,
            serial=serial,
            product_string=product,
            manufacturer_string=manufacturer,
        ))
    return out


def _wrap_header(payload_length: int, pkt_type: int, flag: int) -> bytes:
    """Build the 12-byte USB packet header (no payload)."""
    xfer = payload_length + USB_HEADER_LEN - 4  # full packet minus self
    hdr = bytearray(USB_HEADER_LEN)
    hdr[1:4] = struct.pack("<I", xfer)[:3]  # 3-byte little-endian
    hdr[5] = pkt_type
    hdr[6] = flag
    return bytes(hdr)


class USBSession:
    """An open, claimed USB session with a Canon DR-series scanner.

    The kernel mass-storage driver will normally hold the interface; the
    caller is responsible for running this object inside a process that has
    the privilege to claim it (sudo or a code-signed .app with the
    ``com.apple.security.device.usb`` entitlement). The actual privilege
    escalation is handled at the CLI level — see ``cli.py``.
    """

    def __init__(self, dev: "usb.core.Device"):
        self._dev = dev
        self._ep_out = None
        self._ep_in = None
        self._interface = 0

    # ---- lifecycle ---------------------------------------------------------

    def open(self) -> None:
        # Detach any kernel driver that has the interface (macOS mass storage
        # driver by default). On a privileged process this is allowed.
        try:
            if self._dev.is_kernel_driver_active(self._interface):
                self._dev.detach_kernel_driver(self._interface)
        except (NotImplementedError, usb.core.USBError):
            # Not all platforms / devices support detach; ignore.
            pass

        self._dev.set_configuration()
        cfg = self._dev.get_active_configuration()
        intf = cfg[(self._interface, 0)]
        usb.util.claim_interface(self._dev, self._interface)
        self._ep_out = usb.util.find_descriptor(
            intf,
            custom_match=lambda e: usb.util.endpoint_direction(e.bEndpointAddress)
            == usb.util.ENDPOINT_OUT,
        )
        self._ep_in = usb.util.find_descriptor(
            intf,
            custom_match=lambda e: usb.util.endpoint_direction(e.bEndpointAddress)
            == usb.util.ENDPOINT_IN,
        )
        if self._ep_out is None or self._ep_in is None:
            raise RuntimeError("Could not locate bulk IN/OUT endpoints")

    def close(self) -> None:
        try:
            if self._ep_in is not None or self._ep_out is not None:
                usb.util.release_interface(self._dev, self._interface)
        except Exception:
            pass
        try:
            usb.util.dispose_resources(self._dev)
        except Exception:
            pass

    # ---- SCSI command execution -------------------------------------------

    def execute(
        self,
        cdb: bytes,
        out_data: Optional[bytes] = None,
        in_length: int = 0,
        timeout: int = USB_PACKET_TIMEOUT_MS,
        debug: bool = False,
    ) -> bytes:
        """Send a SCSI command and (optionally) receive data.

        Mirrors ``do_usb_cmd`` from SANE's ``canon_dr.c``:

        1. Wrap the CDB in a 12-byte command header, send on bulk OUT.
        2. (If ``out_data``) wrap and send on bulk OUT.
        3. (If ``in_length > 0``) read data on bulk IN (with 12-byte header).
        4. Read 4-byte status on bulk IN.

        Returns the data received (without the 12-byte header), or b"" if
        no data phase was requested. Raises ``USBError`` on transport error
        or a non-zero status byte.
        """
        if len(cdb) != 12:
            raise ValueError(f"CDB must be 12 bytes, got {len(cdb)}")

        if debug:
            print(f"  [usb] cdb: {cdb.hex()}", file=__import__("sys").stderr)

        # --- command phase ----------------------------------------------------
        cmd_pkt = _wrap_header(12, PKT_TYPE_CMD, PKT_FLAG_CMD) + cdb
        if debug:
            print(f"  [usb] cmd_pkt: {cmd_pkt.hex()}", file=__import__("sys").stderr)
        written = self._ep_out.write(cmd_pkt, timeout=timeout)
        if debug:
            print(f"  [usb] wrote {written} bytes (cmd)", file=__import__("sys").stderr)

        # --- data-out phase ---------------------------------------------------
        if out_data is not None:
            out_pkt = _wrap_header(len(out_data), PKT_TYPE_DATAOUT, PKT_FLAG_DATAOUT) + out_data
            written = self._ep_out.write(out_pkt, timeout=timeout)
            if debug:
                print(f"  [usb] wrote {written} bytes (out)", file=__import__("sys").stderr)

        # --- data-in phase ----------------------------------------------------
        data = b""
        if in_length > 0:
            try:
                in_pkt = self._ep_in.read(
                    USB_HEADER_LEN + in_length, timeout=timeout
                )
                in_bytes = bytes(in_pkt)
                if debug:
                    print(
                        f"  [usb] read {len(in_bytes)} bytes (in): "
                        f"{in_bytes[:USB_HEADER_LEN].hex()} | data={in_bytes[USB_HEADER_LEN:].hex()[:40]}...",
                        file=__import__("sys").stderr,
                    )
                if len(in_bytes) < USB_HEADER_LEN:
                    raise USBError("short read: missing packet header")
                data = in_bytes[USB_HEADER_LEN:]
            except Exception as e:
                if debug:
                    print(f"  [usb] in-phase read failed: {e!r}", file=__import__("sys").stderr)
                raise

        # --- status phase -----------------------------------------------------
        try:
            status = self._read_status(timeout=timeout)
            if debug:
                print(f"  [usb] status: 0x{status:02x}", file=__import__("sys").stderr)
            if status != 0:
                raise USBError(f"scanner returned status {status:#04x}")
        except Exception as e:
            if debug:
                print(f"  [usb] status read failed: {e!r}", file=__import__("sys").stderr)
            raise
        return data

    def _read_status(self, timeout: int) -> int:
        pkt = self._ep_in.read(USB_STATUS_LEN, timeout=timeout)
        buf = bytes(pkt)
        if len(buf) < USB_STATUS_LEN:
            raise USBError(f"short status read: got {len(buf)} bytes")
        return buf[-1]


class USBError(RuntimeError):
    pass


# ---- Convenience: open by (vendor, product) ----------------------------------

def find_device(vendor_id: int, product_id: int):
    """Return a raw pyusb Device for the given (vid, pid), or None."""
    return usb.core.find(idVendor=vendor_id, idProduct=product_id)


def open_session(vendor_id: int, product_id: int) -> USBSession:
    dev = find_device(vendor_id, product_id)
    if dev is None:
        raise LookupError(f"No USB device {vendor_id:#06x}:{product_id:#06x}")
    sess = USBSession(dev)
    sess.open()
    return sess
