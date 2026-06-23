"""Command-line interface for scanner_cli."""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

from scanner_cli import __version__
from scanner_cli.discovery import ScannerBrowser
from scanner_cli.scanner import ColorMode, ScanRequest, Scanner, UnitType
import ImageCaptureCore as I


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _err(msg: str) -> "NoReturn":  # type: ignore[name-defined]
    print(f"error: {msg}", file=sys.stderr)
    raise SystemExit(2)


def _default_output() -> Path:
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    return Path(f"scan-{ts}.jpg")


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------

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
            "  - macOS's built-in ImageCapture drivers must support the device "
            "(Canon DR-P215II needs the system 'Canon Scanner Driver' on "
            "Intel Macs; on Apple Silicon try 'VueScan' or SANE if absent).",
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
    caps = Scanner(raw).capabilities()
    fut = caps.get("functional_unit_types", [])
    fut_names = []
    if I.ICScannerFunctionalUnitTypeFlatbed in fut:
        fut_names.append("flatbed")
    if I.ICScannerFunctionalUnitTypeDocumentFeeder in fut:
        fut_names.append("feeder")
    print(f"    live_fut=[{', '.join(fut_names) or 'none'}]  "
          f"transport={caps['transport']}")
    return 0


def cmd_scan(args: argparse.Namespace) -> int:
    browser = ScannerBrowser(timeout=args.timeout)
    try:
        raw, info = browser.find(ica_uuid=args.device, name=args.name)
    except LookupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"Using: {info.name}  [{info.ica_uuid}]", file=sys.stderr)

    req = ScanRequest(
        resolution=args.resolution,
        mode=ColorMode(args.mode),
        duplex=args.duplex,
        document_size=args.size,
        unit=UnitType(args.unit) if args.unit else None,
        jpeg_quality=args.quality,
        timeout=args.scan_timeout,
    )

    output = Path(args.output).expanduser() if args.output else _default_output()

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


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="scanner",
        description=(
            "Control ICA-compliant scanners (e.g. Canon DR-P215II) on Apple "
            "Silicon Macs and save scans to JPEG. Uses the native "
            "ImageCaptureCore framework, no third-party driver required."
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
        "-m", "--mode", choices=[m.value for m in ColorMode], default="color",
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
        "--unit", choices=[u.value for u in UnitType], default=None,
        help="which functional unit to use (default: auto)",
    )
    p_scan.add_argument(
        "--quality", type=int, default=90,
        help="JPEG quality 1-100 (default: 90)",
    )
    p_scan.add_argument(
        "--scan-timeout", type=float, default=60.0,
        help="per-phase timeout in seconds (default: 60)",
    )
    p_scan.set_defaults(func=cmd_scan)

    return p


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
