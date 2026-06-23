#!/usr/bin/env python3
"""Standalone diagnostic for the DR-P215II USB layer.

Useful when INQUIRY is timing out — prints the device state, attempts
to wake it via a USB control transfer, and tries TEST_UNIT_READY +
INQUIRY individually with timing.

Run with sudo for the most diagnostic information:

    sudo -E .venv/bin/python -m scanner_cli.dr_p215_diag
"""

from __future__ import annotations

import sys
import time

import usb.core
import usb.util

VENDOR_ID = 0x1083  # Canon
PRODUCT_ID = 0x1641  # DR-P215 in scanner-only mode (auto-start switch on)
# PRODUCT_ID = 0x1642  # DR-P215 in CD-ROM mode (default; needs eject to use)

PKT_TYPE_CMD = 1
PKT_TYPE_DATAIN = 3
PKT_TYPE_STATUS = 4
PKT_FLAG_CMD = 0x90
PKT_FLAG_DATAIN = 0xD0
USB_HEADER_LEN = 12
USB_STATUS_LEN = 4


def info(msg: str) -> None:
    print(f"[diag] {msg}", file=sys.stderr, flush=True)


def wrap_header(payload_length: int, pkt_type: int, flag: int) -> bytes:
    """Build the 12-byte USB packet header (no payload)."""
    import struct
    xfer = payload_length + USB_HEADER_LEN - 4
    hdr = bytearray(USB_HEADER_LEN)
    hdr[1:4] = struct.pack("<I", xfer)[:3]
    hdr[5] = pkt_type
    hdr[6] = flag
    return bytes(hdr)


def main() -> int:
    import os
    info(f"running as uid={os.geteuid()}, euid={os.geteuid()}")
    info(f"pyusb {usb.__version__ if hasattr(usb, '__version__') else 'unknown'}")

    # 1. Find the device
    dev = usb.core.find(idVendor=VENDOR_ID, idProduct=PRODUCT_ID)
    if dev is None:
        info(f"ERROR: device {VENDOR_ID:04x}:{PRODUCT_ID:04x} not found via find()")
        info("This usually means the device is in a low-power state or")
        info("disconnected. Try: unplug and replug the USB cable, then")
        info("wait 2-3 seconds before running this again.")
        return 1
    info(f"device found: {dev.manufacturer} {dev.product}  serial={dev.serial_number}")

    # 2. Try to detach any kernel driver
    try:
        if dev.is_kernel_driver_active(0):
            info("kernel driver active on interface 0, detaching...")
            dev.detach_kernel_driver(0)
            info("detached.")
    except (NotImplementedError, usb.core.USBError) as e:
        info(f"detach: {e}")

    # 3. set_configuration
    try:
        dev.set_configuration()
        info("set_configuration OK")
    except usb.core.USBError as e:
        info(f"set_configuration: {e}")
        return 1

    cfg = dev.get_active_configuration()
    intf = cfg[(0, 0)]
    ep_out = usb.util.find_descriptor(intf, custom_match=lambda e: usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_OUT)
    ep_in = usb.util.find_descriptor(intf, custom_match=lambda e: usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_IN)
    if not ep_out or not ep_in:
        info("ERROR: bulk endpoints not found")
        return 1
    info(f"OUT ep={ep_out.bEndpointAddress:#x}  IN ep={ep_in.bEndpointAddress:#x}")

    # 4. Try to claim the interface
    try:
        usb.util.claim_interface(dev, 0)
        info("claimed interface 0")
    except usb.core.USBError as e:
        info(f"claim_interface: {e}")
        info("if this says 'Access denied', you need to run as root (sudo)")
        return 1

    # 5. Try a control transfer to wake the device
    info("sending GET_DESCRIPTOR (control) to wake the device...")
    try:
        r = dev.ctrl_transfer(0x80, 0x06, 0x0100, 0, 18, timeout=5000)
        info(f"GET_DESCRIPTOR OK, {len(r)} bytes: {bytes(r).hex()[:32]}...")
    except usb.core.USBError as e:
        info(f"GET_DESCRIPTOR failed: {e}")
        info("device is unresponsive; try unplug/replug")

    # 5b. Try to clear halt on the bulk IN endpoint (fixes stalled endpoints
    # left over from the mass-storage driver's previous activity).
    info("clearing halt on bulk IN endpoint...")
    try:
        dev.clear_halt(ep_in)
        info("  clear_halt(in) OK")
    except usb.core.USBError as e:
        info(f"  clear_halt(in): {e}")
    try:
        dev.clear_halt(ep_out)
        info("  clear_halt(out) OK")
    except usb.core.USBError as e:
        info(f"  clear_halt(out): {e}")

    # 5d. Try sending SET_FEATURE for DEVICE_REMOTE_WAKEUP — fully wakes
    # the device from suspend.
    info("sending SET_FEATURE (DEVICE_REMOTE_WAKEUP)...")
    try:
        dev.ctrl_transfer(0x00, 0x03, 0x0001, 0, 0, timeout=5000)
        info("  SET_FEATURE OK")
    except usb.core.USBError as e:
        info(f"  SET_FEATURE: {e}")

    # 5e. Try SET_INTERFACE to re-select the interface (in case it's stalled)
    info("sending SET_INTERFACE(0,0)...")
    try:
        dev.set_interface_altsetting(0, 0)
        info("  SET_INTERFACE OK")
    except usb.core.USBError as e:
        info(f"  SET_INTERFACE: {e}")

    # 5f. Brief delay for the device to wake from low-power state.
    info("sleeping 0.5s for the device to wake...")
    time.sleep(0.5)

    # 5c. Try the standard USB Mass Storage Bulk-Only Transport protocol.
    # If the device is in CD-ROM emulation mode, it responds to CBW/CSW but
    # ignores Canon's custom 12-byte framing. This will tell us.
    info("trying standard USB BOT (CBW/CSW) INQUIRY...")
    try:
        import struct
        # CBW (31 bytes): sig(4) + tag(4) + data_len(4) + flags(1) + lun(1) + cdb_len(1) + cdb(16)
        cbw = struct.pack(
            "<IIIBBB",
            0x43425355,    # "USBC" signature
            0xDEADBEEF,    # tag
            36,            # data transfer length (36 bytes of INQUIRY data)
            0x80,          # flags: direction=IN
            0,             # LUN
            6,             # CBWCBLength (6-byte INQUIRY CDB)
        )
        cdb = bytes([0x12, 0x00, 0x00, 0x00, 36, 0x00])  # 6-byte INQUIRY
        cbw += cdb + b"\x00" * (16 - len(cdb))  # pad to 16 bytes
        info(f"  cbw: {cbw.hex()}")
        ep_out.write(cbw, timeout=5000)
        info("  cbw written")
        # Read the data (36 bytes) + CSW (13 bytes)
        try:
            data = bytes(ep_in.read(36, timeout=5000))
            info(f"  read 36 bytes: {data.hex()}")
            csw = bytes(ep_in.read(13, timeout=5000))
            info(f"  csw: {csw.hex()}")
            if len(csw) >= 13 and csw[:4] == b"USBS":
                csw_status = csw[12]
                info(f"  csw status: {csw_status} (0=success, 1=fail)")
                if csw_status == 0 and len(data) >= 16:
                    vendor = data[8:16].decode("ascii", errors="replace").rstrip()
                    product = data[16:32].decode("ascii", errors="replace").rstrip() if len(data) >= 32 else ""
                    info(f"  INQUIRY responded (CD-ROM mode): vendor={vendor!r} product={product!r}")
                    info("  this confirms the device is in CD-ROM mode")
        except usb.core.USBTimeoutError:
            info("  BOT data read timed out too — bulk IN is completely dead")
    except usb.core.USBError as e:
        info(f"  BOT write failed: {e}")

    # 6. Try TEST_UNIT_READY
    info("sending TEST_UNIT_READY...")
    tur = bytes([0x00] + [0x00] * 11)  # 12-byte CDB
    cmd = wrap_header(12, PKT_TYPE_CMD, PKT_FLAG_CMD) + tur
    info(f"  cmd_pkt: {cmd.hex()}")
    try:
        w = ep_out.write(cmd, timeout=5000)
        info(f"  wrote {w} bytes")
        s = ep_in.read(USB_STATUS_LEN, timeout=5000)
        info(f"  status: {bytes(s).hex()}  (last byte = status code)")
    except usb.core.USBError as e:
        info(f"  TEST_UNIT_READY failed: {e}")
        # On Pipe error, the endpoint is stalled. Clear it for the next probe.
        if "Pipe" in str(e) or "[Errno 32]" in str(e):
            try:
                dev.clear_halt(ep_in)
                dev.clear_halt(ep_out)
                info("  cleared halt after EPIPE")
            except Exception:
                pass

    # 6b. If still failing, try a USB device reset
    info("if bulk still failing, attempting USB device reset...")
    try:
        dev.reset()
        info("  reset() called; device will re-enumerate")
        time.sleep(1.0)
        # Re-claim the interface
        try:
            usb.util.claim_interface(dev, 0)
        except usb.core.USBError:
            pass
        # Re-fetch endpoints
        cfg = dev.get_active_configuration()
        intf = cfg[(0, 0)]
        ep_out = usb.util.find_descriptor(intf, custom_match=lambda e: usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_OUT)
        ep_in = usb.util.find_descriptor(intf, custom_match=lambda e: usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_IN)
        info(f"  re-acquired endpoints: OUT={ep_out.bEndpointAddress:#x} IN={ep_in.bEndpointAddress:#x}")
    except usb.core.USBError as e:
        info(f"  reset failed: {e}")

    # 6c. Retry TEST_UNIT_READY after reset
    info("retrying TEST_UNIT_READY after reset...")
    try:
        w = ep_out.write(cmd, timeout=5000)
        info(f"  wrote {w} bytes")
        s = ep_in.read(USB_STATUS_LEN, timeout=5000)
        info(f"  status: {bytes(s).hex()}  (last byte = status code)")
    except usb.core.USBError as e:
        info(f"  TEST_UNIT_READY (post-reset) failed: {e}")
        if "Pipe" in str(e) or "[Errno 32]" in str(e):
            try:
                dev.clear_halt(ep_in)
                dev.clear_halt(ep_out)
            except Exception:
                pass

    # 7. Try INQUIRY
    info("sending INQUIRY (alloc=36)...")
    cdb = bytearray(12)
    cdb[0] = 0x12
    cdb[4] = 36
    cmd = wrap_header(12, PKT_TYPE_CMD, PKT_FLAG_CMD) + bytes(cdb)
    info(f"  cmd_pkt: {cmd.hex()}")
    try:
        w = ep_out.write(cmd, timeout=5000)
        info(f"  wrote {w} bytes")
        # Try a few read sizes to see what comes back
        for size in (4, 12, 16, 48, 52):
            try:
                r = ep_in.read(size, timeout=3000)
                info(f"  read {len(r)} bytes for size={size}: {bytes(r).hex()}")
            except usb.core.USBTimeoutError:
                info(f"  read timed out for size={size}")
            except usb.core.USBError as e:
                info(f"  read error for size={size}: {e}")
                break
    except usb.core.USBError as e:
        info(f"  INQUIRY write failed: {e}")

    # 8. Try REQUEST_SENSE
    info("sending REQUEST_SENSE (alloc=14)...")
    cdb = bytearray(12)
    cdb[0] = 0x03
    cdb[4] = 0x0E
    cmd = wrap_header(12, PKT_TYPE_CMD, PKT_FLAG_CMD) + bytes(cdb)
    try:
        w = ep_out.write(cmd, timeout=5000)
        info(f"  wrote {w} bytes")
        r = ep_in.read(12 + 14, timeout=5000)
        info(f"  read {len(r)} bytes: {bytes(r).hex()}")
        if len(r) >= 26:
            data = bytes(r)[12:]
            sense_key = data[2] & 0x0F
            asc = data[12]
            ascq = data[13]
            info(f"  sense key=0x{sense_key:02x}  ASC=0x{asc:02x}  ASCQ=0x{ascq:02x}")
    except usb.core.USBError as e:
        info(f"  REQUEST_SENSE failed: {e}")

    # Cleanup
    try:
        usb.util.release_interface(dev, 0)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
