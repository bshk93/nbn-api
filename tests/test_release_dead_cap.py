"""What a release leaves on the books (§ 5.1, § 5.2).

`stretch_years` used to be taken as given: -1 erased the dead cap and 30
spread $60M to $2M a year. Only 2n+1 is legal now. And a team that releases
the same player twice owes both amounts; the second row used to replace the
first.

Nothing here touches the live data dir: bios, rosters, the deadcap CSV and the
audit log are all on a temp directory.

    venv/bin/python -m tests.test_release_dead_cap
"""
from __future__ import annotations

import copy
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402

import routers.audit as audit  # noqa: E402
import routers.transactions as t  # noqa: E402
import routers.waivers as w  # noqa: E402
from routers.storage import read_csv  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}{(' — ' + str(extra)) if extra and not cond else ''}")
    if not cond:
        FAILS.append(name)


SEASON, TODAY = "26-27", "2026-12-24"
INFO = {"name": "tester", "roles": []}
BIO = {"name": "TEST, PLAYER", "type": "player",
       "salaries": {"25-26": "$9", "26-27": "$30,000,000", "27-28": "$30,000,001",
                    "28-29": "$40,000,000", "29-30": "$50,000,000"},
       "cap_holds": {"28-29": "TEAM_OPT", "29-30": "UFA"}}

tmp = Path(tempfile.mkdtemp())
audit.EDITS_FILE = tmp / "edits.jsonl"
t.DATA_DIR = w.DATA_DIR = tmp
bios = {}
t.load_player_bios = lambda: copy.deepcopy(bios)
t.save_player_bios = lambda b: None
t._build_team_map = lambda: {"p": "BKN"}
t._season_for_date = w._season_for_date = lambda d: SEASON
t._scrub_trading_block = lambda *a, **k: None
t._count_standard_roster = lambda team: 15
t.log_write = lambda *a, **k: None
DEADCAP = tmp / "bkn-deadcap.csv"


def verdict(stretch, bio=BIO):
    ctx = {"bios": {"p": bio}, "cur_season": SEASON, "cap_levels": {}, "team_state": {},
           "txn_date": TODAY, "trade_exceptions": {}}
    found = [c for c in t._validate_release(t.ReleaseDetails(player="p", stretch_years=stretch), ctx)
             if c.check == "stretch_length"]
    return found[0] if found else None


def release(stretch=None, row=None):
    bios["p"] = copy.deepcopy(BIO)
    (tmp / "bkn-roster.csv").write_text("SLUG\np\n")
    DEADCAP.unlink(missing_ok=True)
    if row:
        DEADCAP.write_text(row)
    return t._apply_release(t.ReleaseDetails(player="p", stretch_years=stretch), TODAY, INFO)[1]


def owed_row():
    return next((r for r in read_csv(DEADCAP)[1] if r["SLUG"] == "p"), None)


print("stretch length")
check("no stretch, no check", verdict(None) is None)
check("two years owed stretch to 5 (the option and hold don't count)", verdict(5).passed)
for bad in (-1, 0, 1, 4, 6, 30):
    r = verdict(bad)
    check(f"{bad} is an error", r and not r.passed and r.level == "error")
unowed = {**BIO, "salaries": {"26-27": "$1,000,000"}, "cap_holds": {"26-27": "NON_GTD"}}
check("nothing owed, nothing to stretch", not verdict(1, unowed).passed)

print("the schedule")
dead = release(5)
check("five seasons from this one", list(dead) == ["26-27", "27-28", "28-29", "29-30", "30-31"], dead)
check("even, remainder last", dead["26-27"] == "$12,000,000" and dead["30-31"] == "$12,000,001", dead)
sheet = t._release_fact_sheet("p", {"bios": {"p": BIO}, "cur_season": SEASON, "txn_date": TODAY})
check("the fact sheet matches what the release writes",
      sheet["stretch"] == {s: t._parse_dollar(v) for s, v in dead.items()}, sheet)
check("...and gives the original schedule",
      sheet["original"] == {"26-27": 30_000_000, "27-28": 30_000_001} and sheet["stretch_years"] == 5, sheet)
for bad in (0, -1):
    try:
        release(bad)
        check(f"apply refuses {bad} even when forced", False)
    except HTTPException as e:
        check(f"apply refuses {bad} even when forced", e.status_code == 422)

print("released twice by the same team")
EARLIER = "SLUG,26-27,28-29\nq,7,\np,\"$5,000,000\",\"$4,000,000\"\n"
dead = release(row=EARLIER)
row = owed_row()
check("the amounts add up", (row["26-27"], row["27-28"], row["28-29"])
      == ("$35,000,000", "$30,000,001", "$4,000,000"), row)
check("the ledger records this release only", dead == {"26-27": "$30,000,000", "27-28": "$30,000,001"}, dead)

print("...and claimed off waivers")
w._apply_sign = lambda *a, **k: None
w._forward_contract = lambda *a: {"salaries": {"26-27": "$1"}}
txn = {"id": "x", "date": TODAY, "details": {"player": "p", "team": "BKN", "dead_cap": dead, "_snapshot": {}}}
w._apply_waiver_transfer(txn, {"team": "PHX"}, TODAY, INFO)
row = owed_row()
check("only this release's dead cap comes off", (row["26-27"], row["27-28"], row["28-29"])
      == ("$5,000,000", "", "$4,000,000"), row)
dead = release()
w._apply_waiver_transfer({**txn, "details": {**txn["details"], "dead_cap": dead}}, {"team": "PHX"}, TODAY, INFO)
check("with nothing else owed the row goes", owed_row() is None)

if FAILS:
    print(f"\n{len(FAILS)} failed")
    sys.exit(1)
print("\nall passed")
