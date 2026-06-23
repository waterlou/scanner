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

macOS venv gotcha
-----------------
On Apple Silicon, the ``osascript`` privileged helper does not preserve
the user's ``$HOME`` (it becomes ``/var/root``) and runs in a context
where pyenv's Python framework can't be reached. This causes a
``PermissionError: [Errno 1] Operation not permitted: '…/pyvenv.cfg'``
when the venv's Python starts under ``osascript``. The same is true
for plain ``sudo`` if it doesn't pass through the user's environment.

If you hit this, the cleanest workaround is to install scanner-cli to
a system Python (one of ``/usr/bin/python3``,
``/Library/Frameworks/Python.framework/Versions/Current/bin/python3``,
or any Homebrew ``python@3.x``) and call it from the elevated process.
Or set up NOPASSWD sudo for the specific command path so the unprivileged
parent invokes it as a child of the user shell (where the venv works).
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
        if a == ELEVATED_FLAG:
            continue
        if a == "--no-elevate":
            continue
        cleaned.append(a)
    return [sys.executable, "-m", "scanner_cli"] + cleaned + [ELEVATED_FLAG]


def strip_elevated_argv(argv: Sequence[str]) -> list[str]:
    """Return a copy of argv with the ELEVATED_FLAG removed (for argparse)."""
    return [a for a in argv if a != ELEVATED_FLAG]


def _osascript_elevate(argv: Sequence[str]) -> int:
    """Pop a macOS auth dialog and run ``argv`` as root via osascript.

    The whole argv is assembled into a single shell command line, then
    passed to ``do shell script "..." with administrator privileges``.
    Credentials are cached by ``sudo`` for the next ~5 minutes.
    """
    new_argv = _build_elevated_argv(argv)
    # Preserve the user's $HOME — without this, the osascript-elevated
    # helper gets $HOME=/var/root and pyenv-based venvs fail to start.
    home = os.environ.get("HOME", "")
    home_kv = f"HOME={shlex.quote(home)} " if home else ""
    shell_cmd = home_kv + " ".join(shlex.quote(a) for a in new_argv)
    applescript_str = shell_cmd.replace("\\", "\\\\").replace('"', '\\"')
    as_script = (
        f'do shell script "{applescript_str}" '
        f'with administrator privileges'
    )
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


def _sudo_elevate(argv: Sequence[str]) -> int:
    """Re-exec via ``sudo``. Requires NOPASSWD for the scanner command."""
    new_argv = _build_elevated_argv(argv)
    return subprocess.call(["sudo", "--"] + new_argv)


def run_elevated(argv: Sequence[str]) -> int:
    """Re-launch the CLI with the chosen elevation mechanism and wait for
    it to finish. Returns the child's exit code."""
    method = choose_elevation()
    if method == "root":
        return subprocess.call(_build_elevated_argv(argv))
    if method == "sudo":
        return _sudo_elevate(argv)
    return _osascript_elevate(argv)


def reexec_if_needed(argv: Sequence[str]) -> bool:
    """If we're not in elevated mode and elevation is available & needed,
    re-exec the CLI with the right privileges. Returns True if the re-exec
    was performed (and the caller should exit with the returned code)."""
    if ELEVATED_FLAG in argv:
        return False
    if "--no-elevate" in argv:
        return False
    method = choose_elevation()
    if method == "root":
        return False
    code = run_elevated(argv)
    raise SystemExit(code)
