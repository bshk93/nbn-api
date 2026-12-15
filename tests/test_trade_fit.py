"""POST /api/validate/trade-fit: the least outgoing salary a team needs to
take in an incoming salary.

`_trade_fit` searches the trade check's own helpers rather than restating the
rules, so these cases pin that each answer actually passes those helpers and
that a little less would not. Team salary is patched; nothing reads or writes
the data directory.

    venv/bin/python -m tests.test_trade_fit
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from routers import transactions as T  # noqa: E402

FAILS = []
SEASON = "26-27"
CL = {"cap": 165_000_000, "apron1": 209_000_000, "apron2": 222_000_000, "hard_cap": 260_000_000,
      "ntmle_amount": 0, "tmle_amount": 0, "room_amount": 0, "bae_amount": 0}


def check(name, cond, extra=""):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}{(' — ' + str(extra)) if extra else ''}")
    if not cond:
        FAILS.append(name)


def ctx(tpes=None, team_state=None):
    return {"bios": {}, "cur_season": SEASON, "cap_levels": {SEASON: CL},
            "team_state": team_state or {}, "trade_exceptions": {"AAA": tpes or []}}


def at_salary(full, ex_holds=None):
    T._compute_team_salary = lambda team, bios, season: full
    T._compute_team_salary_ex_holds = lambda team, bios, season: full if ex_holds is None else ex_holds


def one(inc, c):
    return T._trade_fit("AAA", [inc], c)["results"][0]


def passes(out, inc, full, c):
    sm = T._check_salary_matching("AAA", out, inc, full, c["cap_levels"], SEASON,
                                  team_state=c["team_state"], team_salary_ex_holds_before=full)
    return sm is None or sm.passed


print("\nover the cap, below the First Apron: § 4.2 tiers")
at_salary(190_000_000)
c = ctx()
for inc in (5_000_000, 20_000_000, 45_000_000):
    r = one(inc, c)
    out = r["min_outgoing"]
    check(f"${inc:,} in: ${out:,} out passes the real check", out is not None and passes(out, inc, 190_000_000, c))
    check(f"${inc:,} in: $1 less does not", not passes(out - 1, inc, 190_000_000, c))
    check(f"${inc:,} in: by matching", r["via"] == "match", r["via"])

print("\nabove the First Apron: § 4.3 outgoing + $250K")
at_salary(212_000_000)
r = one(30_000_000, ctx())
check("needs about the incoming less $250K", r["min_outgoing"] == 29_750_000, r)

print("\nunder the cap: room")
at_salary(140_000_000)
r = one(20_000_000, ctx())
check("nothing back when it fits under the cap", r["min_outgoing"] == 0 and r["via"] == "room", r)
r = one(40_000_000, ctx())
check("past the room, it has to match", r["min_outgoing"] and r["min_outgoing"] > 0, r)

print("\na banked Trade Exception")
at_salary(212_000_000)
tpe = [{"id": "x", "remaining": 12_000_000, "amount": 12_000_000, "expires_date": "2099-01-01", "acquired_date": "2026-07-01"}]
r = one(10_000_000, ctx(tpe))
check("covers it with nothing back", r["min_outgoing"] == 0 and r["via"] == "tpe", r)
r = one(15_000_000, ctx(tpe))
check("too big for it: back to matching", r["via"] == "match", r)
old = [{**tpe[0], "expires_date": "2000-01-01"}]
check("an expired one doesn't count", one(10_000_000, ctx(old))["via"] == "match")

print("\nhard cap")
at_salary(205_000_000)
hc = {"AAA": {SEASON: {"hard_cap": "first_apron"}}}
r = one(10_000_000, ctx(team_state=hc))
check("a first-apron hard cap forces enough back to stay under it",
      r["min_outgoing"] is not None and 205_000_000 - r["min_outgoing"] + 10_000_000 <= 209_000_000, r)

print("\nsecond apron")
at_salary(225_000_000)
check("single_leg is set at the Second Apron", T._trade_fit("AAA", [1_000_000], ctx())["single_leg"])
at_salary(190_000_000)
check("and not below it", not T._trade_fit("AAA", [1_000_000], ctx())["single_leg"])

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("all passed")
