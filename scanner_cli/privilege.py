"""Privilege escalation for the Canon DR-P215II USB backend.

The macOS mass-storage kernel driver claims the scanner's interface by
default. We can configure the device and read descriptors, but we cannot
``detach_kernel_driver`` / ``claim_interface`` without either:

  1. Running as root (sudo), or
  2. A code-signed ``.app`` bundle with the
     ``com.apple.security.device.usb`` entitlement.

Option 1 is the path of least surprise. We give the user three options,
in order of preference:

  a) **NOPASSWD sudo** (one-time ``visudo`` line) — fastest, no dialog.
  b) **osascript with administrator privileges** — GUI dialog, credentials
     cached by ``sudo`` for ~5 minutes.
  c) **Already root** — just run.

The elevation is implemented as a re-exec: the CLI detects that it needs
elevated access and re-launches itself with ``--internal-elevated-scan``,
which runs the scan code under the elevated process. The unprivileged
parent waits for the child to finish and propagates its exit code.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from typing import Sequence


# Markers used by the CLI to detect "I am the elevated child" mode.
ELEVATED_FLAG = "--internal-elevated-scan"


def _is_root() -> bool:
    return os.geteuid() == 0


def _has_nopasswd_sudo() -> bool:
    """True if ``sudo -n true`` succeeds without prompting for a password."""
    try:
        return subprocess.run(
            ["sudo", "-n", "true"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        ).returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def choose_elevation() -> str:
    """Return the elevation mechanism to use: 'root', 'sudo', or 'osascript'."""
    if _is_root():
        return "root"
    if _has_nopasswd_sudo():
        return "sudo"
    return "osascript"


def _build_elevated_argv(argv: Sequence[str]) -> list[str]:
    """Reconstruct the argv to be run with elevated privileges, stripping
    the auth-related options and prepending the elevated-mode flag."""
    cleaned: list[str] = []
    for a in argv[1:]:
        # Strip any prior elevated marker, in case of nested re-execs.
        if a == ELEVATED_FLAG:
            continue
        # Drop the explicit opt-out flag — it would propagate to the child
        # and break the elevated re-exec.
        if a == "--no-elevate":
            continue
        cleaned.append(a)
    return [sys.executable, "-m", "scanner_cli"] + cleaned + [ELEVATED_FLAG]


def strip_elevated_argv(argv: Sequence[str]) -> list[str]:
    """Return a copy of argv with the ELEVATED_FLAG removed (for argparse)."""
    return [a for a in argv if a != ELEVATED_FLAG]


def run_elevated(argv: Sequence[str]) -> int:
    """Re-launch the CLI with the chosen elevation mechanism and wait for
    it to finish. Returns the child's exit code."""
    new_argv = _build_elevated_argv(argv)
    method = choose_elevation()
    if method == "root":
        # We are already root, but the parent still re-execs to keep the
        # privileged code path identical to the others.
        return subprocess.call(new_argv)
    if method == "sudo":
        return subprocess.call(["sudo", "--"] + new_argv)
    # osascript path: build a single shell command line, then pass it to
    # `do shell script "..." with administrator privileges`. Credentials
    # are cached by sudo for the next ~5 minutes.
    shell_cmd = " ".join(shlex.quote(a) for a in new_argv)
    # AppleScript strings are double-quoted; escape backslashes & double
    # quotes that appear in the shell command.
    applescript_str = shell_cmd.replace("\\", "\\\\").replace('"', '\\"')
    as_script = f'do shell script "{applescript_str}" with administrator privileges'
    proc = subprocess.run(
        ["osascript", "-e", as_script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        sys.stderr.write(
            "error: failed to obtain administrator privileges "
            "(cancelled or wrong password?)\n"
        )
        if proc.stderr:
            sys.stderr.write(proc.stderr.decode("utf-8", errors="replace"))
    return proc.returncode


def reexec_if_needed(argv: Sequence[str]) -> bool:
    """If we're not in elevated mode and elevation is available & needed,
    re-exec the CLI with the right privileges. Returns True if the re-exec
    was performed (and the caller should exit with the returned code)."""
    if ELEVATED_FLAG in argv:
        return False  # already elevated
    if "--no-elevate" in argv:
        return False  # user explicitly opted out
    method = choose_elevation()
    if method == "root":
        # The caller is already root, but it asked for elevated mode
        # explicitly — nothing to do.
        return False
    code = run_elevated(argv)
    raise SystemExit(code)
