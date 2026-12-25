"""PUT /api/roster/{team} refuses a roster that would break something, and
holds _txn_lock from the read to the write.

    venv/bin/python -m tests.test_put_roster
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import HTTPException  # noqa: E402
from routers import players as pl, roster_picks as rp  # noqa: E402

FAILS = []
FILES = {}
WRITES = []
INFO = {"name": "t", "roles": ["rosters"]}


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def refused(status, body, team="GSW"):
    n = len(WRITES)
    try:
        rp.put_roster(team, body, INFO)
    except HTTPException as e:
        return e.status_code == status and len(WRITES) == n and not rp._txn_lock.locked()
    return False


def rows(*slugs):
    return {"rows": [{"SLUG": s} for s in slugs]}


rp.team_path = lambda team, kind: team.upper()
rp.read_csv = lambda path: (["SLUG"], [{"SLUG": s} for s in FILES[path]])
rp.write_csv = lambda path, h, r: WRITES.append((path, [x["SLUG"] for x in r], rp._txn_lock.locked()))
rp.get_roster_slugs = lambda: FILES
rp.log_write = lambda *a, **k: None
rp.odds_refresh.schedule = lambda *a, **k: None
pl.load_player_bios = lambda: {s: {"name": s} for s in ("a", "b", "c", "x")}
pl._scrub_trading_block = lambda *a, **k: None
FILES.update({"GSW": ["a", "b", "old-unknown"], "LAL": ["x"]})

check("missing rows is refused", refused(422, {}))
check("empty rows is refused", refused(422, {"rows": []}))
check("a blank slug is refused", refused(422, rows("a", "")))
check("the same player twice is refused", refused(422, rows("a", "a")))
check("an unknown player is refused", refused(422, rows("a", "nobody")))
check("a player on another roster is refused", refused(409, rows("a", "x")))
rp.put_roster("gsw", rows("a", "c", "old-unknown"), INFO)
check("a normal edit is written, under the lock", WRITES == [("GSW", ["a", "c", "old-unknown"], True)])
check("and the lock is released", not rp._txn_lock.locked())

if FAILS:
    print(f"{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("all checks passed")
