# scanner-cli

A command-line tool for Apple Silicon Macs that drives the **Canon
imageFORMULA DR-P215II** and any other ICA-compliant scanner. On Apple
Silicon, Apple's built-in ImageCapture driver does **not** support the
DR-P215II anymore, so this tool ships a second backend that talks to
the scanner directly over USB using the SANE `canon_dr` protocol.

```
$ scanner list
CANON   DR-P215           [usb:1083:1642]  [backend=canon_dr]
    product=CANON   DR-P215           serial=FU103251
    transport=USB  location=bus=2 addr=3
    usb=0x1083:0x1642  loc=0x00000000
    units=feeder
```

```
$ scanner scan --name "P-215" -r 300 -m color -o out/page.jpg
Using: CANON   DR-P215   backend=canon_dr
Device: CANON    DR-P215   v1.13
Scanning: 300dpi color duplex=False → out/page.jpg
Wrote /Users/you/scans/page.jpg  (412318 bytes)
```

## Two backends, one CLI

| Backend | Used when | Needs sudo? |
|---------|-----------|-------------|
| `ica` (`ImageCaptureCore`) | Any scanner with a built-in macOS driver | no |
| `canon_dr` (pyusb + SANE protocol) | Canon DR-series (DR-P215II, P-208, etc.) with no macOS driver | yes (see below) |

Discovery merges both. The CLI picks the right backend per device and
prints which one it's using. For non-Canon scanners, the canonical ICA
path still works.

## Install

Requires macOS 11+ on Apple Silicon (or Intel — the `ica` backend works
either way; the `canon_dr` backend is needed on Apple Silicon for the
DR-P215II) and Python 3.10+.

```sh
cd scanner-cli
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

The install pulls `pyobjc-framework-ImageCaptureCore`, `pyusb`, and
`Pillow` — all native arm64 wheels, no compilation step.

## macOS security caveat for the `canon_dr` backend

The DR-P215II presents as a USB Mass Storage device. macOS auto-loads
its `IOUSBMassStorageDriver` kext and claims the interface — *and you
cannot reclaim that interface from user-space without either being
root, or having a code-signed `.app` bundle with the
`com.apple.security.device.usb` entitlement*. This is a hard Apple
Silicon security boundary, not a `pyusb` quirk: `scanimage` from
Homebrew `sane-backends` hits the same wall.

So the `canon_dr` backend needs privilege. `scanner-cli` gives you
three ways to grant it, in order of preference:

1. **NOPASSWD sudo** — one line in `/etc/sudoers.d/scanner-cli`:
   ```sh
   sudo visudo -f /etc/sudoers.d/scanner-cli
   # add:  yourname ALL=(ALL) NOPASSWD: /bin/sh -c *
   # (the wrapper uses /bin/sh -c "<command>" so the sudoers rule must match it)
   ```
   Fastest, no GUI dialog. The CLI auto-detects this and uses `sudo`
   transparently.

2. **osascript GUI dialog** — what happens by default. The first scan
   pops up a system authentication dialog (Touch ID / password). macOS
   caches the credentials for ~5 minutes, so subsequent scans within
   that window don't re-prompt.

3. **Code-signed `.app` bundle** — wrap the tool in a bundle with
   `com.apple.security.device.usb` and grant it access once in
   System Settings → Privacy & Security → USB. Not currently
   automated by this repo; see `packaging/` if you want to set it up.

The privilege is only required for the actual scan. `scanner list`
and `scanner info` always work as a normal user.

## Usage

### List attached scanners

```sh
$ scanner list
CANON   DR-P215           [usb:1083:1642]  [backend=canon_dr]
    product=CANON   DR-P215           serial=FU103251
    transport=USB  location=bus=2 addr=3
    usb=0x1083:0x1642  loc=0x00000000
    units=feeder
```

### Inspect a scanner

```sh
$ scanner info --name "P-215"
$ scanner info --device <UUID>          # ICA UUID
```

`--name` does a flexible substring match (literal or alphanumeric
stem, so `P-215` finds `CANON   DR-P215`).

### Scan to JPEG

```sh
# Default: 300 dpi color, A4-ish, simplex → ./scan-YYYYMMDD-HHMMSS.jpg
scanner scan --name "P-215"

# Specific output, resolution, color mode, page size
scanner scan --name "P-215" -o out/page.jpg -r 200 -m gray -s letter

# Duplex
scanner scan --name "P-215" --duplex -o out/duplex.jpg

# Force the flatbed (default: auto)
scanner scan --name "P-215" --unit flatbed -o out/flatbed.jpg
```

### Options reference

```
scanner [-h] [--timeout FLOAT] [--version] COMMAND ...

Commands:
  list         list attached scanners
  info         show details about a scanner   (--device UUID | --name SUBSTR)
  scan         scan and save to a JPEG file

scan options:
  -o, --output PATH          output file (default ./scan-<timestamp>.jpg)
  -d, --device UUID          ICA UUID (ICA scanners only)
      --name SUBSTR          substring of the scanner name
  -r, --resolution INT       DPI (default 300)
  -m, --mode {color,gray,bw} color mode (default color)
  -s, --size {auto,a4,a5,a6,b5,b6,letter,legal,executive}
                             document size for the feeder (default auto)
      --duplex               scan both sides
      --unit {flatbed,feeder}
                             which functional unit (default auto)
      --quality INT          JPEG quality 1-100 (default 90)
      --paper-length FLOAT   paper length in inches (canon_dr feeder; default 11)
      --scan-timeout FLOAT   per-phase timeout seconds (default 60)
```

## How it works

### `ica` backend (ImageCaptureCore)

Uses the public `ICDeviceBrowser` class (the one Apple still ships
in macOS 26's SDK) to discover scanners, then `ICScannerDevice` /
`ICScannerFunctionalUnit` to drive them. The session uses
`ICScannerTransferModeFileBased`, writes a TIFF to a temp directory,
and re-encodes it to JPEG with Pillow at the requested quality.

### `canon_dr` backend (pyusb + ported SANE protocol)

Reverse-engineered from SANE's `canon_dr.c` (`backend/canon_dr-cmd.h`
in upstream SANE) — a port that includes every command the DR-P215II
needs:

* `INQUIRY` (0x12) — verify the device is a scanner
* `TEST_UNIT_READY` (0x00) — wait for the feeder to load
* `RESERVE_UNIT` / `RELEASE_UNIT` (0x16/0x17) — exclusive session
* `SET_SCAN_MODE` (0xd6) and `SET_SCAN_MODE2` (0xe5) — pre-scan
  configuration (DF/buffer pages with the P-215 specific layout)
* `SET_WINDOW` (0x24) — scan window, resolution, color mode, JPEG
  compression
* `OBJECT_POSITION` (0x31) — load the next sheet
* `SCAN` (0x1b) — start the scan
* `READ` (0x28) — read scanned image data (chunks until EOF)
* `COR_CAL` (0xe1) with the v3 payload — coarse calibration
* `CANCEL` (0xd8) — abort an in-progress scan

Canon's USB framing is custom (12-byte header wrapping each SCSI CDB,
4-byte trailing status), not standard BOT/CBW. The reverse-engineered
details live in `scanner_cli/canon_dr/usb.py`.

The `canon_dr` backend negotiates JPEG compression in the scanner
itself (`WD_cmp_JPEG` with a Q-factor 0-7), so the bytes returned by
`READ` are already a valid JPEG — no re-encoding needed.

## Testing the protocol offline

```sh
.venv/bin/python tests/test_canon_dr.py
```

This exercises the SCSI command builders and window-descriptor
encoding without touching real USB. Useful when changing the protocol
layer.

## Troubleshooting

- **`No scanners detected`** for the DR-P215II — see the privilege
  caveats above; the `list` command itself does *not* need elevation.
  If `list` still shows nothing, check the USB cable and that the
  scanner is powered on. On macOS, also try
  `diskutil unmountDisk /dev/diskN` for any auto-mounted volumes the
  scanner exposes (e.g. `ONTOUCHLITE`).

- **`Access denied (insufficient permissions)`** during a scan —
  the privilege escalation didn't work. If you're using NOPASSWD
  sudo, double-check `/etc/sudoers.d/scanner-cli`. If you're using
  the osascript dialog, the user cancelled it or entered the wrong
  password.

- **`INQUIRY failed`** — the scanner returned an unexpected status.
  Power-cycle the scanner and retry.

- **Scan produces 0 bytes** — most likely the `READ` loop exited
  too early. The DR-P215 sometimes returns very short packets at the
  end of a JPEG-compressed scan; report this as a bug.

- **JPEG is huge** — lower `--quality` (1-100 on the CLI, mapped
  to the scanner's 0-7 Q-factor in `canon_dr`).

## Architecture

```
scanner_cli/
├── __init__.py
├── __main__.py        # `python -m scanner_cli ...`
├── cli.py             # argparse, dispatches to backend
├── discovery.py       # ICA + pyusb enumeration, merged
├── scanner.py         # ICA-based scan engine (other scanners)
├── privilege.py       # sudo / osascript privilege wrapper
└── canon_dr/
    ├── __init__.py
    ├── usb.py         # custom USB transport (12-byte header, 4-byte status)
    └── protocol.py    # SCSI command builders + CanonDRDriver

tests/
└── test_canon_dr.py   # offline unit tests for the protocol layer
```

## License

MIT. The `canon_dr` protocol is a clean-room Python port of SANE's
`canon_dr.c` (GPLv2+) by m. allan noah — this file is the
re-implementation, not a copy; the byte layouts are dictated by the
scanner firmware.
