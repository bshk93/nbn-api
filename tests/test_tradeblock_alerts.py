"""The 24-hour big-name posts (routers/tradeblock_alerts.py): who gets one,
when it goes up, and when it comes down.

Data files are a temp directory and Discord is a fake, so nothing is sent.

    venv/bin/python -m tests.test_tradeblock_alerts
"""
from __future__ import annotations

import copy
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import routers.fa_notify as fa  # noqa: E402
import routers.fo_channels as ch  # noqa: E402
import routers.tradeblock_alerts as ta  # noqa: E402
import routers.tradeblock_board as tb  # noqa: E402
import routers.tradeblock_howto as th  # noqa: E402
from routers.league_time import LEAGUE_TZ  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}{(' — ' + str(extra)) if extra and not cond else ''}")
    if not cond:
        FAILS.append(name)


TMP = Path(tempfile.mkdtemp())
tb.DATA_DIR, ta.ALERTS_FILE = TMP, TMP / "tradeblock-alerts.json"
tb.BOARD_FILE = TMP / "tradeblock-board.json"
tb.DISCORD_TRADEBLOCK_CHANNEL = "chan"
S = "26-27"
BIOS = {k: {"name": n, "salaries": {S: "$10,000,000"}, "position": {"primary": "C"}} for k, n in {
    "star-sam": "STAR, SAM", "good-gus": "GOOD, GUS", "edge-ed": "EDGE, ED", "role-ron": "ROLE, RON"}.items()}
OVRS = {k: [{"date": "a", "ovr": o}] for k, o in {"star-sam": 90, "good-gus": 85, "edge-ed": 81, "role-ron": 80}.items()}
BIOS["edge-ed"].update(photo_url="https://x/ed.jpg", dob="2000-06-01")
fa.ovr_shared = lambda: OVRS
fa.league_today = lambda: NOW.date()
(TMP / "was-roster.csv").write_text("SLUG\n" + "\n".join(BIOS) + "\n")

NOW = datetime(2027, 1, 5, 12, 0, tzinfo=LEAGUE_TZ)
STORE: dict = {}
CALLS: list = []
REFUSE: dict = {}
ta.league_now = lambda: NOW
SEASON_NOW = S
tb._data = lambda: (copy.deepcopy(STORE), BIOS, OVRS, SEASON_NOW, {})


def fake(method, path, body=None):
    CALLS.append((method, path, body))
    if method in REFUSE:
        raise REFUSE[method]
    return {"id": str(100 + len(CALLS))}


tb._call = fake


def put(name, stance="listening", notes="", changed=None):
    was = STORE.setdefault("WAS", {"players": [], "picks": []})["players"]
    was[:] = [p for p in was if p["player"] != name]
    was.append({"player": name, "stance": stance, "notes": notes,
                "changed_at": (changed or NOW).isoformat()})


def drop(name):
    STORE["WAS"]["players"][:] = [p for p in STORE["WAS"]["players"] if p["player"] != name]


def later(**kw):
    """Move the clock, run once, return what was sent."""
    global NOW
    NOW += timedelta(**kw)
    CALLS.clear()
    ta.tick()
    return [c[0] for c in CALLS]


def reset():
    global STORE
    STORE = {}
    REFUSE.clear()
    ta.ALERTS_FILE.unlink(missing_ok=True)
    later(minutes=1)


print("\nwho gets a post")
put("Sam Star")
check("the first run posts nothing", later(minutes=1) == [] and later(minutes=30) == [])
reset()
put("Ron Role"), put("Ed Edge", notes="want a 1st")
check("nothing straight away", later(minutes=1) == [])
check("nor at 50 seconds", later(seconds=50) == [])
check("one post after a minute", later(seconds=10) == ["POST"])
body = CALLS[0][2]
card = body["embeds"][0]
check("81 is in", card["title"] == "Ed Edge is on the block" and card["url"].endswith("/players/?p=edge-ed"), card)
check("with the stance and the note", card["description"] ==
      "The Washington Wizards are listening to offers.\n*want a 1st*", card)
check("his headshot", card.get("thumbnail") == {"url": "https://nbn.today/api/players/edge-ed/cutout?clear=1"}, card)
check("position, age, OVR and salary", card["footer"]["text"] == "C · 26 years old · 81 OVR · $10M", card)
check("no plan when the team set none", "fields" not in card)
check("80 is not", len(body["embeds"]) == 1)
button = body["components"][0]["components"][0]
check("the button is the team's roster page", button["style"] == 5
      and button["url"] == "https://nbn.today/teams/rosters/#was", button)
check("nobody is pinged", body["allowed_mentions"] == {"parse": []})
check("not posted again", later(minutes=1) == [] and later(minutes=5) == [])

print("\nwhen it comes down")
put("Ed Edge", notes="want two 1sts")
check("a new note edits it", later(minutes=1) == ["PATCH"])
check("still up at 23 hours", later(hours=23) == [])
check("deleted at 24", later(hours=1) == ["DELETE"])
drop("Ed Edge"), later(minutes=1), put("Ed Edge")
check("off and on again within the week is quiet", later(minutes=1) == [] and later(minutes=15) == [])
drop("Ed Edge"), later(days=8), put("Ed Edge")
later(minutes=1)
check("after a week it posts again", later(minutes=11) == ["POST"])
drop("Ed Edge")
check("taken off the block, the post goes at once", later(minutes=1) == ["DELETE"])

print("\nmisclicks, groups and stances")
reset()
put("Sam Star"), later(minutes=1), drop("Sam Star")
check("on and off within the minute is never announced", later(seconds=30) == [] and later(minutes=15) == [])
put("Sam Star"), later(minutes=1), put("Gus Good")
later(seconds=30)
check("two stars share a post", later(seconds=30) == ["POST"] and later(minutes=15) == [])
put("Sam Star", "shopping")
sent = later(minutes=1)
check("listening to shopping inside the week edits his card", sent == ["PATCH"], sent)
check("which says so", any("are shopping him." in e["description"] for e in CALLS[0][2]["embeds"]))
check("and never posts again", later(minutes=15) == [])
put("Sam Star"), later(days=8), put("Sam Star", "shopping"), later(minutes=1)
check("after the week it is a post of its own", later(minutes=2) == ["POST"])
check("under its own title", [e["title"] for e in CALLS[0][2]["embeds"]] == ["Sam Star is being shopped"])

print("\nthree a season")


def relist(**kw):
    """Off, wait, on again: whether he is announced."""
    drop("Ed Edge"), later(**kw), put("Ed Edge"), later(minutes=1)
    return "POST" in later(minutes=2)


reset()
put("Ed Edge"), later(minutes=1), later(minutes=2)
check("not again at 6 days, 23 hours", not relist(days=6, hours=23))
check("a second and a third, a week apart", relist(days=7) and relist(days=7))
check("never a fourth", not relist(days=7) and not relist(days=60))
SEASON_NOW = "27-28"
check("a new season starts the count again", relist(days=1) and relist(days=7))
SEASON_NOW = S
ta._save_json(ta.ALERTS_FILE, {"seen": {}, "waiting": {}, "posts": [],
                              "posted": {"WAS:edge-ed": {"at": (NOW - timedelta(days=8)).isoformat(), "stance": "listening"}}})
check("an entry from before the count was one post", relist(minutes=1)
      and ta._load_json(ta.ALERTS_FILE, {})["posted"]["WAS:edge-ed"]["times"] == 2)

print("\ntaken off by mistake")
reset()
put("Sam Star"), later(minutes=1), later(minutes=2)
drop("Sam Star")
check("his post comes down", later(minutes=30) == ["DELETE"])
put("Sam Star")
check("back within 12 hours, so does his post", later(hours=11) == [] and later(minutes=1) == ["POST"])
kept = ta._load_json(ta.ALERTS_FILE, {})["posted"]["WAS:star-sam"]
check("without counting again", kept["times"] == 1, kept)
check("on its first clock", later(hours=12, minutes=20) == [] and later(minutes=10) == ["DELETE"])
reset()
put("Sam Star"), later(minutes=1), later(minutes=2)
drop("Sam Star"), later(minutes=5), put("Sam Star"), later(minutes=1), later(minutes=2)
drop("Sam Star"), later(minutes=5), put("Sam Star"), later(minutes=1)
check("only once a post", later(minutes=2) == [])
reset()
put("Sam Star"), later(minutes=1), later(minutes=2)
drop("Sam Star"), later(minutes=5), put("Sam Star")
check("12 hours is too late", later(hours=12) == [] and later(minutes=5) == [])
reset()
put("Sam Star"), put("Gus Good"), later(minutes=1), later(minutes=2)
drop("Sam Star"), later(minutes=5), put("Sam Star")
check("a teammate's post still up takes him back by an edit", later(minutes=5) == ["PATCH"]
      and len(CALLS[0][2]["embeds"]) == 2)
reset()
put("Sam Star"), later(minutes=1), later(minutes=2)
drop("Sam Star"), later(minutes=5), put("Sam Star"), put("Gus Good"), later(minutes=1)
check("a new name at the same time gets its own post", later(minutes=2) == ["POST", "POST"])

reset()
put("Sam Star"), later(days=2), put("Sam Star", "shopping"), later(minutes=1), later(minutes=2)
drop("Sam Star"), later(minutes=5), put("Sam Star"), later(minutes=1)
check("a shopped player put back as listening returns as listed", later(minutes=2) == ["POST"]
      and CALLS[0][2]["embeds"][0]["title"] == "Sam Star is on the block")

print("\nwhen something goes wrong")
reset()
put("Sam Star", changed=NOW - timedelta(days=3))
later(minutes=1)
check("an old listing that reappears isn't news", later(minutes=15) == [])
put("Gus Good"), later(minutes=1)
REFUSE["POST"] = ch.DiscordError(500)
NOW += timedelta(minutes=11)
CALLS.clear()
ta.step()
check("a refusal never reaches the board", [c[0] for c in CALLS] == ["POST"])
ta.step()
check("and it backs off", len(CALLS) == 1)
REFUSE.clear()
check("then it goes out", later(minutes=1) == ["POST"])
put("Gus Good", notes="new")
REFUSE["PATCH"] = ch.DiscordError(404, tb.UNKNOWN_MESSAGE)
check("a post someone deleted stays gone", later(minutes=1) == ["PATCH"] and later(minutes=5) == [])

print("\nwhat a card says")
stars = [{"name": f"P {n}", "facts": ["C 90", "$1M"], "ovr": 90, "entry": {}, "slug": "x", "bio": {}} for n in range(12)]
full = ta.render("OKC", stars, "new", {"direction": "buying", "wants_positions": ["PF"]})
check("ten cards at most, and the rest are counted", len(full["embeds"]) == 10 and full["content"].startswith("+2 more"))
check("no photo, no headshot", "thumbnail" not in full["embeds"][0])
check("the team's plan", full["embeds"][0]["fields"][0]["value"] == "Buying · wants PF")
long = [{**i, "name": "N" * 40, "entry": {"notes": "word " * 100}, "bio": BIOS["edge-ed"]} for i in stars]
wants = {"direction": "retooling", "salary": "shed", "wants_positions": ["PG", "SG", "SF", "PF"],
         "wants_assets": ["picks", "young", "vets", "expiring", "cap_relief"]}
size = sum(len(e["title"]) + len(e["description"]) + len(e["footer"]["text"])
           + sum(len(f["name"]) + len(f["value"]) for f in e["fields"])
           for e in ta.render("OKC", long, "shopped", wants)["embeds"])
check("the longest post fits Discord's 6,000 characters", size < 6000, size)

print("\non the board's thread")


class Stop(Exception):
    pass


def stop(_seconds):
    raise Stop


def broken():
    raise RuntimeError("board down")


ran = []
real = ta.step, tb.tick, tb.time.sleep
th.step = lambda: ran.append(0)
ta.step, tb.tick, tb.time.sleep = lambda: ran.append(1), broken, stop
try:
    tb._run()
except Stop:
    pass
ta.step, tb.tick, tb.time.sleep = real
check("the how-to and alerts run even when the board fails", ran == [0, 1])

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("ALL PASS")
