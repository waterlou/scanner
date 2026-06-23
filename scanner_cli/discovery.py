"""Device discovery via the macOS ImageCaptureCore framework.

Uses the public ``ICDeviceBrowser`` class to enumerate USB/network scanners
visible to the system. ``ICDeviceManager`` was removed in macOS 26's SDK;
``ICDeviceBrowser`` is the supported replacement.
"""

from __future__ import annotations

import objc
import time
from dataclasses import dataclass
from typing import Optional

from Foundation import NSObject, NSRunLoop, NSDate
import ImageCaptureCore as I


@dataclass
class ScannerInfo:
    name: str
    ica_uuid: str       # ICDevice.UUIDString() — stable across sessions
    product_kind: str
    serial: str
    transport: str
    location: str
    usb_vendor_id: int
    usb_product_id: int
    usb_location_id: int
    functional_unit_types: list[int]  # ICScannerFunctionalUnitType values
    system_symbol: str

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
        return (
            f"{self.name}  [{self.ica_uuid}]\n"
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

    def find(
        self, ica_uuid: Optional[str] = None, name: Optional[str] = None
    ) -> tuple[object, ScannerInfo]:
        devices = self.list()
        if ica_uuid:
            for d in devices:
                if d.ica_uuid == ica_uuid:
                    return self._raw_device(ica_uuid), d
            raise LookupError(f"No scanner with UUID={ica_uuid!r}")
        if name:
            needle = name.lower()
            matches = [d for d in devices if needle in d.name.lower()]
            if not matches:
                raise LookupError(f"No scanner matching name {name!r}")
            if len(matches) > 1:
                ids = ", ".join(f"{d.name}({d.ica_uuid})" for d in matches)
                raise LookupError(f"Multiple scanners match {name!r}: {ids}")
            return self._raw_device(matches[0].ica_uuid), matches[0]
        if not devices:
            raise LookupError("No scanners detected")
        if len(devices) > 1:
            ids = ", ".join(f"{d.name}({d.ica_uuid})" for d in devices)
            raise LookupError(
                f"Multiple scanners present; specify --device or --name: {ids}"
            )
        only = devices[0]
        return self._raw_device(only.ica_uuid), only

    def _raw_device(self, uuid: str) -> object:
        if self._delegate is None or uuid not in self._delegate._by_uuid:
            raise LookupError(f"Device {uuid!r} is no longer available")
        return self._delegate._by_uuid[uuid]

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
