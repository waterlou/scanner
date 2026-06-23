"""Device discovery for scanner-cli.

Two sources, merged into one ``ScannerInfo`` list:

1. **ICA** (``ImageCaptureCore``) — macOS's own scanner framework. Works
   out of the box for any scanner that has a built-in macOS driver, but
   on Apple Silicon the DR-P215II has no such driver (Canon dropped
   support after Intel).

2. **pyusb** — direct USB enumeration. We only list devices whose
   (vendor, product) ID matches a known Canon DR-series unit. The actual
   USB access still needs elevated privileges; that is handled at the
   CLI layer, not here.
"""

from __future__ import annotations

import objc
import time
from dataclasses import dataclass, field
from typing import Optional

from Foundation import NSObject, NSRunLoop, NSDate
import ImageCaptureCore as I

from scanner_cli.canon_dr.usb import list_usb_scanners, USBScannerDevice


@dataclass
class ScannerInfo:
    name: str
    ica_uuid: str            # ICDevice.UUIDString() — empty for pyusb-only
    product_kind: str
    serial: str
    transport: str
    location: str
    usb_vendor_id: int
    usb_product_id: int
    usb_location_id: int
    functional_unit_types: list[int]  # ICScannerFunctionalUnitType values
    system_symbol: str
    backend: str = "ica"     # "ica" or "canon_dr" (pyusb)
    raw: object = field(default=None, repr=False)  # backend-specific handle

    @property
    def has_flatbed(self) -> bool:
        return I.ICScannerFunctionalUnitTypeFlatbed in self.functional_unit_types

    @property
    def has_feeder(self) -> bool:
        return I.ICScannerFunctionalUnitTypeDocumentFeeder in self.functional_unit_types

    def summary(self) -> str:
        units = []
        if self.has_flatbed:
            units.append("flatbed")
        if self.has_feeder:
            units.append("feeder")
        if I.ICScannerFunctionalUnitTypePositiveTransparency in self.functional_unit_types:
            units.append("positive-transparency")
        if I.ICScannerFunctionalUnitTypeNegativeTransparency in self.functional_unit_types:
            units.append("negative-transparency")
        unit_str = "+".join(units) if units else "unknown"
        backend_tag = f"  [backend={self.backend}]" if self.backend != "ica" else ""
        id_str = self.ica_uuid or f"usb:{self.usb_vendor_id:04x}:{self.usb_product_id:04x}"
        return (
            f"{self.name}  [{id_str}]"
            f"{backend_tag}\n"
            f"    product={self.product_kind or 'n/a'}  serial={self.serial or 'n/a'}\n"
            f"    transport={self.transport}  location={self.location or 'n/a'}\n"
            f"    usb=0x{self.usb_vendor_id:04x}:0x{self.usb_product_id:04x}  "
            f"loc=0x{self.usb_location_id:08x}\n"
            f"    units={unit_str}"
        )


class _DiscoveryDelegate(NSObject):
    """ICDeviceBrowserDelegate. Receives add/remove events."""

    def init(self):
        self = objc.super(_DiscoveryDelegate, self).init()
        if self is None:
            return None
        self._by_uuid: dict[str, object] = {}
        return self

    def deviceBrowser_didAddDevice_moreComing_(
        self, browser, device, moreComing: bool
    ):
        uid = str(device.UUIDString() or "")
        if uid:
            self._by_uuid[uid] = device

    def deviceBrowser_didRemoveDevice_moreGoing_(
        self, browser, device, moreGoing: bool
    ):
        uid = str(device.UUIDString() or "")
        self._by_uuid.pop(uid, None)


class ScannerBrowser:
    """One-shot scanner discovery."""

    def __init__(self, timeout: float = 4.0):
        self._timeout = timeout
        self._delegate: Optional[_DiscoveryDelegate] = None
        self._browser: Optional[object] = None

    def list(self) -> list[ScannerInfo]:
        infos = self._list_ica() + self._list_pyusb()
        # Dedupe by (vendor_id, product_id, serial) so an entry reported by
        # both backends (unlikely but possible) doesn't appear twice.
        seen: set[tuple] = set()
        unique: list[ScannerInfo] = []
        for info in infos:
            key = (info.usb_vendor_id, info.usb_product_id, info.serial)
            if key in seen:
                continue
            seen.add(key)
            unique.append(info)
        return unique

    def _list_ica(self) -> list[ScannerInfo]:
        self._delegate = _DiscoveryDelegate.alloc().init()
        self._browser = I.ICDeviceBrowser.alloc().init()
        self._browser.setDelegate_(self._delegate)
        # Only ask for scanners — not cameras.
        self._browser.setBrowsedDeviceTypeMask_(I.ICDeviceTypeMaskScanner)
        self._browser.start()

        runloop = NSRunLoop.currentRunLoop()
        deadline = time.monotonic() + self._timeout
        while time.monotonic() < deadline:
            runloop.runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.1))

        # Give the discovery pipeline a brief moment to settle.
        end = time.monotonic() + 0.4
        while time.monotonic() < end:
            runloop.runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.1))

        try:
            self._browser.stop()
        except Exception:
            pass

        infos = []
        for uid, device in self._delegate._by_uuid.items():
            try:
                infos.append(self._info_for(device))
            except Exception:
                continue
        return infos

    def _list_pyusb(self) -> list[ScannerInfo]:
        """List Canon DR-series scanners via raw USB enumeration.

        This does *not* claim the interface, so it works without sudo —
        it just shows up whether the device is present at the USB level.
        """
        from scanner_cli.canon_dr import KNOWN_PIDS
        out: list[ScannerInfo] = []
        for dev in list_usb_scanners():
            if dev.product_id not in KNOWN_PIDS:
                continue
            out.append(ScannerInfo(
                name=dev.product_string,
                ica_uuid="",
                product_kind=dev.product_string,
                serial=dev.serial or "",
                transport="USB",
                location=f"bus={dev.bus} addr={dev.address}",
                usb_vendor_id=dev.vendor_id,
                usb_product_id=dev.product_id,
                usb_location_id=0,
                functional_unit_types=[I.ICScannerFunctionalUnitTypeDocumentFeeder],
                system_symbol="",
                backend="canon_dr",
                raw=dev,
            ))
        return out

    def find(
        self, ica_uuid: Optional[str] = None, name: Optional[str] = None
    ) -> tuple[object, ScannerInfo]:
        devices = self.list()
        if ica_uuid:
            for d in devices:
                if d.ica_uuid == ica_uuid:
                    return self._raw_device(d), d
            raise LookupError(f"No scanner with UUID={ica_uuid!r}")
        if name:
            needle = name.lower()
            # Match the literal substring, or — when the needle is short —
            # match on the alphanumeric-only "stem" of the name, so things
            # like "P-215" still find "CANON   DR-P215".
            def _stem(s: str) -> str:
                return "".join(c for c in s.lower() if c.isalnum())
            matches = [
                d for d in devices
                if needle in d.name.lower() or needle in _stem(d.name)
                or _stem(d.name).endswith(needle.replace("-", ""))
            ]
            if not matches:
                raise LookupError(f"No scanner matching name {name!r}")
            if len(matches) > 1:
                ids = ", ".join(
                    f"{d.name}({d.ica_uuid or 'usb'})" for d in matches
                )
                raise LookupError(f"Multiple scanners match {name!r}: {ids}")
            return self._raw_device(matches[0]), matches[0]
        if not devices:
            raise LookupError("No scanners detected")
        if len(devices) > 1:
            ids = ", ".join(
                f"{d.name}({d.ica_uuid or 'usb'})" for d in devices
            )
            raise LookupError(
                f"Multiple scanners present; specify --device or --name: {ids}"
            )
        only = devices[0]
        return self._raw_device(only), only

    def _raw_device(self, info: ScannerInfo) -> object:
        if info.backend == "canon_dr":
            return info.raw  # already the USBScannerDevice
        if self._delegate is None or info.ica_uuid not in self._delegate._by_uuid:
            raise LookupError(f"Device {info.ica_uuid!r} is no longer available")
        return self._delegate._by_uuid[info.ica_uuid]

    @staticmethod
    def _info_for(device) -> ScannerInfo:
        # functional_unit_types on ICScannerDevice: NSArray<NSNumber*>
        fut = device.availableFunctionalUnitTypes()
        types = [int(n) for n in fut] if fut is not None else []

        return ScannerInfo(
            name=str(device.name() or ""),
            ica_uuid=str(device.UUIDString() or ""),
            product_kind=str(device.productKind() or ""),
            serial=str(device.serialNumberString() or ""),
            transport=str(device.transportType() or ""),
            location=str(device.locationDescription() or ""),
            usb_vendor_id=int(device.usbVendorID() or 0),
            usb_product_id=int(device.usbProductID() or 0),
            usb_location_id=int(device.usbLocationID() or 0),
            functional_unit_types=types,
            system_symbol=str(device.systemSymbolName() or ""),
        )
