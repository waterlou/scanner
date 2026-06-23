"""Command-line interface for scanner-cli.

Subcommands:
  list     — list attached scanners (ICA + pyusb)
  info     — show details about one scanner
  scan     — scan and save to a JPEG file

Backends:
  * ``ica``        — ImageCaptureCore (works for any scanner with a
                     built-in macOS driver)
  * ``canon_dr``   — pyusb + the SANE ``canon_dr`` protocol, ported.
                     Used for the Canon DR-P215II and similar DR-series
                     units that have no Apple Silicon driver. Requires
                     elevated privileges (sudo / NOPASSWD / osascript
                     admin dialog) — see ``privilege.py``.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

from scanner_cli import __version__
from scanner_cli.discovery import ScannerBrowser
from scanner_cli.privilege import ELEVATED_FLAG, reexec_if_needed
from scanner_cli.privilege import strip_elevated_argv
import ImageCaptureCore as I


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------

def _color_for_mode(mode: str):
    # Local import — the ICA scanner module pulls in PyObjC which is heavy.
    from scanner_cli.scanner import ColorMode as IcaColorMode
    mapping = {
        "color": IcaColorMode.color,
        "gray":  IcaColorMode.gray,
        "bw":    IcaColorMode.bw,
    }
    return mapping[mode]


def _color_for_canon(mode: str):
    from scanner_cli.canon_dr import ColorMode as CanonColorMode
    return {
        "color": CanonColorMode.COLOR,
        "gray":  CanonColorMode.GRAY,
        "bw":    CanonColorMode.BW,
    }[mode]


def cmd_list(args: argparse.Namespace) -> int:
    browser = ScannerBrowser(timeout=args.timeout)
    devices = browser.list()
    if not devices:
        print("No scanners detected.")
        print(
            "  - Is the scanner powered on and connected via USB?",
            file=sys.stderr,
        )
        print(
            "  - On Apple Silicon, the Canon DR-P215II has no built-in macOS\n"
            "    driver — but scanner-cli will still detect it via USB if it's\n"
            "    plugged in (look for [backend=canon_dr]). If neither appears,\n"
            "    try `diskutil unmountDisk /dev/diskN` for any volumes it\n"
            "    has auto-mounted (e.g. ONTOUCHLITE).",
            file=sys.stderr,
        )
        return 1
    for d in devices:
        print(d.summary())
        print()
    return 0


def cmd_info(args: argparse.Namespace) -> int:
    browser = ScannerBrowser(timeout=args.timeout)
    try:
        raw, info = browser.find(ica_uuid=args.device, name=args.name)
    except LookupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(info.summary())
    return 0


def cmd_scan(args: argparse.Namespace) -> int:
    browser = ScannerBrowser(timeout=args.timeout)
    try:
        raw, info = browser.find(ica_uuid=args.device, name=args.name)
    except LookupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"Using: {info.name}  backend={info.backend}", file=sys.stderr)

    output = Path(args.output).expanduser() if args.output else _default_output()
    if info.backend == "canon_dr":
        return _scan_canon_dr(raw, info, args, output)
    return _scan_ica(raw, info, args, output)


def _scan_ica(raw, info, args, output: Path) -> int:
    from scanner_cli.scanner import ScanRequest, Scanner, UnitType

    req = ScanRequest(
        resolution=args.resolution,
        mode=_color_for_mode(args.mode),
        duplex=args.duplex,
        document_size=args.size,
        unit=UnitType(args.unit) if args.unit else None,
        jpeg_quality=args.quality,
        timeout=args.scan_timeout,
    )
    print(
        f"Scanning: {req.resolution}dpi {req.mode.value} "
        f"size={req.document_size} duplex={req.duplex} → {output}",
        file=sys.stderr,
    )
    try:
        result = Scanner(raw).scan(req, output)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"Wrote {result}  ({result.stat().st_size} bytes)", file=sys.stderr)
    return 0


def _scan_canon_dr(raw, info, args, output: Path) -> int:
    from scanner_cli.canon_dr import CanonDRDriver, ScanOptions, open_session

    # The actual USB access needs elevation. Re-exec if needed.
    reexec_if_needed(sys.argv)

    print(
        f"Scanning: {args.resolution}dpi {args.mode} duplex={args.duplex} → {output}",
        file=sys.stderr,
    )
    dev = raw  # USBScannerDevice
    try:
        sess = open_session(dev.vendor_id, dev.product_id)
    except Exception as exc:
        print(f"error: cannot open USB session: {exc}", file=sys.stderr)
        return 1
    try:
        driver = CanonDRDriver(sess, debug=args.debug)
        try:
            identity = driver.inquire()
        except Exception as exc:
            print(f"error: INQUIRY failed: {exc}", file=sys.stderr)
            return 1
        print(f"Device: {identity['vendor']} {identity['product']} v{identity['version']}",
              file=sys.stderr)

        opts = ScanOptions(
            resolution=args.resolution,
            mode=_color_for_canon(args.mode),
            duplex=args.duplex,
            jpeg_quality=max(0, min(7, (args.quality - 1) // 14)),  # 1-100 → 0-7
            paper_length_in=float(args.paper_length or 11.0),
        )
        data = driver.scan(opts)
    finally:
        sess.close()

    if not data:
        print("error: scan produced no data", file=sys.stderr)
        return 1
    output.write_bytes(data)
    print(f"Wrote {output}  ({len(data)} bytes)", file=sys.stderr)
    return 0


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------

def _default_output() -> Path:
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    return Path(f"scan-{ts}.jpg")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="scanner",
        description=(
            "Control ICA-compliant scanners (and Canon DR-series via pyusb) "
            "on Apple Silicon Macs and save scans to JPEG."
        ),
    )
    p.add_argument("--version", action="version", version=f"scanner {__version__}")
    p.add_argument(
        "--timeout",
        type=float,
        default=4.0,
        help="seconds to wait for device discovery (default: 4)",
    )

    sub = p.add_subparsers(dest="command", required=True, metavar="COMMAND")

    p_list = sub.add_parser("list", help="list attached scanners")
    p_list.set_defaults(func=cmd_list)

    p_info = sub.add_parser("info", help="show details about a scanner")
    g = p_info.add_mutually_exclusive_group()
    g.add_argument("--device", help="ICA UUID of the scanner")
    g.add_argument("--name", help="substring of the scanner's name")
    p_info.set_defaults(func=cmd_info)

    p_scan = sub.add_parser("scan", help="scan and save to a JPEG file")
    g = p_scan.add_mutually_exclusive_group()
    g.add_argument("--device", help="ICA UUID of the scanner")
    g.add_argument("--name", help="substring of the scanner's name")
    p_scan.add_argument(
        "-o", "--output",
        help="output file path (default: ./scan-<timestamp>.jpg)",
    )
    p_scan.add_argument(
        "-r", "--resolution", type=int, default=300,
        help="scan resolution in DPI (default: 300)",
    )
    p_scan.add_argument(
        "-m", "--mode", choices=["color", "gray", "bw"], default="color",
        help="color mode (default: color)",
    )
    p_scan.add_argument(
        "-s", "--size", default="auto",
        choices=["auto", "a4", "a5", "a6", "b5", "b6", "letter", "legal", "executive"],
        help="document size, mainly affects the feeder (default: auto)",
    )
    p_scan.add_argument(
        "--duplex", action="store_true",
        help="scan both sides (requires a feeder that supports duplex)",
    )
    p_scan.add_argument(
        "--unit", choices=["flatbed", "feeder"], default=None,
        help="which functional unit to use (default: auto)",
    )
    p_scan.add_argument(
        "--quality", type=int, default=90,
        help="JPEG quality 1-100 (default: 90)",
    )
    p_scan.add_argument(
        "--paper-length", type=float, default=11.0,
        help="paper length in inches for the DR-series feeder (default: 11)",
    )
    p_scan.add_argument(
        "--scan-timeout", type=float, default=60.0,
        help="per-phase timeout in seconds (default: 60)",
    )
    p_scan.add_argument(
        "--no-elevate", action="store_true",
        help="skip the admin-privilege prompt (will fail at USB claim; "
             "useful to test the protocol code path)",
    )
    p_scan.add_argument(
        "--debug", action="store_true",
        help="verbose USB-level logging (CDB bytes, response lengths, status)",
    )
    p_scan.set_defaults(func=cmd_scan)

    return p


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    argv = strip_elevated_argv(argv)
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
