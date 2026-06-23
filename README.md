# scanner-cli

A small command-line tool for Apple Silicon Macs that drives the **Canon
imageFORMULA DR-P215II** (and most other ICA-compliant sheet-fed / flatbed
scanners) and writes pages to JPEG.

It talks directly to Apple's `ImageCaptureCore` framework via PyObjC, so it
uses the scanner driver that macOS already ships with — no Canon-supplied
driver required, no third-party kernel extensions, no Rosetta.

```
$ scanner scan --name "P-215" -r 200 -m color -s a4 -o page-001.jpg
Scanning: 200dpi color size=a4 duplex=False → page-001.jpg
Wrote /Users/you/scans/page-001.jpg  (412318 bytes)
```

## Install

Requires macOS 11+ on Apple Silicon and Python 3.10+.

```sh
cd scanner-cli
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

The first install pulls `pyobjc-framework-ImageCaptureCore` and `Pillow` —
both pip-install cleanly under Apple Silicon with no special flags.

If your machine doesn't already have permission to see the scanner, you may
be prompted by macOS the first time you run a scan ("scanner-cli would like
to access the camera/scanner"). Approve it.

## Usage

### List attached scanners

```sh
$ scanner list
Canon DR-P215II  [<UUID>]
    product=Canon imageFORMULA DR-P215II  serial=...
    transport=ICTransportTypeUSB  location=...
    usb=0x04a9:0x1908  loc=0x0a000000
    units=feeder
```

### Inspect a scanner

```sh
$ scanner info --name "P-215"
```

### Scan to JPEG

```sh
# Default: 300 dpi color, A4, simplex, JPEG quality 90 → ./scan-YYYYMMDD-HHMMSS.jpg
scanner scan --name "P-215"

# Specific output, resolution, color mode, page size
scanner scan --name "P-215" -o out/page.jpg -r 200 -m gray -s letter

# Duplex
scanner scan --name "P-215" --duplex -o out/duplex.jpg

# Force the flatbed instead of the feeder
scanner scan --name "P-215" --unit flatbed -o out/flatbed.jpg
```

`--device` and `--name` are mutually exclusive. `--name` does a case-insensitive
substring match. If only one scanner is attached you can omit both.

### Options reference

```
scanner [-h] [--timeout FLOAT] [--version] COMMAND ...

Commands:
  list         list attached scanners
  info         show details about a scanner   (--device UUID | --name SUBSTR)
  scan         scan and save to a JPEG file

scan options:
  -o, --output PATH          output file (default ./scan-<timestamp>.jpg)
  -d, --device UUID          ICA UUID
      --name SUBSTR          substring of the scanner name
  -r, --resolution INT       DPI (default 300)
  -m, --mode {color,gray,bw} color mode (default color)
  -s, --size {auto,a4,a5,a6,b5,b6,letter,legal,executive}
                             document size for the feeder (default auto)
      --duplex               scan both sides
      --unit {flatbed,feeder}
                             which functional unit (default auto)
      --quality INT          JPEG quality 1-100 (default 90)
      --scan-timeout FLOAT   per-phase timeout seconds (default 60)
```

## How it works

1. `ScannerBrowser` enumerates USB / network scanners via
   `ICDeviceManager.sharedDeviceManager()`. Devices are matched by `--name`
   substring or `--device` ICA unique id.
2. `Scanner` attaches a delegate to the picked `ICScannerDevice` and:
   - opens a session (`requestOpenSession`),
   - selects the right functional unit (flatbed vs. document feeder),
   - sets resolution, pixel data type, bit depth, document size, duplex,
   - calls `requestScan` and pumps the NSRunLoop until
     `device:didScanToPath:error:` fires,
   - closes the session.
3. The scan arrives as a temporary TIFF. Pillow re-encodes it to JPEG
   with the requested quality.

## Notes on the DR-P215II on Apple Silicon

The official Canon driver for the DR-P215II was last updated for macOS 10.14
on Intel and is not delivered for Apple Silicon. Whether `scanner-cli` works
out of the box depends on whether macOS's built-in generic scanner driver
recognises the unit:

- **It works** — you can run `scanner list`, see the device, and scan. Great.
- **It doesn't show up in `scanner list`** — the OS has no driver for it.
  In that case you have two options:
  1. **VueScan** ([hamrick.com](https://www.hamrick.com)) — paid, ships its
     own driver for the DR-P215II on Apple Silicon, and exposes a TWAIN
     bridge that other tools can also use. Easiest path.
  2. **SANE on macOS** — compile [`sane-backends`](https://gitlab.com/sane-
     project/backends) with USB access; the `canon_dr` backend supports the
     DR-P215II. Possible but non-trivial on macOS (no built-in
     `usb.h`-compatible USB stack in the same shape as Linux). You would
     then call `scanimage --format=jpeg > out.jpg` directly.

## Troubleshooting

- **`No scanners detected`** — confirm the scanner is on, plugged in, and
  visible to Image Capture.app. If Image Capture sees it but `scanner list`
  doesn't, the device is reporting a transport that PyObjC doesn't surface;
  file an issue with `system_profiler SPUSBDataType` output.
- **`Open session failed`** — usually a permission prompt. Re-run and accept
  the system dialog, or grant Full Disk Access / Scanner permission in
  System Settings → Privacy & Security.
- **`Timed out waiting for scan`** — paper jam, empty feeder, or a duplex
  page that the auto-detector can't size. Try `--size letter` or `--unit
  flatbed`.
- **JPEG is huge** — lower `--quality` (e.g. 75) or scan at `--resolution
  200`.

## Development

```sh
pip install -e .
python -m scanner_cli list
python -m scanner_cli scan --name "P-215" -o /tmp/test.jpg
```

## License

MIT.
