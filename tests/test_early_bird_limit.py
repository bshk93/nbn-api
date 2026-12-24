"""§ 3.8 Early Bird Year 1 limit: the greater of 175% of the previous salary
and the season's Early Bird amount.

    venv/bin/python -m tests.test_early_bird_limit
"""
import sys

from routers.txn.models import ContractIn, SignDetails
from routers.txn.rules import _check_early_bird_year1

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
    print("\nFAILED: " + ", ".join(FAILS) if FAILS else "\nall passed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
