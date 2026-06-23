"""Canon DR-series (pyusb) backend for scanner-cli.

This is the backend that talks to the DR-P215II directly over USB, without
going through the macOS ImageCapture driver. The actual USB access requires
elevated privileges (sudo, or a code-signed .app with the USB entitlement);
that elevation is handled by the CLI layer, not here.

Layout:
  * ``usb``      — raw pyusb transport (Canon's custom 12-byte framed BOT)
  * ``protocol`` — SCSI command builders + the high-level driver
  * ``__init__`` — re-exports + a thin convenience ``scan()`` function
"""

from typing import Optional

from .usb import (
    USBScannerDevice,
    USBSession,
    USBError,
    list_usb_scanners,
    open_session,
    find_device,
)
from .protocol import (
    CanonDRDriver,
    ColorMode,
    ProtocolError,
    ScanOptions,
)


__all__ = [
    "USBScannerDevice",
    "USBSession",
    "USBError",
    "list_usb_scanners",
    "open_session",
    "find_device",
    "CanonDRDriver",
    "ColorMode",
    "ProtocolError",
    "ScanOptions",
]


# Vendor:product pairs we know how to drive. Extend as more models are
# confirmed working — the protocol is shared across many DR-series units.
#
# 0x1641 — DR-P215 in *scanner-only* mode (auto-start switch on the back
#          flipped; no CD-ROM emulation, no mass storage driver claim,
#          bulk endpoints immediately accessible)
# 0x1642 — DR-P215 in *CD-ROM + scanner* mode (default; presents as a USB
#          Mass Storage device first, must be ejected to switch to
#          scanner mode, and on macOS the mass-storage driver claim
#          blocks our bulk access from user-space)
KNOWN_PIDS = {
    0x1641: "DR-P215 (scanner-only mode)",
    0x1642: "DR-P215 (CD-ROM + scanner mode)",
    0x1643: "P-208",
    0x1908: "DR-P215II",
}


def find_canon_dr() -> Optional[USBSession]:
    """Return an open USBSession for the first known Canon DR-series
    scanner, or None if none is plugged in."""
    for dev in list_usb_scanners():
        if dev.product_id in KNOWN_PIDS:
            try:
                return open_session(dev.vendor_id, dev.product_id)
            except USBError:
                return None
    return None
