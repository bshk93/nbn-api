"""`_validate_convert_twoway` never checked the § 3.12 minimum salary at all.

`_validate_sign`, `_validate_offer_sheet` and `_validate_extension` all run
`_check_minimum_salary` on the contract they're scoring; the new standard
contract a two-way conversion produces never got the same floor check —
confirmed by grepping every call site of `_check_minimum_salary` before this
was added. Added 2026-09-20 alongside `POST /api/self/convert_twoway`, which
needs a real minimum-salary check to exist before it can lean on it for its
own like-for-like § 2.2 gate (see that endpoint's docstring for why a floor
check alone — "not below the minimum" — still isn't "at the minimum").

    venv/bin/python -m tests.test_convert_twoway_minimum
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import routers.transactions as tx  # noqa: E402
from routers.transactions import ContractIn, ConvertTwoWayDetails  # noqa: E402

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


SEASON = "26-27"
SEASONS = ["26-27", "27-28", "28-29", "29-30", "30-31"]
CAP_LEVELS = {SEASON: {
    "ntmle_amount": 15044000, "tmle_amount": 6000000, "room_amount": 9366000, "bae_amount": 5400000,
    "cap": 164961000, "apron1": 209015000, "apron2": 221686000,
    "hard_cap": 230000000, "min_salary_scale": {"0": 1357763, "10+": 3000000},
}}


def validate(salary, draft_year=2024, roster_count=14, method="minimum", years=1, two_way=None,
             team_salary=180_000_000, state=None):
    tx._build_team_map = lambda: {"p": "PHX"}
    tx._count_standard_roster = lambda team, **kw: roster_count
    tx._compute_team_salary = lambda *a: team_salary
    tx._compute_team_salary_ex_holds = lambda *a: team_salary
    tx._signee_existing_hold = lambda *a: (0, False)
    bios = {"p": {"name": "TEST, PLAYER", "type": "two-way", "salaries": {},
                 "draft_year": draft_year,
                 **({"contracts": [{"salaries": {s: "$0" for s in SEASONS[:two_way]}}]} if two_way else {})}}
    ctx = {"bios": bios, "cur_season": SEASON, "cap_levels": CAP_LEVELS,
           "team_state": {"PHX": {SEASON: state}} if state else {}, "txn_date": "2026-08-08", "trade_exceptions": {}}
    contract = ContractIn(type="player", salaries={s: salary for s in SEASONS[:years]})
    details = ConvertTwoWayDetails(player="p", contract=contract, signing_method=method)
    return tx._validate_convert_twoway(details, ctx)


def find(checks, name):
    return next((c for c in checks if c.check == name), None)


print("_validate_convert_twoway now runs the § 3.12 floor check")

r = validate("$1,357,763", draft_year=2024)  # rookie-tier player at the rookie floor
check("a rookie priced at the rookie-tier minimum passes", find(r, "minimum_salary").passed)

r = validate("$500,000", draft_year=2024)
check("below the league floor is an error",
      find(r, "minimum_salary").level == "error" and not find(r, "minimum_salary").passed)

r = validate("$1,357,763", draft_year=2010)  # a real 10+-year veteran
check("a veteran priced at the rookie floor, below their own tier, warns",
      not find(r, "minimum_salary").passed and find(r, "minimum_salary").level == "warning")

print("conversions need real funding, a legal length and a matching minimum (§ 2.2)")
FUND = "signing_method_phx"
check("a blank method is an error", not find(validate("$5,000,000", method=None), "signing_method_declared_phx").passed)
check("over the NTMLE is an error", not find(validate("$16,000,000", method="ntmle"), FUND).passed)
check("within the NTMLE passes", find(validate("$5,000,000", method="ntmle", years=4), FUND) is None)
check("cap space over the cap is an error", not find(validate("$5,000,000", method="cap_space"), FUND).passed)
check("a BAE over its amount is an error", not find(validate("$6,000,000", method="bae"), FUND).passed)
check("5 years on the NTMLE is an error", not find(validate("$5,000,000", method="ntmle", years=5), "exception_length_phx").passed)
check("3 years on the BAE is an error", not find(validate("$5,000,000", method="bae", years=3), "exception_length_phx").passed)
TM = {"mle_type": "tmle", "mle_used": 1000000}
check("NTMLE after the TMLE is an error", not find(validate("$5,000,000", method="ntmle", state=TM), FUND).passed)
check("BAE after the TMLE is an error", not find(validate("$5,000,000", method="bae", state=TM), "salary_matching_phx").passed)
check("a 2-year minimum off a 1-year two-way is an error",
      not find(validate("$1,357,763", years=2, two_way=1), "conversion_length").passed)
check("a matching length passes", find(validate("$1,357,763", years=2, two_way=2), "conversion_length") is None)

print()
if FAILS:
    print(f"FAILED: {FAILS}")
    sys.exit(1)
print("ALL PASS")
