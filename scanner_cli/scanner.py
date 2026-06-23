"""Scan engine — drives an ICScannerDevice through one full scan cycle
and writes the result as a JPEG.

Synchronous, blocking: we spin an NSRunLoop between phase boundaries until
each delegate callback fires (or a timeout elapses). All callbacks are
delivered on the main run loop.
"""

from __future__ import annotations

import enum
import objc
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from Foundation import NSObject, NSRunLoop, NSDate
import ImageCaptureCore as I
from PIL import Image


# ---- Document type lookup -----------------------------------------------------
# Numbers taken from <ImageCaptureCore/ICScannerFunctionalUnits.h>. We translate
# the friendly CLI names to the ICScannerDocumentType enum values.
_DOC_TYPE = {
    "auto":      int(I.ICScannerDocumentTypeDefault),    # 0
    "default":   int(I.ICScannerDocumentTypeDefault),
    "a4":        int(I.ICScannerDocumentTypeA4),         # 1
    "b5":        int(I.ICScannerDocumentTypeB5),         # 2
    "letter":    int(I.ICScannerDocumentTypeUSLetter),   # 3
    "legal":     int(I.ICScannerDocumentTypeUSLegal),    # 4
    "a5":        int(I.ICScannerDocumentTypeA5),         # 5
    "executive": int(I.ICScannerDocumentTypeUSExecutive),
    "a3":        int(I.ICScannerDocumentTypeA3),
    "a6":        int(I.ICScannerDocumentTypeA6),
    "b6":        int(I.ICScannerDocumentTypeISOB6),
}


class ColorMode(str, enum.Enum):
    color = "color"
    gray = "gray"
    bw = "bw"


class UnitType(str, enum.Enum):
    flatbed = "flatbed"
    feeder = "feeder"


@dataclass
class ScanRequest:
    resolution: int = 300
    mode: ColorMode = ColorMode.color
    duplex: bool = False
    document_size: str = "auto"
    unit: Optional[UnitType] = None  # auto-pick if None
    jpeg_quality: int = 90
    timeout: float = 90.0


class _ScanError(RuntimeError):
    pass


class _ScanDelegate(NSObject):
    """Conforms to ICDeviceDelegate + ICScannerDeviceDelegate.

    All scan callbacks set a flag; the main thread spins NSRunLoop until
    the expected phase completes.
    """

    def init(self):
        self = objc.super(_ScanDelegate, self).init()
        if self is None:
            return None
        self._opened = False
        self._close_done = False
        self._scanned_paths: list[str] = []
        self._scan_complete = False
        self._select_done = False
        self._open_err: Optional[str] = None
        self._close_err: Optional[str] = None
        self._scan_err: Optional[str] = None
        self._select_err: Optional[str] = None
        return self

    # ---- ICDeviceDelegate ----

    def device_didOpenSessionWithError_(self, device, error):
        if error is not None:
            self._open_err = str(error.localizedDescription() or error)
        self._opened = True

    def device_didCloseSessionWithError_(self, device, error):
        if error is not None:
            self._close_err = str(error.localizedDescription() or error)
        self._close_done = True

    # ---- ICScannerDeviceDelegate ----

    def scannerDevice_didSelectFunctionalUnit_error_(self, scanner, fu, error):
        if error is not None:
            self._select_err = str(error.localizedDescription() or error)
        self._select_done = True

    def scannerDevice_didScanToURL_(self, scanner, url):
        if url is not None:
            self._scanned_paths.append(str(url.path() or url))

    def scannerDevice_didCompleteScanWithError_(self, scanner, error):
        if error is not None:
            self._scan_err = str(error.localizedDescription() or error)
        self._scan_complete = True


class Scanner:
    """Drives one scan operation on an already-discovered ICScannerDevice."""

    def __init__(self, device):
        self._device = device
        self._delegate = _ScanDelegate.alloc().init()
        self._device.setDelegate_(self._delegate)

    # ---- public API ---------------------------------------------------------

    def capabilities(self) -> dict:
        return {
            "name": str(self._device.name() or ""),
            "type": int(self._device.type() or 0),
            "transport": str(self._device.transportType() or ""),
            "uuid": str(self._device.UUIDString() or ""),
            "functional_unit_types": [
                int(n) for n in (self._device.availableFunctionalUnitTypes() or [])
            ],
        }

    def scan(self, req: ScanRequest, output: Path) -> Path:
        output = output.expanduser().resolve()
        output.parent.mkdir(parents=True, exist_ok=True)

        self._open_session(req.timeout)
        try:
            self._select_functional_unit(req, req.timeout)
            fu = self._device.selectedFunctionalUnit()
            if fu is None:
                raise _ScanError("No functional unit selected after requestSelect")
            self._configure(fu, req)
            self._request_scan(req.timeout)
            return self._finalize(output, req.jpeg_quality)
        finally:
            self._close_session(min(req.timeout, 10.0))

    # ---- internals ----------------------------------------------------------

    def _pump(self, predicate, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        runloop = NSRunLoop.currentRunLoop()
        while time.monotonic() < deadline:
            if predicate():
                return True
            runloop.runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.1))
        return predicate()

    def _open_session(self, timeout: float) -> None:
        self._delegate._opened = False
        self._delegate._open_err = None
        self._device.requestOpenSession()
        ok = self._pump(lambda: self._delegate._opened, timeout)
        if not ok:
            raise _ScanError("Timed out opening scanner session")
        if self._delegate._open_err:
            raise _ScanError(f"Open session failed: {self._delegate._open_err}")

    def _close_session(self, timeout: float) -> None:
        self._delegate._close_done = False
        try:
            self._device.requestCloseSession()
        except Exception:
            return
        self._pump(lambda: self._delegate._close_done, timeout)

    def _select_functional_unit(self, req: ScanRequest, timeout: float) -> None:
        # Pick which functional unit we want by ICScannerFunctionalUnitType.
        if req.unit == UnitType.flatbed:
            target_type = I.ICScannerFunctionalUnitTypeFlatbed
        elif req.unit == UnitType.feeder:
            target_type = I.ICScannerFunctionalUnitTypeDocumentFeeder
        else:
            # Auto: prefer feeder if duplex or a specific size is requested.
            target_type = (
                I.ICScannerFunctionalUnitTypeDocumentFeeder
                if (req.duplex or req.document_size != "auto")
                else I.ICScannerFunctionalUnitTypeFlatbed
            )

        available = set(int(t) for t in (self._device.availableFunctionalUnitTypes() or []))
        if target_type not in available:
            # Fall back to whatever the scanner has.
            if available:
                target_type = min(available)
            else:
                raise _ScanError("Scanner reports no functional units")

        self._delegate._select_done = False
        self._delegate._select_err = None
        self._device.requestSelectFunctionalUnit_(target_type)
        ok = self._pump(lambda: self._delegate._select_done, timeout)
        if not ok:
            raise _ScanError("Timed out selecting functional unit")
        if self._delegate._select_err:
            raise _ScanError(f"Select functional unit failed: {self._delegate._select_err}")

    def _configure(self, fu, req: ScanRequest) -> None:
        # Resolution (NSUInteger DPI).
        supported = fu.supportedResolutions()
        if supported is not None and supported.count() > 0:
            # Snap to the nearest supported resolution.
            wanted = int(req.resolution)
            best = min(supported, key=lambda v: abs(int(v) - wanted))
            fu.setResolution_(int(best))
        else:
            fu.setResolution_(int(req.resolution))

        # Pixel data type + bit depth.
        if req.mode == ColorMode.bw:
            fu.setPixelDataType_(I.ICScannerPixelDataTypeBW)
            fu.setBitDepth_(I.ICScannerBitDepth1Bit)
        elif req.mode == ColorMode.gray:
            fu.setPixelDataType_(I.ICScannerPixelDataTypeGray)
            fu.setBitDepth_(I.ICScannerBitDepth8Bits)
        else:  # color
            fu.setPixelDataType_(I.ICScannerPixelDataTypeRGB)
            fu.setBitDepth_(I.ICScannerBitDepth8Bits)

        # Document type for flatbed / feeder units that support it.
        if req.document_size in _DOC_TYPE:
            try:
                if fu.respondsToSelector_(objc.selector(None, b"setDocumentType:")):
                    fu.setDocumentType_(_DOC_TYPE[req.document_size])
            except Exception:
                pass

        # Duplex (only on ICScannerFunctionalUnitDocumentFeeder).
        if (
            req.duplex
            and int(fu.type() or 0) == I.ICScannerFunctionalUnitTypeDocumentFeeder
            and bool(getattr(fu, "supportsDuplexScanning", lambda: False)())
        ):
            try:
                fu.setDuplexScanningEnabled_(True)
            except Exception:
                pass

        # File-based transfer with a temp directory; framework will write TIFF
        # there, and we'll transcode to JPEG.
        from Foundation import NSURL
        self._tmpdir = Path(tempfile.mkdtemp(prefix="scanner-cli-"))
        self._device.setDownloadsDirectory_(NSURL.fileURLWithPath_(str(self._tmpdir)))
        self._device.setTransferMode_(int(I.ICScannerTransferModeFileBased))
        # Document name / UTI are not strictly required; leaving at defaults.

    def _request_scan(self, timeout: float) -> None:
        self._delegate._scan_complete = False
        self._delegate._scan_err = None
        self._delegate._scanned_paths = []
        self._device.requestScan()
        ok = self._pump(lambda: self._delegate._scan_complete, timeout)
        if not ok:
            try:
                self._device.cancelScan()
            except Exception:
                pass
            raise _ScanError("Timed out waiting for scan to complete")
        if self._delegate._scan_err:
            raise _ScanError(f"Scan failed: {self._delegate._scan_err}")
        if not self._delegate._scanned_paths:
            raise _ScanError("Scan completed but no file was produced")

    def _finalize(self, output: Path, jpeg_quality: int) -> Path:
        # If the feeder produced multiple pages (duplex), use the first one
        # by default. The framework writes one file per page; we transcode
        # the first to JPEG for a single-page result.
        src = Path(self._delegate._scanned_paths[0])
        if not src.exists():
            raise _ScanError(f"Scanner file missing: {src}")

        with Image.open(src) as im:
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            if output.suffix.lower() in (".jpg", ".jpeg"):
                im.save(output, "JPEG", quality=jpeg_quality, optimize=True)
            else:
                im.save(output)
        return output
