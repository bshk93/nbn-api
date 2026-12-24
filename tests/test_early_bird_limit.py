"""§ 3.8 limits by Bird tier: the Early Bird Year 1 limit and 2-season minimum,
and the Non-Bird Year 1 limit.

    venv/bin/python -m tests.test_early_bird_limit
"""
import sys

from routers.txn.models import ContractIn, SignDetails
from routers.txn.rules import (_check_early_bird_length, _check_early_bird_year1,
                               _check_non_bird_year1)

FAILS = []
LEVELS = {"26-27": {"early_bird_amount": 15_235_500}}


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def run(year1, prior="$5,000,000", levels=LEVELS, tier="EQVFA", method="bird_rights"):
    details = SignDetails(
        player="p", team="BOS", signing_method=method, bird_rights_type=tier,
        contract=ContractIn(type="player", salaries={"26-27": str(year1), "27-28": str(year1)}))
    return _check_early_bird_year1(details, {"p": {"salaries": {"25-26": prior}}}, "26-27", levels)


def length(holds, years=2, tier="EQVFA", method="bird_rights"):
    seasons = ["26-27", "27-28", "28-29"][:years]
    return _check_early_bird_length(SignDetails(
        player="p", team="BOS", signing_method=method, bird_rights_type=tier,
        contract=ContractIn(type="player", salaries={y: "5000000" for y in seasons}, cap_holds=holds)))


NB_LEVELS = {"26-27": {"min_salary_scale": {"4": 2_000_000}}}


def non_bird(year1, prior="$5,000,000", levels=NB_LEVELS, tier="Non-QVFA", method="bird_rights", **bio):
    details = SignDetails(
        player="p", team="BOS", signing_method=method, bird_rights_type=tier,
        contract=ContractIn(type="player", salaries={"26-27": str(year1)}, years_experience=4))
    salaries = {"25-26": prior} if prior is not None else {}
    return _check_non_bird_year1(details, {"p": {"salaries": salaries, **bio}}, "26-27", levels)


def main():
    check("over 175% but within the Early Bird amount passes", run(10_860_000).passed)
    check("exactly the Early Bird amount passes", run(15_235_500).passed)
    r = run(15_235_501)
    check("a dollar over both is an error", not r.passed and r.level == "error")
    check("175% wins when it is higher", run(35_000_000, "$20,000,000").passed)
    check("...and a dollar over it is an error", run(35_000_001, "$20,000,000").level == "error")
    r = run(10_000_000, levels={"26-27": {}})
    check("no amount entered: over 175% is a warning", not r.passed and r.level == "warning")
    check("...and within 175% passes", run(8_750_000, levels={"26-27": {}}).passed)
    check("no previous salary: over the amount is a warning", run(16_000_000, "").level == "warning")
    check("a sign-and-trade is covered", run(16_000_000, method="sign_and_trade").level == "error")
    check("Full Bird is left alone", run(40_000_000, tier="QVFA") is None)
    check("a tier next to an exception funds nothing", run(16_000_000, method="mle") is None)

    check("two seasons pass", length({}).passed)
    check("one season is an error", length({}, years=1).level == "error")
    check("one season plus its UFA hold is still one", not length({"27-28": "UFA"}).passed)
    check("one season plus a team option is still one", not length({"27-28": "TEAM_OPT"}).passed)
    check("two seasons plus a player option pass", length({"28-29": "PLAYER_OPT"}, years=3).passed)
    check("a non-guaranteed second season counts", length({"27-28": "NON_GTD"}).passed)
    check("one-season Full Bird is left alone", length({}, years=1, tier="QVFA") is None)
    check("a one-year minimum deal is left alone", length({}, years=1, method="minimum") is None)

    check("Non-Bird: exactly 120% of the previous salary passes", non_bird(6_000_000).passed)
    check("...and a dollar over is an error", non_bird(6_000_001).level == "error")
    check("120% of the minimum wins when it is higher", non_bird(2_400_000, "$1,000,000").passed)
    check("...and a dollar over it is an error", non_bird(2_400_001, "$1,000,000").level == "error")
    check("no previous salary: over is a warning", non_bird(9_000_000, None).level == "warning")
    check("no minimum on file: over is a warning", non_bird(9_000_000, levels={}).level == "warning")
    rfa = {"cap_holds": {"26-27": "RFA"}, "qualifying_offers": {"26-27": {"status": "extended"}}}
    check("a restricted free agent can get his qualifying offer", non_bird(6_250_000, **rfa).passed)
    check("...but not more", non_bird(6_250_001, **rfa).level == "error")
    check("a withdrawn qualifying offer doesn't count", non_bird(
        6_250_000, cap_holds={"26-27": "UFA"},
        qualifying_offers={"26-27": {"status": "withdrawn"}}).level == "error")
    check("Early Bird is left alone", non_bird(9_000_000, tier="EQVFA") is None)
    print("\nFAILED: " + ", ".join(FAILS) if FAILS else "\nall passed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
