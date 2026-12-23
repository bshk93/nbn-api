"""resolve_discord_fa_signings._option_season: which season an old option post
is about. 74 options were filed a season early until 2026-12-23.

    venv/bin/python -m tests.test_discord_option_season
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from resolve_discord_fa_signings import _option_season  # noqa: E402

CASES = [
    ("a June post naming the season just played means the next one", "21-22", "2022-06-11", "22-23"),
    ("a June post naming no season means the next one", "", "2024-06-13", "24-25"),
    ("a June post naming the right season is kept", "23-24", "2023-06-10", "23-24"),
    ("a July post naming no season", "", "2021-07-17", "21-22"),
    ("a November post in the late 2020 offseason", "", "2020-11-10", "20-21"),
    ("a later stated season is never pulled back", "25-26", "2024-10-20", "25-26"),
]


def main():
    fails = 0
    for name, stated, date, want in CASES:
        ok = _option_season(stated, date) == want
        fails += not ok
        print(f"  [{'ok' if ok else 'FAIL'}] {name}")
    print("ALL PASS" if not fails else f"FAILED: {fails}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
