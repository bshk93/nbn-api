"""Trade votes: the #transactions trade card, its "Who won?" buttons, the
site's vote, and what #roster-log copies from the card. Nothing here touches
disk or Discord.

    venv/bin/python -m tests.test_trade_votes
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import HTTPException  # noqa: E402

import routers.discord_transport as tp  # noqa: E402
import routers.roster_log_relay as rl  # noqa: E402
import routers.trade_votes as tv  # noqa: E402
import routers.trc_discord as td  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}{(' — ' + str(extra)) if extra and not cond else ''}")
    if not cond:
        FAILS.append(name)


STORE, QUEUE = {}, []
tv._load = lambda: STORE
tv._save = lambda s: None
tv.log_write = lambda *a: None
LOGOS = {"BOS": "<:Celtics:11>", "UTA": "<a:jazz:22>"}
tv.tradeblock_board.saved_logos = lambda: LOGOS
tv.season_clock.current_season = lambda: "26-27"
tv.load_ovr = lambda: {"irving-kyrie": [{"date": "x", "ovr": 80}, {"date": "y", "ovr": 86}]}
tv.load_player_bios = lambda: {
    "irving-kyrie": {"name": "IRVING, KYRIE", "salaries": {"25-26": "$1", "26-27": "$57,218,610", "27-28": "$66,892,000"},
                     "cap_holds": {"27-28": "UFA"}},
    "schroder-dennis": {"name": "SCHRODER, DENNIS", "type": "draft-rights"},
    "jones-kam": {"name": "JONES, KAM"}}
tv.trc_notify.DISCORD_TRADES_CHANNEL = "trades"
tp.DISCORD_BOT_TOKEN = "t"
tp._enqueue = QUEUE.append
td.load_members = lambda: {"Ann": {"discord_id": "1", "roles": ["bos"]}, "Bob": {"discord_id": "2", "roles": []}}

ITEM = {"parties": ["BOS", "UTA"], "finalized": {"league_year": "26-27"}, "trade": {
    "transfers": [
        {"from_team": "UTA", "to_team": "BOS", "assets": [{"type": "player", "slug": "irving-kyrie"}]},
        {"from_team": "BOS", "to_team": "UTA", "assets": [
            {"type": "player", "slug": "schroder-dennis"},
            {"type": "pick", "year": 2031, "round": 1, "orig": "SAS", "protection": 10}]}],
    "releases": {"UTA": ["jones-kam"]}}}


def field(message, name):
    return next((f["value"] for f in message["embeds"][0]["fields"] if f["name"].startswith(name)), None)


def bar(logo, n, cells, pct):
    return f"{logo} {'🟦' * cells}{'⬜' * (10 - cells)} **{n}** · {pct}%"


def labels(message):
    return [b["label"] for row in message["components"] for b in row["components"]]


def click(did, choice, txn="t1", private=False):
    return tv.handle_component({"member": {"user": {"id": did}},
                                "message": {"id": "private9" if private else "m1", "channel_id": "trades"},
                                "data": {"custom_id": f"trade_won:{choice}:{txn}{':me' if private else ''}"}})


def edited():
    """The card as the last queued edit leaves it."""
    return QUEUE[-1]["payload"] if QUEUE and QUEUE[-1].get("edit") == "m1" else None


def locked(reply):
    return [b["label"] for row in reply["data"]["components"] for b in row["components"] if b.get("disabled")]


print("the card")
check("it posts", tv.post_trade(ITEM, 59, "t1") and len(QUEUE) == 1)
msg = QUEUE[-1]["payload"]
check("titled by number and teams", msg["embeds"][0]["title"] == "Trade 59 · <:Celtics:11> BOS ⇄ <a:jazz:22> UTA")
check("a player shows his rating and what is left on his deal",
      field(msg, "<:Celtics:11> BOS receives") == "**Kyrie Irving** · *86 OVR · 1 yr · $57.2M*", field(msg, "<:Celtics:11> BOS receives"))
check("draft rights and picks read right",
      field(msg, "<a:jazz:22> UTA receives") == "**Dennis Schroder** · *draft rights*\nSAS '31 1st (top-10 protected)", field(msg, "<a:jazz:22> UTA receives"))
three = tv.card({**STORE["t1"], "sides": [*STORE["t1"]["sides"], {"team": "LAL", "receives": [], "releases": []}]})
check("with three teams each asset names the team it came from",
      field(three, "<:Celtics:11> BOS receives") == "**Kyrie Irving** (UTA) · *86 OVR · 1 yr · $57.2M*"
      and field(three, "<a:jazz:22> UTA receives").endswith("SAS '31 1st (top-10 protected) (BOS)"))
check("releases are listed", field(msg, "<a:jazz:22> UTA releases") == "**Kam Jones**")
check("a button per team, Even, and the link", labels(msg) == ["BOS", "UTA", "Even", "My vote", "View trade"], labels(msg))
check("the buttons carry the logos", [b.get("emoji") for b in msg["components"][0]["components"]] == [
    {"name": "Celtics", "id": "11", "animated": False}, {"name": "jazz", "id": "22", "animated": True}, {"name": "⚖️"}, None, None])
check("no votes yet: empty bars, no percent", "<:Celtics:11> " + "⬜" * 10 + " **0**\n" in field(msg, "Who won? · 0 votes"))
check("bars show each share, and any vote fills a cell",
      tv._bars({"BOS": 24, "UTA": 1, "even": 0}, LOGOS).split("\n") ==
      [bar("<:Celtics:11>", 24, 10, 96), bar("<a:jazz:22>", 1, 1, 4), bar("⚖️", 0, 0, 0)])
LOGOS.clear()
bare = tv.card(STORE["t1"])
check("without logos it falls back to the abbreviations", bare["embeds"][0]["title"] == "Trade 59 · BOS ⇄ UTA"
      and field(bare, "Who won?").startswith("**BOS** ") and "emoji" not in bare["components"][0]["components"][0])
LOGOS.update({"BOS": "<:Celtics:11>", "UTA": "<a:jazz:22>"})

P = lambda slug: {"type": "player", "slug": slug}
mixed = [{"type": "pick", "year": 2030, "round": 2}, P("none"), {"type": "pick", "year": 2027, "round": 2}, P("low"), P("top")]
order = sorted(mixed, key=lambda a: tv._order(a, {"low": [{"ovr": 70}], "top": [{"ovr": 86}]}))
check("players by rating, best first, then picks by year",
      [a.get("slug") or a["year"] for a in order] == ["top", "low", "none", 2027, 2030], order)

print("\n#roster-log's copy")
check("one asset to a line, with its protection, no bold names, votes, ratings or contracts",
      rl._embed_text(msg["embeds"][0]) ==
      "**Trade 59 · BOS ⇄ UTA**\n**BOS receives**\nKyrie Irving\n**UTA receives**\nDennis Schroder\n"
      "SAS '31 1st (top-10 protected)\n**UTA releases**\nKam Jones", rl._embed_text(msg["embeds"][0]))

print("\nvoting from Discord")
r = click("1", "BOS")
check("a click edits the card with the count (a trade's own team may vote)",
      bar("<:Celtics:11>", 1, 10, 100) in field(edited(), "Who won? · 1 vote"))
check("and answers privately with the vote", r["type"] == 4 and r["data"]["flags"] == 64
      and r["data"]["content"].startswith("You voted <:Celtics:11> **BOS** on Trade 59. You can change it until <t:"), r)
check("the pick is locked, the others can be switched to",
      locked(r) == ["BOS"] and labels(r["data"]) == ["BOS", "UTA", "Even"], r)
check("no names on Discord", "Ann" not in str(edited()) + str(r))
n = len(QUEUE)
r = click("1", "mine")
check("My vote shows it and changes nothing", locked(r) == ["BOS"] and r["type"] == 4 and len(QUEUE) == n
      and STORE["t1"]["votes"]["Ann"]["choice"] == "BOS")
r = click("2", "mine")
check("My vote before voting asks, with nothing locked", "haven't voted" in r["data"]["content"]
      and locked(r) == [] and "Bob" not in STORE["t1"]["votes"])
click("1", "BOS")
r = click("1", "even", private=True)
check("switching on the private reply updates it in place", r["type"] == 7 and locked(r) == ["Even"]
      and "from <:Celtics:11> **BOS** to ⚖️ **Even**" in r["data"]["content"], r)
check("one vote per member, and it can change", field(edited(), "Who won? · 1 vote").startswith("\n".join(
          [bar("<:Celtics:11>", 0, 0, 0), bar("<a:jazz:22>", 0, 0, 0), bar("⚖️", 1, 10, 100)])))
r = click("9", "UTA")
check("an unlinked account is told to /link, privately", "/link" in r["data"]["content"] and r["data"]["flags"] == 64)
check("a made-up choice is refused", click("2", "LAL")["type"] == 4 and "Bob" not in STORE["t1"]["votes"])
check("a click on the card teaches us its message id, one on the private reply doesn't", STORE["t1"]["message"] == {"id": "m1", "channel": "trades"})

print("\nvoting on the site")
QUEUE.clear()
pub = tv.put_trade_vote("t1", tv.VoteBody(choice="UTA"), {"name": "Bob", "roles": []})
check("same record, with names", pub["votes"] == {"Ann": "even", "Bob": "UTA"} and pub["counts"]["UTA"] == 1, pub)
check("it edits the Discord post", len(QUEUE) == 1 and QUEUE[0]["edit"] == "m1"
      and bar("<a:jazz:22>", 1, 5, 50) in field(QUEUE[0]["payload"], "Who won?"))
check("the list is public and holds no Discord ids", "message" not in tv.list_trade_votes()[0])

print("\nafter thirty days")
def opened(**ago):
    return (datetime.now(timezone.utc) - timedelta(**ago)).isoformat()


STORE["t1"].update(opened_at=opened(days=29), closes_at=opened(days=22))
check("a trade posted under the 7-day limit gets the 30 days too",
      tv.is_open(STORE["t1"]) and tv.list_trade_votes()[0]["closes_at"] > opened())
STORE["t1"]["opened_at"] = opened(days=30, minutes=1)
r = click("1", "UTA")
check("a click takes the vote buttons off and counts nothing",
      labels(edited()) == ["View trade"] and STORE["t1"]["votes"]["Ann"]["choice"] == "even")
check("and says privately that it's over, with the vote as it stands", r["data"]["components"] == []
      and r["data"]["content"] == "You voted ⚖️ **Even** on Trade 59. Voting has closed.", r)
check("an old My vote button still answers", click("1", "mine")["data"] == r["data"])
try:
    tv.put_trade_vote("t1", tv.VoteBody(choice="BOS"), {"name": "Bob", "roles": []})
    check("the site refuses too", False)
except HTTPException as exc:
    check("the site refuses too", exc.status_code == 409)

print("\nbig trades")
big = tv._fields("BOS receives", ["x" * 100] * 25)
check("a long side splits under Discord's field limit", len(big) == 3 and all(len(f["value"]) <= 1024 for f in big))
five = {**STORE["t1"], "opened_at": opened(days=1),
        "sides": [{"team": t, "receives": [], "releases": []} for t in ("BOS", "UTA", "LAL", "MIA", "SAS")]}
check("five teams wrap to a second row", [len(row["components"]) for row in tv.card(five)["components"]] == [5, 3])

print("\ndelivery")
calls, got = [], []


class R:
    status_code = 200
    def json(self): return {"id": "m9", "channel_id": "trades"}


tp.httpx.post = lambda url, **kw: calls.append(("POST", url)) or R()
tp.httpx.patch = lambda url, **kw: calls.append(("PATCH", url)) or R()


def boom(message):
    got.append(message["id"])
    raise RuntimeError("disk full")


check("a post hands back its message, and a failing callback never reposts",
      tp._post({"channel": "trades", "payload": {}, "on_sent": boom}) and got == ["m9"] and len(calls) == 1)
tp._post({"channel": "trades", "payload": {}, "edit": "m9"})
check("an edit is a PATCH on that message", calls[-1][0] == "PATCH" and calls[-1][1].endswith("/trades/messages/m9"))

print()
if FAILS:
    print(f"FAILED: {FAILS}")
    sys.exit(1)
print("ALL PASS")
