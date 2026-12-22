"""§ 7.1's cap hold on an unsigned first-round pick: 120% of the slot's rookie
scale, until he is signed, stashed or given up.

It counts in Team Salary and not in the ex-holds figure, signing him replaces
it, and it is not outgoing salary in a trade.

Rosters, scale and league year are patched; nothing here reads or writes live
data.

    venv/bin/python -m tests.test_draft_pick_hold
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import routers.cap_history as CH  # noqa: E402
import routers.transactions as T  # noqa: E402

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


TMP = Path(tempfile.mkdtemp())
T.DATA_DIR = CH.DATA_DIR = TMP
T.ROOKIE_SCALE_FILE = TMP / "rookie-scale.json"
HOLD = 14_748_000
T.ROOKIE_SCALE_FILE.write_text(json.dumps({"2026": [[HOLD, 15_485_760, 16_223_040, 20_457_253, 51_143_132]]}))
YEAR = ["26-27"]
T._current_league_year = lambda: YEAR[0]
T._pending_offer_hold = lambda team, season: 0

PICK = {"name": "PICK, TEST", "type": "draft-rights", "draft_year": 2026, "draft_round": 1, "draft_pick": 1}
BIOS = {
    "pick": PICK,
    "stashed": {**PICK, "stash": {"basis": "7.4"}},
    "second": {**PICK, "draft_round": 2, "draft_pick": 31},
    "signed": {**PICK, "type": "player", "salaries": {"26-27": "$14,748,000"}},
    "unscaled": {**PICK, "draft_year": 2025},
    "vet": {"name": "VET, TEST", "type": "player", "salaries": {"26-27": "$10,000,000"}},
    "ufa": {"name": "UFA, TEST", "type": "player", "salaries": {"26-27": "$5,000,000"},
            "cap_holds": {"26-27": "UFA"}},
}
TEAM_OF: dict[str, str] = {}
T._build_team_map = lambda: TEAM_OF
CAP = 165_000_000
LEVELS = {"26-27": {"cap": CAP, "apron1": 209_000_000, "apron2": 222_000_000}}


def roster(team, *slugs):
    for s in [s for s, t in TEAM_OF.items() if t == team]:
        del TEAM_OF[s]
    TEAM_OF.update({s: team for s in slugs})
    (TMP / f"{team.lower()}-roster.csv").write_text("SLUG\n" + "".join(f"{s}\n" for s in slugs))


print("\n_draft_rights_hold")
h = lambda slug, season="26-27": T._draft_rights_hold(BIOS[slug], season)
check("an unsigned 1st is charged Year 1 of his slot's scale", h("pick") == HOLD)
check("a stashed 1st carries none", h("stashed") == 0)
check("a 2nd-rounder carries none", h("second") == 0)
check("a signed pick carries none", h("signed") == 0)
check("no scale on file prices at 0", h("unscaled") == 0)
check("nothing before his first season", h("pick", "25-26") == 0)
check("nothing in a season that hasn't started", h("pick", "27-28") == 0)
YEAR[0] = "27-28"
check("...but it is charged once that season arrives and he is still unsigned", h("pick", "27-28") == HOLD)
YEAR[0] = "25-26"
check("the first season is charged even before the July 1 rollover", h("pick") == HOLD)
YEAR[0] = "26-27"

print("\nTeam Salary")
roster("LAL", "vet", "ufa", "pick", "second", "stashed")
full = T._compute_team_salary("LAL", BIOS, "26-27")
ex = T._compute_team_salary_ex_holds("LAL", BIOS, "26-27")
check("the hold is in Team Salary", full == 15_000_000 + HOLD)
check("...and not in the figure the aprons use", ex == 10_000_000)
rights = {r["slug"]: r["hold"] for r in CH._draft_rights("LAL", BIOS, "26-27")}
check("cap history lists each pick's hold", rights == {"pick": HOLD, "second": 0, "stashed": 0})
roster("BOS", "unscaled")
YEAR[0] = "25-26"
check("a hold that can't be priced is None, not 0", CH._draft_rights("BOS", BIOS, "25-26")[0]["hold"] is None)
YEAR[0] = "26-27"

print("\nsigning, renouncing")
T._count_standard_roster = lambda *a, **k: 14
b = T._signing_books("LAL", "pick", {"26-27": "$14,748,000"}, BIOS, "26-27", LEVELS)
check("signing him replaces the hold in cap room", b.funding_base == 15_000_000)
check("...leaves only the other holds", b.other_holds == 5_000_000)
check("...and adds the salary once to the apron figure", b.projected_ex_holds == 10_000_000 + HOLD)
ctx = {"bios": BIOS, "cur_season": "26-27", "txn_date": "2026-08-01", "cap_levels": LEVELS,
       "team_state": {}, "trade_exceptions": {}}
sheet = T._renounce_fact_sheet(T.RenounceDetails(player="pick"), ctx)
check("renouncing the rights frees the hold",
      sheet["hold_amount"] == HOLD and sheet["team_salary_after"] == 15_000_000)

print("\ntrades")
roster("BOS", "vet")
roster("LAL", "ufa", "pick")
trade = T.TradeIn(teams=["LAL", "BOS"], transfers=[
    {"from_team": "LAL", "to_team": "BOS", "assets": [{"type": "player", "slug": "pick"}]},
    {"from_team": "BOS", "to_team": "LAL", "assets": [{"type": "player", "slug": "vet"}]},
])
fs = T._trade_fact_sheet(trade, ctx)["teams"]
check("the hold is not outgoing salary", fs["LAL"]["outgoing_salary"] == 0)
check("...nor incoming salary", fs["BOS"]["incoming_salary"] == 0)
check("it leaves the sender's books", fs["LAL"]["projected_salary"] == 15_000_000)
check("...and lands on the receiver's", fs["BOS"]["projected_salary"] == HOLD)
check("the apron figure doesn't see it", fs["BOS"]["projected_salary_ex_holds"] == 0)
roster("LAL", "vet", "ufa")
roster("BOS", "pick")
check("...and matches Team Salary once the rosters have moved",
      T._compute_team_salary("LAL", BIOS, "26-27") == fs["LAL"]["projected_salary"]
      and T._compute_team_salary("BOS", BIOS, "26-27") == fs["BOS"]["projected_salary"])

print(f"\n{'all passed' if not FAILS else f'{len(FAILS)} FAILED: ' + ', '.join(FAILS)}")
sys.exit(1 if FAILS else 0)
