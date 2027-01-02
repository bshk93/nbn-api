"""`routers/cards.py` — trading cards. Pins:

  * which cards exist: 20 games for a team, "Traded" on a team he didn't end the
    season with, his main card, and one card for a player who only gets to 20 across teams
  * a season's list is frozen once it has a champion, whatever the stats do later
  * one pack per Eastern day, per member, and a missed day is gone
  * a pack is its owner's, opens once, and opening it again returns the same cards
  * a Silver or Gold never repeats a number, and never goes past its run
  * a sold-out card's hit lands on another card; a sold-out season gives Base
  * a hit saved by an open that died is kept, not rolled again
  * a moment is a 9th card, from its own season, numbered and sold out like a
    hit, kept across a crash, and never counted as one of the season's cards
  * a bought pack: only after the free one, BUY_LIMIT a day, PACK_PRICE each,
    nothing spent when it is refused, and it opens like any other
  * the runs, pack size, price and limit match the site's cards/cards.js

Writes go to a temp directory; nothing here touches $DATA_DIR.

    venv/bin/python -m tests.test_cards
"""
from __future__ import annotations

import csv
import json
import random
import re
import sys
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import routers.auth as auth  # noqa: E402
import routers.cards as cards  # noqa: E402
import routers.wallet as wallet  # noqa: E402 (tests/__init__.py points it at a temp dir)

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


TMP = Path(tempfile.mkdtemp(prefix="nbn-cards-test-"))
A_TOKEN, B_TOKEN = "a" * 64, "b" * 64
MEMBERS = {
    "Alpha": {"token": A_TOKEN, "roles": [], "tenures": []},
    "Bravo / B": {"token": B_TOKEN, "roles": [], "tenures": []},
}
auth.load_members = cards.load_members = lambda: MEMBERS
cards.CARDS_DIR = TMP / "cards"
cards.PLAYER_SEASONS_CSV = TMP / "player_seasons.csv"
cards.STANDINGS_CSV = TMP / "standings-history.csv"
cards.log_write = lambda info, msg: None
TODAY = ["2027-01-01"]
cards.league_today_str = lambda: TODAY[0]


def write_csv(path, rows):
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def row(slug, team, g, pts=100, season="21-22"):
    return {"SLUG": slug, "SEASON": season, "TEAM": team, "G": g, "MIN": g * 30, "PTS": pts}


STATS = [row(f"mil-{i}", "MIL", 60, 500 - i) for i in range(5)] + [row(f"bos-{i}", "BOS", 60) for i in range(5)] + [
    row("moved", "MIL", 50), row("moved", "BOS", 25),     # traded BOS -> MIL
    row("split", "BOS", 15), row("split", "MIL", 12),     # 27 games, 20 for nobody
    row("short", "BOS", 19),
    row("later", "BOS", 60, season="26-27"),
    row("sold", "BOS", 50), row("sold", "MIL", 25),       # traded after most of his games
    row("waived", "BOS", 30), row("waived", "MIL", 30),   # released, then signed
    row("brief", "BOS", 40), row("brief", "MIL", 3),      # ended where he has no card
    row("unused", "BOS", 40),                             # traded, never played for MIL
    row("back", "BOS", 40),                               # traded, came back
]


def day(player, team, *dates):
    return [{"PLAYER": player, "TEAM": team, "DATE": d} for d in dates]


def deal(date, slug, a, b):
    return {"type": "trade", "date": date, "details": {"transfers": [{"from_team": a, "to_team": b, "assets": [{"type": "player", "slug": slug}]}]}}


cards.DATA_DIR = TMP
cards.TRANSACTIONS_FILE = TMP / "transactions.json"
write_csv(TMP / "allstats-21-22.csv", day("MOVED", "BOS", "2021-10-20", "2021-12-01") + day("MOVED", "MIL", "2021-12-05", "2022-04-10")
          + day("SOLD", "BOS", "2021-10-20", "2022-02-01") + day("SOLD", "MIL", "2022-02-05", "2022-04-10")
          + day("WAIVED", "MIL", "2021-10-20", "2022-01-01") + day("WAIVED", "BOS", "2022-01-20", "2022-04-10")
          + day("BRIEF", "BOS", "2021-10-20", "2022-02-01") + day("BRIEF", "MIL", "2022-02-05", "2022-04-10")
          + day("UNUSED", "BOS", "2021-10-20", "2022-02-01") + day("BACK", "BOS", "2021-10-20", "2022-04-10"))
cards.TRANSACTIONS_FILE.write_text(json.dumps([
    deal("2021-12-03", "moved", "BOS", "MIL"), deal("2022-02-03", "unused", "BOS", "MIL"), deal("2022-02-03", "back", "BOS", "MIL"),
    deal("2022-06-20", "sold", "MIL", "BOS"),             # after the season: changes nothing
]))
write_csv(cards.PLAYER_SEASONS_CSV, STATS)
write_csv(cards.STANDINGS_CSV, [{"SEASON": "21-22", "PLAYOFF_RESULT": "Champion"}, {"SEASON": "26-27", "PLAYOFF_RESULT": "Missed"}])

app = FastAPI()
app.include_router(cards.router)
c = TestClient(app)
A = {"Authorization": "Bearer " + A_TOKEN}
B = {"Authorization": "Bearer " + B_TOKEN}

print("sets")
r = c.get("/api/cards").json()
check("only a finished season has packs", [s["season"] for s in r["seasons"]] == ["21-22"] and r["me"] is None)
full = c.get("/api/cards/sets/21-22").json()["cards"]
teams = [x[0] for x in full]
check("20 cards, by team then points", len(full) == 20 and teams == sorted(teams) and full[teams.index("MIL")][1] == "mil-0")
check("Traded is the team he left, main the one he ended with", ["MIL", "moved", False, True] in full and ["BOS", "moved", True, False] in full)
check("even if he played more for the first", ["BOS", "sold", True, False] in full and ["MIL", "sold", False, True] in full)
check("waived and signed counts as well", ["MIL", "waived", True, False] in full and ["BOS", "waived", False, True] in full)
check("his last team has no card: the latest that does", [x for x in full if x[1] == "brief"] == [["BOS", "brief", True, True]])
check("traded and never played again is stamped, traded and back is not", ["BOS", "unused", True, True] in full and ["BOS", "back", False, True] in full)
check("20 across teams is one card, with the main team", [x for x in full if x[1] == "split"] == [["BOS", "split", False, True]])
check("19 games is no card", not any(x[1] == "short" for x in full))
write_csv(cards.PLAYER_SEASONS_CSV, STATS + [row("new-guy", "MIL", 70)])
check("a finished set stays frozen", c.get("/api/cards/sets/21-22").json()["cards"] == full)
check("an unfinished season is a 404", c.get("/api/cards/sets/26-27").status_code == 404)

print("claim")
check("no token is a 401", c.post("/api/cards/claim", json={"season": "21-22"}).status_code == 401)
check("unfinished season is a 404 and costs nothing", c.post("/api/cards/claim", json={"season": "26-27"}, headers=A).status_code == 404
      and c.get("/api/cards", headers=A).json()["me"]["can_claim"])
first = c.post("/api/cards/claim", json={"season": "21-22"}, headers=A).json()
check("a claim gives a sealed pack", len(first["me"]["packs"]) == 1 and not first["me"]["can_claim"])
check("a second the same day is a 409", c.post("/api/cards/claim", json={"season": "21-22"}, headers=A).status_code == 409)
check("another member still has theirs", c.post("/api/cards/claim", json={"season": "21-22"}, headers=B).status_code == 200)
TODAY[0] = "2027-01-05"
me = c.post("/api/cards/claim", json={"season": "21-22"}, headers=A).json()["me"]
check("missed days don't stack, sealed packs do", len(me["packs"]) == 2 and not me["can_claim"])

print("open")
url = f"/api/cards/packs/{first['pack']['id']}/open"
check("someone else's pack is a 404", c.post(url, headers=B).status_code == 404)
opened = c.post(url, headers=A).json()
check("8 different cards", len({x["card"] for x in opened["cards"]}) == 8)
check("only the last can be a hit", all(x["tier"] == "base" for x in opened["cards"][:-1]))
again = c.post(url, headers=A).json()
check("opening it again returns the same cards", again["cards"] == opened["cards"] and again["me"]["opened"] == 1)
binder = c.get("/api/cards/binder", params={"member": "Alpha"}).json()
check("the binder holds them once", sum(binder["base"]["21-22"].values()) + len(binder["hits"]) == 8)
check("a stranger's binder is a 404", c.get("/api/cards/binder", params={"member": "Nobody"}).status_code == 404)

print("odds and stock")
rng = random.Random(7)
many = Counter((cards.roll(full, [], rng)[1] or {"tier": "base"})["tier"] for _ in range(40_000))
check("about 1 Silver in 4 packs", abs(many["silver"] / 40_000 - 1 / 4) < 0.01)
check("about 1 Gold in 40", abs(many["gold"] / 40_000 - 1 / 40) < 0.004)
saved_run = dict(cards.RUN)
cards.ODDS.update(gold=1.0, silver=0.0)
cards.RUN.update(gold=3)
hits, dry = [], 0
for _ in range(60):
    pack, hit = cards.roll(full, hits, rng)
    if hit:
        check_last = cards._key(pack[-1]) == hit["card"] and len({cards._key(x) for x in pack}) == 8
        if not check_last:
            FAILS.append("hit is the pack's last card")
        hits.append(hit)
    else:
        dry += 1
stock = Counter(h["card"] for h in hits)
check("no number twice", len({(h["card"], h["serial"]) for h in hits}) == len(hits))
check("no card past its run", max(stock.values()) <= 3 and all(1 <= h["serial"] <= 3 for h in hits))
# Near the end the few cards left can all be among the pack's other seven.
gone = [{"card": cards._key(x), "tier": "gold", "serial": n} for x in full for n in (1, 2, 3)]
check("a sold-out season gives Base", cards.roll(full, gone, rng)[1] is None)
most = [h for h in gone if h["card"] != "MIL:mil-0"]
got = [cards.roll(full, most, rng)[1] for _ in range(50)]
check("a sold-out card's hit goes to one with copies left", {h["card"] for h in got if h} == {"MIL:mil-0"})

print("a crash mid-open")
second = me["packs"][1]["id"]
real = cards._save


def dies(path, data):
    if path.parent.name == "members":
        raise OSError("disk full")
    real(path, data)


cards._save = dies
try:
    c.post(f"/api/cards/packs/{second}/open", headers=A)
except OSError:
    pass
cards._save = real
before = json.loads((cards.CARDS_DIR / "hits-21-22.json").read_text())
retry = c.post(f"/api/cards/packs/{second}/open", headers=A).json()
after = json.loads((cards.CARDS_DIR / "hits-21-22.json").read_text())
mine = [h for h in after if h["pack"] == second]
check("the saved hit is kept, not rolled again", before == after and len(mine) == 1
      and {k: v for k, v in retry["cards"][-1].items() if k != "new"} == {"card": mine[0]["card"], "tier": "gold", "serial": mine[0]["serial"]})
check("and the pack still has 8 different cards", len({x["card"] for x in retry["cards"]}) == 8)
cards.ODDS.update(gold=0.0)

print("who has a card")
got = c.get("/api/cards/sets/21-22/copies", params={"card": mine[0]["card"]}).json()
check("a pulled copy names its owner", {"tier": "gold", "serial": mine[0]["serial"], "owner": mine[0]["owner"], "by": mine[0]["by"], "at": mine[0]["at"]} in got["copies"])
check("and only that card's copies", len(got["copies"]) == sum(h["card"] == mine[0]["card"] for h in after))
check("no such card is a 404", c.get("/api/cards/sets/21-22/copies", params={"card": "MIL:short"}).status_code == 404
      and c.get("/api/cards/sets/26-27/copies", params={"card": "MIL:mil-0"}).status_code == 404)

print("finishing a team")
for name, hdr, day0 in (("Alpha", A, 10), ("Bravo / B", B, 10)):
    for d in range(18):
        TODAY[0] = f"2027-02-{day0 + d:02d}"
        pid = c.post("/api/cards/claim", json={"season": "21-22"}, headers=hdr).json()["pack"]["id"]
        c.post(f"/api/cards/packs/{pid}/open", headers=hdr)
b = c.get("/api/cards/binder", params={"member": "Bravo / B"}).json()
owned = set(b["base"]["21-22"]) | {h["card"] for h in b["hits"]}
check("a team is finished when every card is in, in any version", set(b["teams"]) == {
    f"21-22:{t}" for t in ("BOS", "MIL") if all(cards._key(x) in owned for x in full if x[0] == t)} and b["teams"])
both = [c.get("/api/cards/binder", params={"member": n}).json()["teams"] for n in MEMBERS]
check("places are 1 and 2", all(sorted(t[k]["place"] for t in both) == [1, 2] for k in both[0] if k in both[1]))
board = c.get("/api/cards/collectors").json()
check("collectors lists both", {x["member"] for x in board["collectors"]} == set(MEMBERS) and board["total"] == 20)
log = [json.loads(x) for x in (cards.CARDS_DIR / "packs.jsonl").read_text().splitlines()]
check("every open is logged once", len(log) == sum(x["opened"] for x in board["collectors"]))
feed = c.get("/api/cards/feed").json()["pulls"]
every = [h for s in cards._sets() for h in json.loads(cards._hits_path(s).read_text() if cards._hits_path(s).exists() else "[]")]
check("the feed has every hit, newest first, with who pulled it", len(feed) == len(every)
      and [p["at"] for p in feed] == sorted((p["at"] for p in feed), reverse=True)
      and all(p["member"] in MEMBERS and p["tier"] in ("silver", "gold", "moment") for p in feed))
check("the feed is capped", len(c.get("/api/cards/feed", params={"limit": 1}).json()["pulls"]) == min(1, len(every)))

print("any version counts")
season, real_roll = "21-22", cards.roll
mil = [x for x in full if x[0] == "MIL"]
last = mil[-1]
cards._save(cards._member_path("Alpha"), {"claimed": None, "packs": [{"id": "p1", "season": season, "claimed": "x"}, {"id": "p2", "season": season, "claimed": "x"}],
                                          "base": {season: {cards._key(x): 1 for x in mil[:-1]}}})
cards._save(cards._hits_path(season), [])
cards.roll = lambda *_: ([x for x in full if x != last][:7] + [last], {"card": cards._key(last), "tier": "silver", "serial": 5})
r = c.post("/api/cards/packs/p1/open", headers=A).json()
check("a Silver of a card you lack is new, and finishes the team", r["cards"][-1]["new"] and "MIL" in r["finished"])
cards.roll = lambda *_: ([x for x in full if x != last][:7] + [last], None)
r = c.post("/api/cards/packs/p2/open", headers=A).json()
check("its Base is not new after that", r["cards"][-1]["tier"] == "base" and not r["cards"][-1]["new"] and r["finished"] == [])
cards.roll = real_roll
b = c.get("/api/cards/binder", params={"member": "Alpha"}).json()
row = next(x for x in c.get("/api/cards/collectors").json()["collectors"] if x["member"] == "Alpha")
check("a card held twice over counts once", row["cards"] == len(set(b["base"][season]) | {h["card"] for h in b["hits"]}))

print("gifts")
sent = []
cards.inbox.notify_member = lambda name, text, link=None, **kw: sent.append((name, text, link))
cards._save(cards._hits_path(season), [])
MEMBERS["Alpha"]["roles"] = ["admin"]
body = {"gift": "launch", "season": season, "sure": "gold", "message": "Hi"}
before = {n: c.get("/api/cards", headers=h).json()["me"] for n, h in (("Alpha", A), ("Bravo / B", B))}
check("only an admin can send one", c.post("/api/cards/gift", json=body, headers=B).status_code == 403
      and c.post("/api/cards/gift", json=body).status_code == 401)
check("everyone gets it, and a message", c.post("/api/cards/gift", json=body, headers=A).json()["given"] == list(MEMBERS)
      and sent == [(n, "Hi", "/cards/") for n in MEMBERS])
check("sending it again reaches nobody", c.post("/api/cards/gift", json=body, headers=A).json()["given"] == [] and len(sent) == 2)
me = c.get("/api/cards", headers=B).json()["me"]
check("it is one more sealed pack, and the daily claim is untouched", len(me["packs"]) == len(before["Bravo / B"]["packs"]) + 1
      and me["can_claim"] == before["Bravo / B"]["can_claim"])
r = c.post(f"/api/cards/packs/{me['packs'][-1]['id']}/open", headers=B).json()
check("its last card is the Gold it promised", [x["tier"] for x in r["cards"]] == ["base"] * 7 + ["gold"])

print("moments")
cards._save(cards.CARDS_DIR / "moments.json", {season: [{"id": "m1", "slug": "mil-0", "team": "MIL"}, {"id": "m2", "slug": "moved", "team": "MIL"}]})
cards._save(cards._hits_path(season), [])
cards.MOMENT_ODDS = 1.0
packs = [{"id": f"mo{i}", "season": season, "claimed": "x"} for i in range(4)]
cards._save(cards._member_path("Bravo / B"), {"packs": packs})
r = c.post("/api/cards/packs/mo0/open", headers=B).json()
m = r["cards"][-1]
check("a moment is a 9th card after the rest", len(r["cards"]) == 9 and m["tier"] == "moment" and m["card"] in ("m1", "m2")
      and 1 <= m["serial"] <= cards.MOMENT_RUN and m["new"] and all(x["tier"] != "moment" for x in r["cards"][:-1]))
s = c.get(f"/api/cards/sets/{season}").json()
check("the set lists its moments and what's gone", [x["id"] for x in s["moments"]] == ["m1", "m2"] and s["pulled"]["moment"] == {m["card"]: 1}
      and s["taken"]["moment"] == {m["card"]: [m["serial"]]})
check("the seasons list counts each one's moments", next(x for x in c.get("/api/cards").json()["seasons"] if x["season"] == season)["moments"] == 2)
check("who has a moment", c.get(f"/api/cards/sets/{season}/copies", params={"card": m["card"]}).json()["copies"][0]["owner"] == "Bravo / B")
row = next(x for x in c.get("/api/cards/collectors").json()["collectors"] if x["member"] == "Bravo / B")
b = c.get("/api/cards/binder", params={"member": "Bravo / B"}).json()
check("a moment is counted as a moment, not a card", row["moments"] == 1
      and row["cards"] == len({(s_, k) for s_, v in b["base"].items() for k in v} | {(h["season"], h["card"]) for h in b["hits"] if h["tier"] != "moment"}))
stock = [{"card": "m1", "tier": "moment", "serial": n, "pack": f"x{n}", "owner": "Alpha", "by": "Alpha", "at": "x"} for n in range(1, 11)]
cards._save(cards._hits_path(season), stock)
r = c.post("/api/cards/packs/mo1/open", headers=B).json()
check("a sold-out moment's roll lands on one with copies left", r["cards"][-1]["card"] == "m2")
cards._save(cards._hits_path(season), stock + [{**h, "card": "m2"} for h in stock])
r = c.post("/api/cards/packs/mo2/open", headers=B).json()
check("a season with every moment gone gives none", len(r["cards"]) == 8)
cards._save(cards._hits_path(season), [])
cards._save = dies
try:
    c.post("/api/cards/packs/mo3/open", headers=B)
except OSError:
    pass
cards._save = real
saved = json.loads(cards._hits_path(season).read_text())
retry = c.post("/api/cards/packs/mo3/open", headers=B).json()
check("a moment saved by an open that died is kept", json.loads(cards._hits_path(season).read_text()) == saved
      and retry["cards"][-1]["card"] == saved[-1]["card"] and retry["cards"][-1]["serial"] == saved[-1]["serial"] and len(retry["cards"]) == 9)
cards.MOMENT_ODDS = 0.0

print("buy")
TODAY[0] = "2027-02-01"
wallet.credit("Alpha", 1_200, "admin", "test grant")
check("the free pack comes first", c.post("/api/cards/buy", json={"season": "21-22"}, headers=A).status_code == 409
      and wallet.balance("Alpha") == 1_200)
c.post("/api/cards/claim", json={"season": "21-22"}, headers=A)
check("an unfinished season is a 404 and costs nothing",
      c.post("/api/cards/buy", json={"season": "26-27"}, headers=A).status_code == 404 and wallet.balance("Alpha") == 1_200)
r = c.post("/api/cards/buy", json={"season": "21-22"}, headers=A).json()
check("a bought pack is sealed and costs the price", r["pack"]["bought"] == cards.PACK_PRICE
      and wallet.balance("Alpha") == 1_200 - cards.PACK_PRICE and r["me"]["can_buy"] == cards.BUY_LIMIT - 1
      and r["me"]["nbyen"] == 1_200 - cards.PACK_PRICE)
check("it's on the ledger as card_pack", wallet.read_ledger()[-1]["kind"] == "card_pack"
      and wallet.read_ledger()[-1]["ref"] == f"cards:{r['pack']['id']}")
check("it opens like any other", len(c.post(f"/api/cards/packs/{r['pack']['id']}/open", headers=A).json()["cards"]) >= 8)
c.post("/api/cards/buy", json={"season": "21-22"}, headers=A)
r = c.post("/api/cards/buy", json={"season": "21-22"}, headers=A)
check("past the daily limit is a 409 and costs nothing", r.status_code == 409 and wallet.balance("Alpha") == 1_200 - 2 * cards.PACK_PRICE)
TODAY[0] = "2027-02-02"
c.post("/api/cards/claim", json={"season": "21-22"}, headers=A)
r = c.post("/api/cards/buy", json={"season": "21-22"}, headers=A)
packs = c.get("/api/cards", headers=A).json()["me"]["packs"]
check("a new day resets the limit, but not the balance: a 402 and no pack",
      r.status_code == 402 and wallet.balance("Alpha") == 200 and not any(p.get("bought") and p["claimed"] == TODAY[0] for p in packs))

print("showcase")
cards._save(cards._member_path("Alpha"), {"base": {"21-22": {"MIL:mil-0": 1, "MIL:mil-1": 2}}})
cards._save(cards._hits_path("21-22"), [{"card": "BOS:bos-0", "tier": "gold", "serial": 3, "pack": "s1", "owner": "Alpha", "by": "Alpha", "at": "x"},
                                        {"card": "BOS:bos-1", "tier": "silver", "serial": 9, "pack": "s2", "owner": "Bravo / B", "by": "Bravo / B", "at": "x"}])
pins = [{"season": "21-22", "card": "BOS:bos-0", "tier": "gold", "serial": 3}, {"season": "21-22", "card": "MIL:mil-0", "tier": "base", "serial": 7}]
r = c.put("/api/cards/showcase", json={"cards": pins}, headers=A)
check("you can showcase your own cards, in order, and a Base has no number", r.status_code == 200
      and r.json()["showcase"] == [pins[0], {**pins[1], "serial": None}])
check("the binder shows it", c.get("/api/cards/binder", params={"member": "Alpha"}).json()["showcase"] == r.json()["showcase"])
check("not a card you don't have", c.put("/api/cards/showcase", json={"cards": [{"season": "21-22", "card": "MIL:mil-2", "tier": "base"}]}, headers=A).status_code == 403)
check("not someone else's copy", c.put("/api/cards/showcase", json={"cards": [{"season": "21-22", "card": "BOS:bos-1", "tier": "silver", "serial": 9}]}, headers=A).status_code == 403)
check("not a number you don't hold", c.put("/api/cards/showcase", json={"cards": [{**pins[0], "serial": 4}]}, headers=A).status_code == 403)
check("not the same copy twice", c.put("/api/cards/showcase", json={"cards": [pins[0], pins[0]]}, headers=A).status_code == 422)
check("at most five", c.put("/api/cards/showcase", json={"cards": [pins[1]] * 6}, headers=A).status_code == 422)
check("signed in only", c.put("/api/cards/showcase", json={"cards": []}).status_code in (401, 403))
cards._save(cards._hits_path("21-22"), [])
check("a copy you no longer have drops out", c.get("/api/cards/binder", params={"member": "Alpha"}).json()["showcase"] == [{**pins[1], "serial": None}])
check("an empty showcase clears it", c.put("/api/cards/showcase", json={"cards": []}, headers=A).json()["showcase"] == []
      and c.get("/api/cards/binder", params={"member": "Alpha"}).json()["showcase"] == [])

print("the site's copy")
js = next((p for p in (ROOT.parent / "nbn-today-dev/cards/cards.js", ROOT.parent / "nbn-today/cards/cards.js") if p.exists()), None)
if js:
    src = js.read_text()
    check("runs and pack size match cards.js",
          re.search(r"RUN = \{ silver: (\d+), gold: (\d+) \}", src).groups() == (str(saved_run["silver"]), str(saved_run["gold"]))
          and f"PACK_SIZE = {cards.PACK_SIZE};" in src and f"MOMENT_RUN = {cards.MOMENT_RUN};" in src
          and f"PACK_PRICE = {cards.PACK_PRICE};" in src and f"BUY_LIMIT = {cards.BUY_LIMIT};" in src)
else:
    print("  [skip] no cards/cards.js beside this checkout")

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("CARDS TESTS PASS")
