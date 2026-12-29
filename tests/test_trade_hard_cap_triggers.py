"""The hard caps a trade sets on its own: § 4.4 aggregation, § 4.3 contagion,
and § 1.4's rule that one made after the regular season lands on next season.

`_apply_trade` works these out after it has written the rosters. Until
2026-12-22 the § 4.4 test used those post-trade salaries as if they were the
pre-trade ones, so a team that crossed the First Apron in the trade was judged
by the wrong limit.

Rosters, team state and every other store are patched into a temp directory or
memory; nothing here reads or writes live data.

    venv/bin/python -m tests.test_trade_hard_cap_triggers
"""
from __future__ import annotations

import copy
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import routers.transactions as T  # noqa: E402
import routers.txn.picks as P  # noqa: E402

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


TMP = Path(tempfile.mkdtemp())
T.DATA_DIR = TMP
T.CAP_LEVELS_FILE = TMP / "cap-levels.json"
M = 1_000_000
CAP, APRON1, APRON2 = 165 * M, 209 * M, 222 * M
LEVELS = {"26-27": {"cap": CAP, "apron1": APRON1, "apron2": APRON2}}
T.CAP_LEVELS_FILE.write_text(json.dumps(LEVELS))
T.season_calendar.regular_season_bounds = lambda s: ("2026-10-20", "2027-04-11") if s == "26-27" else None

BIOS: dict = {}
STATE: dict = {}
TEAM_OF: dict = {}
T.load_player_bios = lambda: BIOS
T._build_team_map = lambda: TEAM_OF
T._pending_offer_hold = lambda team, season: 0
T.load_picks = lambda: []
T.save_picks = lambda picks: None
T._load_conveyance_store_for_shadow_check = lambda: None
T._trade_leg_ownership_problems = lambda *a, **k: []
# The pick-term checks live in txn/picks.py and look these up there.
P.load_picks = T.load_picks
P._load_conveyance_store_for_shadow_check = T._load_conveyance_store_for_shadow_check
T._scrub_trading_block = lambda *a, **k: None
T.load_trade_exceptions = lambda: {}
T.save_trade_exceptions = lambda d: None
T.log_write = lambda *a, **k: None
T.load_team_state = lambda: copy.deepcopy(STATE)


def save_state(s):
    STATE.clear()
    STATE.update(s)


T.save_team_state = save_state


def run(outs, ins, other, date="2026-12-20", **trade_kw):
    """ATL sends players paid `outs` for players paid `ins`, with `other` in
    salary staying put. Returns (ATL's pre-trade failing legs, team state)."""
    BIOS.clear(), STATE.clear(), TEAM_OF.clear()

    def add(slug, team, sal):
        BIOS[slug] = {"name": slug, "type": "player", "salaries": {"26-27": f"${sal:,}"}}
        TEAM_OF[slug] = team

    add("stay", "ATL", other)
    for i, s in enumerate(outs):
        add(f"out{i}", "ATL", s)
    for i, s in enumerate(ins):
        add(f"in{i}", "BOS", s)
    # BOS stays far above the Second Apron, so only ATL's result varies.
    add("bos-stay", "BOS", 300 * M)
    for team in ("ATL", "BOS"):
        (TMP / f"{team.lower()}-roster.csv").write_text(
            "SLUG\n" + "".join(f"{s}\n" for s, t in TEAM_OF.items() if t == team))
    legs = T._aggregating_legs(
        "ATL", [f"out{i}" for i in range(len(outs))], sum(outs), sum(ins), sum(ins),
        other + sum(outs), other + sum(outs), BIOS, LEVELS, "26-27")
    trade = T.TradeIn(transfers=[
        {"from_team": "ATL", "to_team": "BOS",
         "assets": [{"type": "player", "slug": f"out{i}"} for i in range(len(outs))]},
        {"from_team": "BOS", "to_team": "ATL",
         "assets": [{"type": "player", "slug": f"in{i}"} for i in range(len(ins))]},
    ], **trade_kw)
    T._apply_trade(trade, date, {"name": "test"}, "t1")
    return legs, copy.deepcopy(STATE)


cap_of = lambda st, season="26-27": st.get("ATL", {}).get(season, {}).get("hard_cap")

print("\nthe trading block hears who left and who dealt a pick")
SCRUBS = []
T._scrub_trading_block = lambda removals, bios, pick_teams=(): SCRUBS.append((removals, pick_teams))
_problems = T._unrecorded_pick_problems
T.load_picks = lambda: [{"YEAR": "2027", "ROUND": "1", "ORIG": "ORL", "OWNER": "ATL"}]
T._handle_pick_retrade = lambda *a, **k: None
T._normalize_pick_bands = lambda *a, **k: False
T._unrecorded_pick_problems = lambda *a, **k: []
BIOS.update({"p1": {"name": "ONE, PLAYER", "salaries": {}}})
TEAM_OF.update({"p1": "BOS"})
(TMP / "atl-roster.csv").write_text("SLUG\n")
(TMP / "bos-roster.csv").write_text("SLUG\np1\n")
T._apply_trade(T.TradeIn(transfers=[
    {"from_team": "ATL", "to_team": "BOS", "assets": [{"type": "pick", "year": 2027, "round": 1, "orig": "ORL"}]},
    {"from_team": "BOS", "to_team": "ATL", "assets": [{"type": "player", "slug": "p1"}]}]), "2026-12-20", {"name": "test"}, "t0")
check("the player's old team and the pick's old team", SCRUBS == [({"BOS": {"p1"}}, ["ATL"])])
T.load_picks, T._unrecorded_pick_problems = (lambda: []), _problems
T._scrub_trading_block = lambda *a, **k: None

print("\n§ 4.4 aggregation is judged on the salary before the trade")
# $210M before, $195M after. Above the First Apron a leg only covers itself
# + $250K, so $25M back needs both players: aggregation. From $195M each $20M
# leg would cover it by § 4.2's tiers, which is how the old code missed it.
legs, st = run([20 * M, 20 * M], [25 * M], 170 * M)
check("above the First Apron before, below it after: both legs fail", legs == ["out0", "out1"])
check("...and the Second Apron hard cap is set", cap_of(st) == "second_apron")
# The same trade from $200M: each leg covers it alone.
legs, st = run([20 * M, 20 * M], [25 * M], 160 * M)
check("below the First Apron the same trade aggregates nothing", legs == [])
check("...and sets no hard cap", cap_of(st) is None)
legs, st = run([10 * M, 10 * M], [20 * M], 170 * M)
check("below the First Apron, needing both players is aggregation",
      legs == ["out0", "out1"] and cap_of(st) == "second_apron")

print("\nCap room (§ 1.4): nothing is matched, so nothing is aggregated")
legs, st = run([5 * M, 5 * M], [30 * M], 120 * M)
check("no failing legs when the trade fits in cap room", legs == [])
check("no hard cap", cap_of(st) is None)

print("\n§ 1.4 timing")
args = ([20 * M], [27 * M], 180 * M)
check("during the season it is this season's", T._trade_hard_cap_season("2026-12-20") == "26-27")
check("the last regular-season day still counts", T._trade_hard_cap_season("2027-04-11") == "26-27")
check("the day after is next season's", T._trade_hard_cap_season("2027-04-12") == "27-28")
check("no schedule on file: the trade's own season", T._trade_hard_cap_season("2027-07-02") == "27-28")
_, st = run(*args)
check("a December trade caps 26-27", cap_of(st) == "first_apron" and cap_of(st, "27-28") is None)
_, st = run(*args, date="2027-06-20")
check("a June trade caps 27-28", cap_of(st, "27-28") == "first_apron" and cap_of(st) is None)
_, st = run([20 * M], [20 * M], 180 * M, date="2027-06-20", is_sign_and_trade=True)
check("so does a June sign-and-trade", cap_of(st, "27-28") == "first_apron" and cap_of(st) is None)
_, st = run([], [5 * M], 180 * M, date="2027-06-20", exceptions={"ATL": "ntmle"})
check("a June NTMLE absorption caps 27-28", cap_of(st, "27-28") == "first_apron" and cap_of(st) is None)
check("...and spends 26-27's exception", st["ATL"]["26-27"]["mle_used"] == 5 * M
      and not st["ATL"]["27-28"].get("mle_used"))

print("\n§ 4.3 in a split trade: only the salary the exception didn't pay for")
split = dict(exceptions={"ATL": "tmle"}, exception_players={"ATL": ["in1"]})
_, st = run([10 * M], [15 * M, 5 * M], 180 * M, **split)
check("the matched part is over + $250K: First Apron", cap_of(st) == "first_apron")
_, st = run([10 * M], [10 * M, 5 * M], 180 * M, **split)
check("the matched part isn't: only the TMLE's Second Apron cap", cap_of(st) == "second_apron")
_, st = run([], [5 * M], 180 * M, exceptions={"ATL": "tmle"})
check("an exception that paid for everything sets no First Apron cap", cap_of(st) == "second_apron")
_, st = run([10 * M], [15 * M], 180 * M, exceptions={"ATL": None})
check("an exception left blank isn't one", cap_of(st) == "first_apron")
tpe = T.TradeIn(transfers=[], tpe_usage={"ATL": "x"})
check("a TPE triggers nothing (§ 4.1a)",
      T._apron1_trigger_incoming(tpe, "ATL", 15 * M, {}, {}, "26-27") == 0)

print("\n" + "=" * 40)
print(f"FAILED ({len(FAILS)}): {FAILS}" if FAILS else "ALL PASS")
sys.exit(1 if FAILS else 0)
