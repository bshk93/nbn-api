"""The contract checks added after the December 2026 audit: exception lengths
(§§ 3.3-3.6), a rival's restricted free agent (§ 3.15), the two-way conversion
trade freeze (§ 2.2), and an old deal's guarantees leaking onto a new one.

    venv/bin/python -m tests.test_contract_checks
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from routers import transactions as T  # noqa: E402
from routers.txn import rules as R  # noqa: E402

FAILS = []
CL = {"cap": 164961000, "apron1": 209015000, "apron2": 221686000, "ntmle_amount": 15044000,
      "tmle_amount": 6064000, "bae_amount": 5477000, "room_amount": 9366000}
SEASONS = ["26-27", "27-28", "28-29", "29-30", "30-31"]


def check(name, cond, extra=""):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}{(' — ' + str(extra)) if extra and not cond else ''}")
    if not cond:
        FAILS.append(name)


print("an old contract's guarantee doesn't reach the new one (§ 3.3)")
bio = {"salaries": {"25-26": "$0", "26-27": "$0"}, "guaranteed": {"25-26": "$0", "26-27": "$0"}}
sal, gtd, _, _ = R._retained_history(bio, "26-27", ["26-27", "27-28"])
check("the season the new deal pays is dropped", "26-27" not in gtd and "26-27" not in sal)
check("the earlier season stays", gtd == {"25-26": "$0"})
_, gtd, _, _ = R._retained_history(bio, "26-27")
check("with no new deal (a void) this season stays", gtd == bio["guaranteed"])

print("each exception has a maximum length")


def length(method, years, holds=None, ts=None):
    c = T.ContractIn(type="player", salaries={s: "$5,000,000" for s in SEASONS[:years]}, cap_holds=holds or {})
    return R._check_exception_length("PHX", method, c, ts or {}, 190_000_000, 190_000_000, CL)


for method, limit in (("ntmle", 4), ("tmle", 2), ("bae", 2), ("room_exception", 3)):
    check(f"{method}: {limit} years passes", length(method, limit) is None)
    check(f"{method}: {limit + 1} years fails", not length(method, limit + 1).passed)
check("a trailing free-agent hold isn't a year", length("bae", 3, {"28-29": "UFA"}) is None)
check("an option year is", length("bae", 3, {"28-29": "PLAYER_OPT"}) is not None)
check("cap space has no exception limit", length("cap_space", 5) is None)
check("a generic mle is judged as the bucket it resolves to",
      not length("mle", 3, ts={"mle_type": "tmle", "mle_used": 1}).passed)

print("a rival's restricted free agent needs an offer sheet (§ 3.15)")
saved = (T._build_team_map, T._rfa_eligibility)
T._build_team_map = lambda: {"rfa-guy": "ATL", "ufa-guy": "ATL"}
T._rfa_eligibility = lambda slug, bios, season: (slug == "rfa-guy", "")
bios = {"rfa-guy": {"name": "Guy, Rfa"}}
r = T._check_rfa_outside_signing("rfa-guy", "BOS", bios, "26-27")
check("another team is refused, naming the holder", r and not r.passed and "ATL" in r.message)
check("his own team is fine", T._check_rfa_outside_signing("rfa-guy", "ATL", bios, "26-27") is None)
check("an unrestricted player is fine", T._check_rfa_outside_signing("ufa-guy", "BOS", bios, "26-27") is None)
check("a player on no roster is fine", T._check_rfa_outside_signing("nobody", "BOS", bios, "26-27") is None)
T._build_team_map, T._rfa_eligibility = saved

print("conversion trade freeze: three months or December 15, whichever is first (§ 2.2)")
W = T._conversion_window
check("July: three months", W("a", "2026-08-01", {"a": ["2026-07-10"]}) == ("2026-07-10", "2026-10-10"))
check("November: December 15", W("a", "2026-12-01", {"a": ["2026-11-20"]}) == ("2026-11-20", "2026-12-15"))
check("after December 15: no freeze", W("a", "2027-01-10", {"a": ["2027-01-10"]}) == ("2027-01-10", "2027-01-10"))
check("a later conversion doesn't freeze an earlier trade", W("a", "2026-10-01", {"a": ["2026-11-20"]}) is None)
saved = T._load_transactions
T._load_transactions = lambda: [{"type": "convert_twoway", "date": "2026-11-20", "details": {"player": "a"}}]
body = T.TradeIn(transfers=[T.TradeTransfer(from_team="AAA", to_team="BBB",
                                            assets=[T.TradeAsset(type="player", slug="a")])])
check("the trade is refused before then",
      [c.passed for c in T._check_conversion_trade_restriction(body, {"txn_date": "2026-12-14"})] == [False])
check("and allowed on the day", not T._check_conversion_trade_restriction(body, {"txn_date": "2026-12-15"}))
T._load_transactions = saved

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("all checks passed")
