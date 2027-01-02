"""`routers/card_market.py`: members selling cards for NB¥. Pins:

  * only a copy you own, once per copy, at PRICE_MIN or more, after TRADE_PACKS packs
  * a sale moves the card and the NB¥ together, less the fee, and is on record
  * the seller's last Base leaves no count of 0 behind, and a pin of it goes
  * a bought card can finish a team; a seller keeps a team they finished
  * offers: whose turn it is, which prices make sense, seen only by the two sides
  * accepting or buying at a price that has since changed is refused
  * a short balance, at the offer or at the sale, moves nothing
  * an offer lapses after OFFER_DAYS, and a removed member's listings go

    venv/bin/python -m tests.test_card_market
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import routers.auth as auth  # noqa: E402
import routers.card_market as market  # noqa: E402
import routers.cards as cards  # noqa: E402
import routers.wallet as wallet  # noqa: E402 (tests/__init__.py points it at a temp dir)

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


TOKENS = {n: n[0].lower() * 64 for n in ("Sue", "Bob", "Cat", "New")}
MEMBERS = {n: {"token": t, "roles": [], "tenures": []} for n, t in TOKENS.items()}
S, B, C, N = ({"Authorization": f"Bearer {t}"} for t in TOKENS.values())
auth.load_members = cards.load_members = market.load_members = lambda: MEMBERS
cards.CARDS_DIR = Path(tempfile.mkdtemp(prefix="nbn-market-test-")) / "cards"
cards.CARDS_DIR.mkdir(parents=True)
cards.log_write = market.log_write = lambda info, msg: None
SEASON = "21-22"
SET = [["MIL", "one-al", 60, False, True], ["MIL", "two-al", 60, False, True], ["BOS", "ray-jo", 60, False, True]]
cards._sets = lambda: {SEASON: SET}
cards._moments = lambda: {SEASON: [{"id": "m1", "title": "The Shot", "slug": "one-al", "team": "MIL"}]}
INBOX, READ = [], []
market.inbox.notify_member = lambda who, text, link=None, **k: INBOX.append((who, text, k.get("ref")))
market.inbox.mark_read_where = lambda match, who: READ.append(who)

ONE, TWO, RAY = "MIL:one-al", "MIL:two-al", "BOS:ray-jo"
app = FastAPI()
app.include_router(cards.router)
app.include_router(market.router)
api = TestClient(app)
URL = "/api/cards/market"


def give(name, base, opened=5, **more):
    cards._save(cards._member_path(name), {**cards._member(name), "base": {SEASON: base}, "opened": opened, **more})


def put(who, card, price, tier="base", serial=None):
    return api.post(URL, headers=who, json={"season": SEASON, "card": card, "tier": tier, "serial": serial, "price": price})


def act(who, x, what, **body):
    return api.post(f"{URL}/{x['id']}/{what}", headers=who, json=body)


def board(who=None, **q):
    return api.get(URL, headers=who or {}, params=q).json()


def base(name):
    return cards._member(name)["base"].get(SEASON, {})


give("Sue", {ONE: 1, TWO: 2, RAY: 1}, teams={f"{SEASON}:MIL": "2026-12-31T00:00:00+00:00"},
     showcase=[{"season": SEASON, "card": ONE, "tier": "base", "serial": None}])
give("Bob", {TWO: 1})
give("Cat", {})
give("New", {ONE: 1}, opened=4)
cards._save(cards._hits_path(SEASON), [
    {"card": RAY, "tier": "gold", "serial": 3, "pack": "p1", "by": "Sue", "owner": "Sue", "at": "2026-12-31T00:00:00+00:00"},
    {"card": "m1", "tier": "moment", "serial": 7, "pack": "p2", "by": "Sue", "owner": "Sue", "at": "2026-12-31T00:00:00+00:00"}])
for who in TOKENS:
    if wallet.balance(who) != 1_000:
        wallet.credit(who, 1_000 - wallet.balance(who), "admin", "test")

print("listing")
check("signed out", api.post(URL, json={}).status_code in (401, 403))
check("under the minimum", put(S, ONE, market.PRICE_MIN - 1).status_code == 422)
check("not yours", put(B, ONE, 50).status_code == 403)
check("too few packs to sell", put(N, ONE, 50).status_code == 403)
check("a number you don't have", put(S, RAY, 50, "gold", 4).status_code == 403)
check("a season with no cards", api.post(URL, headers=S, json={"season": "../x", "card": ONE, "tier": "base", "price": 50}).status_code == 403)
one = put(S, ONE, 200).json()["listing"]
check("the same copy twice", put(S, ONE, 300).status_code == 409)
twos = [put(S, TWO, 100) for _ in range(3)]
check("two copies, two listings, not three", [r.status_code for r in twos] == [200, 200, 409])
check("only the seller takes it down", api.delete(f"{URL}/{twos[0].json()['listing']['id']}", headers=B).status_code == 403)
check("taken down", api.delete(f"{URL}/{twos[0].json()['listing']['id']}", headers=S).status_code == 200 and len(board()["listings"]) == 2)
check("still in the binder while listed", base("Sue") == {ONE: 1, TWO: 2, RAY: 1})

print("buying")
check("your own", act(S, one, "buy", price=200).status_code == 409)
check("too few packs to buy", act(N, one, "buy", price=200).status_code == 403)
check("a price you weren't shown", act(B, one, "buy", price=150).status_code == 409)
r = act(B, one, "buy", price=200)
check("sold", r.status_code == 200 and r.json()["me"]["nbyen"] == 800)
check("the seller is paid less the fee", wallet.balance("Sue") == 1_190)
check("the card moved, and no 0 is left", ONE not in base("Sue") and base("Bob") == {ONE: 1, TWO: 1})
check("the buyer finished the team", r.json()["sale"]["finished"] == ["MIL"] and f"{SEASON}:MIL" in cards._member("Bob")["teams"])
check("the seller keeps theirs", f"{SEASON}:MIL" in cards._member("Sue")["teams"])
check("a pin of it is gone", cards._member("Sue")["showcase"] == [])
check("gone from the market", act(C, one, "buy", price=200).status_code == 404)
lines = [x for x in wallet.read_ledger() if x.get("ref") == f"cardsale:{one['id']}"]
check("two linked ledger lines", sorted((x["member"], x["delta"]) for x in lines) == [("Bob", -200), ("Sue", 190)])
check("the seller was told", INBOX[-1][0] == "Sue" and "200 NB¥" in INBOX[-1][1] and "Al One" in INBOX[-1][1])

print("offers")
gold = put(S, RAY, 900, "gold", 3).json()["listing"]
check("an offer at the price is not an offer", act(B, gold, "offer", price=900).status_code == 422)
check("an offer you can't pay", act(B, gold, "offer", price=850).status_code == 402)
check("offered", act(B, gold, "offer", price=300).status_code == 200 and INBOX[-1][2] == f"cardoffer:{gold['id']}:Bob")
act(C, gold, "offer", price=400)
seen = lambda who: [o["buyer"] for o in next(x for x in board(who)["listings"] if x["id"] == gold["id"])["offers"]]
check("only the two sides see it", seen(None) == [] and seen(B) == ["Bob"] and seen(C) == ["Cat"] and seen(S) == ["Bob", "Cat"])
check("not your turn", act(B, gold, "accept", price=300).status_code == 409)
check("a counter under the offer", act(S, gold, "offer", buyer="Bob", price=300).status_code == 422)
check("a counter over the asking price", act(S, gold, "offer", buyer="Bob", price=901).status_code == 422)
check("countered", act(S, gold, "offer", buyer="Bob", price=600).status_code == 200 and INBOX[-1][0] == "Bob")
check("the seller waits", act(S, gold, "accept", buyer="Bob", price=300).status_code == 409)
check("offering the counter back is a yes, not an offer", act(B, gold, "offer", price=600).status_code == 422)
check("countered again", act(B, gold, "offer", price=500).status_code == 200)
check("having passed on a counter, offering it is allowed", act(B, gold, "offer", price=600).status_code == 200
      and act(B, gold, "offer", price=500).status_code == 200)
check("an old price is not taken", act(S, gold, "accept", buyer="Bob", price=300).status_code == 409)
wallet.debit("Bob", 400, "admin", "test")
check("the buyer spent it since", act(S, gold, "accept", buyer="Bob", price=500).status_code == 402
      and wallet.balance("Bob") == 400 and cards._load_json(cards._hits_path(SEASON), [])[0]["owner"] == "Sue")
check("declined", act(S, gold, "decline", buyer="Bob").status_code == 200 and seen(S) == ["Cat"])
act(B, gold, "offer", price=100)
n = len(INBOX)
r = act(S, gold, "accept", buyer="Cat", price=400)
check("accepted", r.status_code == 200 and wallet.balance("Cat") == 600 and wallet.balance("Sue") == 1_570)
check("buyer and the other bidder told", sorted(x[0] for x in INBOX[n:]) == ["Bob", "Cat"])
hit = cards._load_json(cards._hits_path(SEASON), [])[0]
check("the number changed hands, and who pulled it stayed", (hit["owner"], hit["by"]) == ("Cat", "Sue"))
sale = board(season=SEASON, card=RAY)["sales"][0]
check("on record", (sale["seller"], sale["buyer"], sale["price"], sale["listed"], sale["fee"], sale["serial"]) == ("Sue", "Cat", 400, 900, 20, 3))

print("the rest")
shot = put(S, "m1", 10, "moment", 7).json()["listing"]
check("a moment sells, finishing nothing", "finished" not in act(C, shot, "buy", price=10).json()["sale"] and wallet.balance("Sue") == 1_579)
two = next(x for x in board()["listings"] if x["card"] == TWO)
act(C, two, "offer", price=50)
saved = cards._load_json(market._market_path(), [])
saved[0]["offers"][0]["at"] = "2026-01-01T00:00:00+00:00"
cards._save(market._market_path(), saved)
check("an unanswered offer lapses", act(S, two, "accept", buyer="Cat", price=50).status_code == 404)
MEMBERS.pop("Sue")
check("a removed member sells nothing", board()["listings"] == [])
log = [json.loads(x)["what"] for x in (cards.CARDS_DIR / "market-log.jsonl").read_text().splitlines()]
check("everything is logged", {"list", "cancel", "offer", "counter", "decline", "sale"} == set(log))

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("CARD MARKET TESTS PASS")
