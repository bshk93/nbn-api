"""`wallet.commit`: a payment and the file that records it land together, even
when the process dies partway. Each crash point is a real close of a bet with
one step made to fail, then a restart (`recover`), then the bookie trying again.

    venv/bin/python -m tests.test_wallet_commit
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import HTTPException  # noqa: E402

import routers.bets as bets  # noqa: E402
import routers.wallet as wallet  # noqa: E402

FAILS = []
BOOKIE = {"name": "bookie", "roles": ["bookie"]}
bets._discord_bet_settled = lambda bet: None


class Crash(BaseException):
    pass


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def fresh():
    d = Path(tempfile.mkdtemp(prefix="nbn-commit-"))
    wallet.LEDGER_FILE, wallet.BALANCES_FILE = d / "ledger.jsonl", d / "balances.json"
    bets.BETS_FILE = d / "bets.json"
    wallet.credit("ada", 100, "start", "Start")
    wallet.credit("bob", 100, "start", "Start")
    w = lambda opt: {"option_id": opt, "amount": 50, "potential_payout": 100, "placed_at": ""}
    bets.BETS_FILE.write_text(json.dumps([{
        "id": "b1", "title": "T", "status": "locked", "bet_type": "fixed_odds", "created_by": "bookie",
        "options": [{"id": "y", "label": "Y", "probability": .5}, {"id": "n", "label": "N", "probability": .5}],
        "wagers": {"ada": w("y"), "bob": w("n")}}]))


def close():
    return bets.close_bet("b1", bets.CloseBetIn(winning_option_id="y"), BOOKIE)


def status():
    return bets._load_bets()[0]["status"]


def summed(m):
    return sum(r["delta"] for r in wallet.read_ledger() if r["member"] == m)


fresh()
close()
check("a normal close pays once and leaves no journal",
      wallet.balance("ada") == 200 and status() == "closed" and not wallet._journal().exists())

real_append, real_save = wallet._append, wallet._save_json


def torn(text):
    with open(wallet.LEDGER_FILE, "a") as f:
        f.write(text[:20])
    raise Crash


def no_append(text):
    raise Crash


def no_save(target):
    def save(path, data):
        if Path(path) == target():
            raise Crash
        real_save(path, data)
    return save


for name, append, save in (
        ("before the ledger", no_append, real_save),
        ("halfway through a ledger line", torn, real_save),
        ("before the balances", real_append, no_save(lambda: wallet.BALANCES_FILE)),
        ("before the bet is saved", real_append, no_save(lambda: bets.BETS_FILE))):
    fresh()
    wallet._append, wallet._save_json = append, save
    try:
        close()
        check(f"{name}: the crash happened", False)
    except Crash:
        pass
    wallet._append, wallet._save_json = real_append, real_save
    check(f"crash {name}: recovered", wallet.recover() and not wallet._journal().exists())
    try:
        close()
        again = 200
    except HTTPException as e:
        again = e.status_code
    check(f"crash {name}: paid once, bet closed, a retry is refused",
          wallet.balance("ada") == summed("ada") == 200 and status() == "closed" and again == 409)
    check(f"crash {name}: recovering twice changes nothing",
          not wallet.recover() and wallet.balance("ada") == 200)

fresh()
wallet._save_json = no_save(lambda: bets.BETS_FILE)
try:
    close()
except Crash:
    pass
wallet._save_json = real_save
wallet.credit("bob", 5, "admin", "Fix")
check("the next payment finishes the last one first",
      status() == "closed" and wallet.balance("ada") == 200 and wallet.balance("bob") == 105)

fresh()
wallet._save_json = no_save(lambda: bets.BETS_FILE)
try:
    close()
except Crash:
    pass
wallet._save_json = real_save
try:
    close()
    code = 200
except HTTPException as e:
    code = e.status_code
check("a commit made on old data is refused, not saved over it",
      code == 503 and status() == "closed" and wallet.balance("ada") == 200)

fresh()
before = bets.BETS_FILE.read_text()
try:
    wallet.commit([{"member": "ada", "delta": -500, "kind": "wager", "reason": "x"}], {bets.BETS_FILE: []})
    code = 200
except HTTPException as e:
    code = e.status_code
check("an overdraft moves nothing and saves nothing",
      code == 402 and bets.BETS_FILE.read_text() == before and wallet.balance("ada") == 100
      and not wallet._journal().exists())

fresh()
size = wallet.LEDGER_FILE.stat().st_size
wallet._append(json.dumps({"member": "bob", "delta": 1}) + "\n")
wallet._journal().write_text(json.dumps({"ledger_size": size, "text": "other\n", "files": {}}))
ledger = wallet.LEDGER_FILE.read_text()
check("a journal that doesn't fit the ledger is set aside, not guessed at",
      not wallet.recover() and wallet.LEDGER_FILE.read_text() == ledger and not wallet._journal().exists())

print("\nFAILED: " + ", ".join(FAILS) if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
