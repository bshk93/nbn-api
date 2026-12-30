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
import routers.fo_channels as ch  # noqa: E402
import routers.tradeblock_alerts as ta  # noqa: E402
import routers.tradeblock_board as tb  # noqa: E402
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
(TMP / "was-roster.csv").write_text("SLUG\n" + "\n".join(BIOS) + "\n")

NOW = datetime(2027, 1, 5, 12, 0, tzinfo=LEAGUE_TZ)
STORE: dict = {}
CALLS: list = []
REFUSE: dict = {}
ta.league_now = lambda: NOW
tb._data = lambda: (copy.deepcopy(STORE), BIOS, OVRS, S, {})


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
text = body["embeds"][0]["description"]
check("81 is in", "**Ed Edge** · C 81 · $10M · listening" in text and "want a 1st" in text, text)
check("80 is not", "Role" not in text)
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
put("Sam Star", "shopping"), later(minutes=1)
sent = later(minutes=11)
check("listening to shopping posts again, and he leaves the old post", sent == ["POST", "PATCH"], sent)
check("under its own title", CALLS[0][2]["embeds"][0]["title"] == ta.TITLES["shopped"])
check("the old post keeps the other", "Gus Good" in CALLS[1][2]["embeds"][0]["description"]
      and "Sam Star" not in CALLS[1][2]["embeds"][0]["description"])
put("Sam Star"), later(minutes=1), put("Sam Star", "shopping"), later(minutes=1)
check("flipping back and forth doesn't repeat it", "POST" not in later(minutes=15))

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

print("\non the board's thread")


class Stop(Exception):
    pass


def stop(_seconds):
    raise Stop


def broken():
    raise RuntimeError("board down")


ran = []
real = ta.step, tb.tick, tb.time.sleep
ta.step, tb.tick, tb.time.sleep = lambda: ran.append(1), broken, stop
try:
    tb._run()
except Stop:
    pass
ta.step, tb.tick, tb.time.sleep = real
check("alerts run even when the board fails", ran == [1])

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("ALL PASS")
