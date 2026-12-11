"""GET /api/trade-locks (routers/trade_locks.py) must agree with the trade
check: a player it lists is one `_validate_trade`'s two § 4.5 checks refuse
on the same date, and a player it leaves out is one they pass.

    venv/bin/python -m tests.test_trade_locks
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import routers.transactions as T  # noqa: E402
from routers.trade_locks import trade_locks  # noqa: E402
from routers.transactions import (  # noqa: E402
    TradeAsset, TradeIn, TradeTransfer,
    _check_extension_trade_restriction, _check_fa_signing_trade_restriction,
)

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def with_ledger(entries, run):
    orig, orig_file = T._load_transactions, T.TRANSACTIONS_FILE
    T._load_transactions = lambda: entries
    try:
        T._BIRD_LEDGER_CACHE.update({"key": None, "index": {}})
        T._FA_SIGN_CACHE.update({"key": None, "dates": {}})
        # No real file behind the stub: make both caches miss every time.
        T.TRANSACTIONS_FILE = Path("/nonexistent/transactions.json")
        return run()
    finally:
        T._load_transactions = orig
        T.TRANSACTIONS_FILE = orig_file
        T._BIRD_LEDGER_CACHE.update({"key": None, "index": {}})
        T._FA_SIGN_CACHE.update({"key": None, "dates": {}})


LEDGER = [
    {"type": "extension", "date": "2026-10-01",
     "details": {"player": "ext-recent", "team": "AAA", "announced_date": "2026-10-01"}},
    {"type": "extension", "date": "2026-01-10",
     "details": {"player": "ext-old", "team": "AAA", "announced_date": "2026-01-10"}},
    {"type": "sign", "date": "2026-11-20",
     "details": {"player": "fa-recent", "team": "AAA", "signing_method": "cap_space"}},
    {"type": "sign", "date": "2026-07-05",
     "details": {"player": "fa-old", "team": "AAA", "signing_method": "cap_space"}},
    {"type": "sign", "date": "2026-11-20",
     "details": {"player": "snt", "team": "AAA", "signing_method": "sign_and_trade"}},
]


def trade_checks(slug, date):
    body = TradeIn(transfers=[TradeTransfer(from_team="AAA", to_team="BBB",
                                            assets=[TradeAsset(type="player", slug=slug)])])
    ctx = {"txn_date": date}
    return (_check_extension_trade_restriction(body, ctx)
            + _check_fa_signing_trade_restriction(body, ctx))


def run():
    print("\n-- the lock list and the trade check agree --")
    for date in ("2026-12-11", "2027-02-18", "2027-04-01"):
        def go():
            locks = trade_locks(date)["players"]
            for slug in ("ext-recent", "ext-old", "fa-recent", "fa-old", "snt", "nobody"):
                refused = any(not c.passed for c in trade_checks(slug, date))
                check(f"{date} {slug}: listed={slug in locks} refused={refused}",
                      (slug in locks) == refused)
            return locks
        locks = with_ledger(LEDGER, go)
        if date == "2026-12-11":
            check("extension lock ends six months on", locks["ext-recent"]["until"] == "2027-04-01")
            check("FA lock ends 90 days on (later than Dec 15)", locks["fa-recent"]["until"] == "2027-02-18")
            check("reason names the signing", locks["fa-recent"]["reason"] == "Signed 2026-11-20, tradeable 2027-02-18")
            check("a sign-and-trade isn't locked", "snt" not in locks)
        if date == "2027-04-01":
            check("both locks lapse on their own day", locks == {})


if __name__ == "__main__":
    run()
    print("\nall checks passed" if not FAILS else f"\n{len(FAILS)} FAILED")
    sys.exit(1 if FAILS else 0)
