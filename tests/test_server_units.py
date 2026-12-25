"""The systemd units and `server/` files in this repo match what the server runs.

They are copies: nothing installs them. Six timers ran on the box for months
with no copy here, and one unit had drifted (2026-12-25). Runs on the server
only; elsewhere there is nothing installed to compare with.

    venv/bin/python -m tests.test_server_units
"""
from __future__ import annotations

import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SYSTEMD = Path("/etc/systemd/system")


def pairs():
    for f in sorted([*ROOT.glob("*.service"), *ROOT.glob("*.timer")]):
        yield f, SYSTEMD / f.name
    for f in sorted((ROOT / "server").glob("*.d/*.conf")):
        yield f, SYSTEMD / f.parent.name / f.name
    yield ROOT / "server" / "nbs-snapshot", Path("/usr/local/bin/nbs-snapshot")


def main() -> int:
    if socket.gethostname() != "pallet":
        print("skipped: not the server")
        return 0
    bad = []
    for ours, installed in pairs():
        if not installed.exists():
            bad.append(f"{ours.name}: in the repo, not installed")
        elif ours.read_bytes() != installed.read_bytes():
            bad.append(f"{ours.name}: differs from {installed}")
    for unit in sorted([*SYSTEMD.glob("nbn-*.*"), *SYSTEMD.glob("nbs-*.*")]):
        if unit.suffix in (".service", ".timer") and not (ROOT / unit.name).exists():
            bad.append(f"{unit.name}: installed, no copy in the repo")
    for b in bad:
        print(f"  FAIL {b}")
    print("SOME CHECKS FAILED" if bad else "ALL PASS")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
