"""NB¥ bets on the NFL league's games — `routers/nfl_bets.py`.

Pins: only the NFL service writes; a bet debits its stake; the NB¥200-a-game
cap counts every bet on the game; a payout is worked out here from the stake
and price (the service only says how it ended); settling twice pays once; a
push or a cancel refunds the stake; open stakes are what /nbyen holds.

Writes go to a temp directory.

    venv/bin/python -m tests.test_nfl_bets
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import routers.auth as auth  # noqa: E402
import routers.wallet as wallet  # noqa: E402
import routers.bets as bets  # noqa: E402
import routers.nfl_bets as nfl  # noqa: E402

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


TMP = Path(tempfile.mkdtemp(prefix="nbn-nflbets-test-"))
wallet.LEDGER_FILE = TMP / "nbyen-ledger.jsonl"
wallet.BALANCES_FILE = TMP / "member-balances.json"
bets.BETS_FILE = TMP / "bets.json"
nfl.NFL_BETS_FILE = TMP / "nfl-bets.json"
os.environ["NBNFL_SERVICE_TOKEN"] = "svc"

MEMBERS = {"Ann": {"token": "a" * 64, "roles": [], "tenures": []},
           "Ben": {"token": "b" * 64, "roles": [], "tenures": []}}
for mod in (auth, nfl):
    mod.load_members = lambda: MEMBERS
nfl.log_write = lambda info, msg: None

app = FastAPI()
app.include_router(nfl.router)
c = TestClient(app)
SVC = {"X-NBNFL-Service": "svc"}
wallet.post([{"member": "Ann", "delta": 1000, "kind": "start", "reason": "test"},
             {"member": "Ben", "delta": 50, "kind": "start", "reason": "test"}])


def bet(**kw):
    body = {"member": "Ann", "season": 2026, "week": 1, "game": "DET@CIN", "type": "ml",
            "side": "DET", "odds": 150, "stake": 100, "label": "Lions to win", **kw}
    return c.post("/api/nfl-bets", json=body, headers=kw.pop("headers", SVC))


print("\n-- placing --")
r = c.post("/api/nfl-bets", json={"member": "Ann", "season": 2026, "week": 1, "game": "DET@CIN",
                                  "type": "ml", "side": "DET", "odds": 150, "stake": 100})
check("no service secret, no bet", r.status_code == 401)
r = c.post("/api/nfl-bets", headers={"X-NBNFL-Service": "nope"}, json={"member": "Ann", "season": 2026, "week": 1,
           "game": "DET@CIN", "type": "ml", "side": "DET", "odds": 150, "stake": 100})
check("a wrong secret, no bet", r.status_code == 401)
r = bet()
check("a bet is placed", r.status_code == 200)
won_id = r.json()["id"]
check("its winnings are worked out here (+150 on 100 wins 150)", r.json()["to_win"] == 150)
check("the stake leaves the wallet", wallet.balance("Ann") == 900)
check("as an nfl_wager line", wallet.read_ledger()[-1]["kind"] == "nfl_wager")
check("a side not in the game is refused", bet(side="KC").status_code == 422)
check("over on a moneyline is refused", bet(side="over").status_code == 422)
check("a spread with no line is refused", bet(type="spread").status_code == 422)
check("a moneyline with a line is refused", bet(line=3.5).status_code == 422)
check("absurd odds are refused", bet(odds=90000).status_code == 422)
check("odds inside ±100 are refused", bet(odds=-50).status_code == 422)
check("an unknown member is refused", bet(member="Zed").status_code == 404)
r = bet(stake=101)
check("the cap counts every bet on the game (100 + 101 > 200)", r.status_code == 422 and "100 more" in r.json()["detail"])
r = bet(type="total", side="under", line=44.5, odds=-110, stake=100, label="Under 44.5")
check("up to the cap on the same game, any market", r.status_code == 200)
push_id = r.json()["id"]
r = bet(game="KC@BUF", side="KC", stake=100, odds=-200)
lost_id = r.json()["id"]
check("another game has its own cap", r.status_code == 200 and wallet.balance("Ann") == 700)
check("a member can't bet NB¥ they don't have", bet(member="Ben", stake=60).status_code == 402)

print("\n-- net worth --")
check("open NFL bets are held at their stake", nfl.open_stakes() == {"Ann": 300.0})

print("\n-- settling --")
r = c.post(f"/api/nfl-bets/{won_id}/settle", json={"result": "won"})
check("only the service settles", r.status_code == 401)
r = c.post(f"/api/nfl-bets/{won_id}/settle", json={"result": "won"}, headers=SVC)
check("a win pays stake plus winnings", r.status_code == 200 and wallet.balance("Ann") == 950)
c.post(f"/api/nfl-bets/{won_id}/settle", json={"result": "won"}, headers=SVC)
c.post(f"/api/nfl-bets/{won_id}/settle", json={"result": "push"}, headers=SVC)
check("settling again pays nothing more", wallet.balance("Ann") == 950)
c.post(f"/api/nfl-bets/{push_id}/settle", json={"result": "push"}, headers=SVC)
check("a push refunds the stake", wallet.balance("Ann") == 1050)
c.post(f"/api/nfl-bets/{lost_id}/settle", json={"result": "lost"}, headers=SVC)
check("a loss moves nothing", wallet.balance("Ann") == 1050)
r = bet(week=2, stake=40)
c.post(f"/api/nfl-bets/{r.json()['id']}/settle", json={"result": "cancel"}, headers=SVC)
check("a cancel refunds the stake", wallet.balance("Ann") == 1050)
check("a cancelled bet doesn't count toward the cap", bet(week=2, stake=200).status_code == 200)
check("nothing is held once settled but that last bet", nfl.open_stakes() == {"Ann": 200.0})
check("the balances file equals the ledger", wallet.balances() == wallet.rebuild_balances())

print("\n-- reading --")
r = c.get("/api/nfl-bets", params={"season": 2026, "member": "Ann"})
check("bets are public, with the member's balance", r.status_code == 200 and r.json()["balance"] == 850
      and len(r.json()["bets"]) == 5 and r.json()["max_stake"] == 200)
check("a season filter applies", c.get("/api/nfl-bets", params={"season": 2027}).json()["bets"] == [])
print(f"\n{'ALL PASS' if not FAILS else f'{len(FAILS)} FAILED: {FAILS}'}")
sys.exit(1 if FAILS else 0)
