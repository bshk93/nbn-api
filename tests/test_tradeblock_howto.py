"""The pinned how-to (routers/tradeblock_howto.py): posted once, pinned,
edited in place. Discord is a fake, so nothing is sent.

    venv/bin/python -m tests.test_tradeblock_howto
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import routers.fo_channels as ch  # noqa: E402
import routers.tradeblock_board as tb  # noqa: E402
import routers.tradeblock_howto as th  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}{(' — ' + str(extra)) if extra and not cond else ''}")
    if not cond:
        FAILS.append(name)


th.HOWTO_FILE = Path(tempfile.mkdtemp()) / "tradeblock-howto.json"
tb.DISCORD_TRADEBLOCK_CHANNEL = "chan"
DAY = "2026-12-30"
th.league_today_str = lambda: DAY
CALLS: list = []
REFUSE: dict = {}


def fake(method, path, body=None):
    CALLS.append((method, path))
    if method in REFUSE:
        raise REFUSE[method]
    return {"id": "77"}


tb._call = fake


def run():
    CALLS.clear()
    th._next_try = 0
    th.step()
    return [m for m, _ in CALLS]


print("\nposting")
REFUSE["POST"] = ch.DiscordError(500)
check("a refusal stays off the board's thread", run() == ["POST"])
REFUSE.clear()
REFUSE["PUT"] = ch.DiscordError(403)
check("posted, even when it can't be pinned", run() == ["POST", "PUT"])
check("the pin isn't tried every minute", run() == [])
DAY = "2026-12-31"
REFUSE.clear()
check("but is the next day", run() == ["PUT"] and CALLS == [("PUT", "/channels/chan/messages/pins/77")], CALLS)
check("then nothing more, ever", run() == [])

print("\nchanging")
real = th.render
th.render = lambda: {**real(), "content": "new words"}
check("new wording edits the same post", run() == ["PATCH"] and run() == [])
th.render = real
REFUSE["PATCH"] = ch.DiscordError(404, tb.UNKNOWN_MESSAGE)
check("one someone deleted isn't posted again", run() == ["PATCH"] and run() == [])
REFUSE.clear()
th._save_json(th.HOWTO_FILE, {"channel": "chan", "id": None})
check("stopped half way through posting, it doesn't risk a second", run() == [])
tb.DISCORD_TRADEBLOCK_CHANNEL = "other"
check("a new channel gets its own", run() == ["POST", "PUT"])

print("\nwhat it says")
body = th.render()
check("three links to the site", [b["url"] for b in body["components"][0]["components"]] == [
    "https://nbn.today/trade/#desk", "https://nbn.today/trade/#market", "https://nbn.today/teams/rosters/"])
check("fits, and pings nobody", len(body["embeds"][0]["description"]) < 4096 and body["allowed_mentions"] == {"parse": []})

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("ALL PASS")
