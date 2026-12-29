"""The live tradeblock board (routers/tradeblock_board.py): what it says, that
it fits Discord's limits, and that it posts once a day, edits only on a change
and never leaves two boards up.

Data files are a temp directory and Discord is a fake, so nothing is sent.

    venv/bin/python -m tests.test_tradeblock_board
"""
from __future__ import annotations

import itertools
import re
import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import routers.fo_channels as ch  # noqa: E402
import routers.players as pl  # noqa: E402
import routers.roster_picks as rp  # noqa: E402
import routers.tradeblock_board as tb  # noqa: E402
from routers.league_time import LEAGUE_TZ  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}{(' — ' + str(extra)) if extra else ''}")
    if not cond:
        FAILS.append(name)


TMP = Path(tempfile.mkdtemp())
tb.DATA_DIR, tb.BOARD_FILE = TMP, TMP / "tradeblock-board.json"
tb.DISCORD_TRADEBLOCK_CHANNEL = "chan"
tb.league_now = lambda: datetime(2026, 12, 29, 12, 0, tzinfo=LEAGUE_TZ)
SEASON = "26-27"
BIOS = {
    "mccollum-cj": {"name": "MCCOLLUM, CJ", "salaries": {SEASON: "$9,400,000"}, "position": {"primary": "PG"}},
    "sarr-alex": {"name": "SARR, ALEX", "salaries": {SEASON: "$13,800,000"}, "position": {"primary": "C"}},
    "mashack-jahmai": {"name": "MASHACK, JAHMAI", "type": "two-way", "position": {"primary": "SG"}},
}
OVRS = {"mccollum-cj": [{"date": "a", "ovr": 80}, {"date": "b", "ovr": 82}], "sarr-alex": [{"date": "a", "ovr": 85}]}
(TMP / "was-roster.csv").write_text("SLUG\n" + "\n".join(BIOS) + "\n")
CLAIMS = {(2027, 1, "WAS"): {"WAS"}, (2028, 2, "NYK"): {"WAS", "NYK"}, (2029, 1, "WAS"): {"BOS"}}


def text(conf, blocks, claims=CLAIMS):
    return "\n".join(e["description"] for e in tb.render(conf, blocks, BIOS, OVRS, SEASON, claims)["embeds"])


print("\nwhat it says")
BLOCK = {"WAS": {
    "players": [{"player": "Cj Mccollum", "stance": "shopping", "notes": "a *big*\nask @everyone"},
                {"player": "Alex Sarr"}, {"player": "Jahmai Mashack"}, {"player": "Nobody Known"}],
    "picks": [{"year": 2027, "round": "1st", "team": "Own"}, {"year": 2028, "round": "2nd", "team": "from NYK"},
              {"year": 2026, "round": "1st", "team": "Own"}, {"year": 2029, "round": "1st", "team": "Own"}],
    "off_limits": {"players": [{"player": "Secret Star"}], "picks": []},
    "motive": {"direction": "buying", "salary": "shed", "wants_positions": ["SF"], "wants_assets": ["young"], "note": "call me"}},
    "UTA": {"players": [], "picks": [], "motive": {"direction": "selling", "wants_positions": ["PG", "SG", "SF", "PF", "C"]}}}
east = text("East", BLOCK)
lines = east.split("\n")
check("direction, payroll and wants are on the team's line",
      lines[0] == "__**Washington Wizards**__ — Buying · shedding salary · wants SF, young players", lines[0])
check("the team's note is under it", lines[1] == "\u3000*call me*", lines[1])
check("best rating first, with position, OVR and salary", lines[2] == "**Alex Sarr** · C · 85 OVR · $14M", lines[2])
check("latest OVR, the bio's spelling, and shopping marked", lines[3] == "🔥 **CJ McCollum** · PG · 82 OVR · $9.4M", lines[3])
check("a note is one line without markdown", lines[4] == "\u3000*a big ask @everyone*", lines[4])
NEW = {"ATL": {"players": [{"player": "Old Guy", "added_at": "2026-12-20"}], "picks": []},
       "BOS": {"players": [{"player": "Dated Today", "added_at": "2026-12-29"}], "picks": []},
       "WAS": {"players": [{"player": "Alex Sarr", "added_at": "2026-12-16"}, {"player": "Cj Mccollum", "added_at": "2026-12-16"},
                           {"player": "Jahmai Mashack", "added_at": "2026-12-16", "changed_at": "2026-12-29T09:00:00-05:00"}],
               "picks": [{"year": 2027, "round": "1st", "team": "Own", "changed_at": "2026-12-29T10:00:00-05:00"}]},
       "MIA": {"players": [], "picks": [], "motive": {"direction": "selling", "updated_at": "2026-12-25"}}}
new = text("East", NEW)
at = [new.index(x) for x in ("Wizards", "2027 1st", "Mashack", "Sarr", "McCollum", "Celtics", "Heat", "Hawks")]
check("newest change first, for teams and within one; the same day goes by rating", at == sorted(at), new)
check("a two-way says so", "**Jahmai Mashack** · SG · two-way" in lines, lines)
check("a name that matches nobody still shows", "**Nobody Known**" in lines)
check("own pick, then an acquired one with its origin", "2027 1st" in lines and "2028 2nd (NYK)" in lines, lines)
check("a used pick and a dealt one are left out", "2026" not in east and "2029" not in east, east)
check("off limits never shows", "Secret" not in east)
check("teams with nothing are named once", "*Nothing listed: ATL, BKN" in east and "WAS" not in lines[-1], lines[-1])
west = text("West", BLOCK)
check("a stance with no listings has a section, not a place in the empty list",
      "__**Utah Jazz**__ — Selling · wants any position" in west and "UTA" not in west, west)
body = tb.render("West", BLOCK, BIOS, OVRS, SEASON, CLAIMS)
check("the buttons are at the bottom of the board only",
      [b["url"] for b in body["components"][0]["components"]] == ["https://nbn.today/trade/#desk", "https://nbn.today/trade/#market"]
      and "components" not in tb.render("East", BLOCK, BIOS, OVRS, SEASON, CLAIMS))
check("nobody can be pinged from a note", body["allowed_mentions"] == {"parse": []})

check("salary is whole millions from $10M up",
      [tb._dollars(n) for n in (850_000, 4_849_000, 9_949_000, 9_960_000, 50_100_000)] == ["$850K", "$4.8M", "$9.9M", "$10M", "$50M"])
check("a note saved mid-sentence ends in …, a finished one doesn't",
      tb._clip("Has to be", 200) == "Has to be…" and tb._clip("Picks or solid pf", 200) == "Picks or solid pf")
check("a note too long is cut at a word", tb._clip("wants a starting center back", 20) == "wants a starting…", tb._clip("wants a starting center back", 20))

print("\nplayers nobody has confirmed")


def was(*players, picks=()):
    out = text("East", {"WAS": {"players": [{"player": n, **kw} for n, kw in players], "picks": list(picks)}}).split("\n\n")[0]
    return [ln.split(" · ")[0].strip("*") for ln in out.split("\n")[1:]]


D = lambda d, **kw: {"added_at": d, **kw}  # noqa: E731
FRESH = [("A", D("2026-12-20")), ("B", D("2026-12-19")), ("C", D("2026-12-18"))]
check("over two weeks folds into the count at the bottom",
      was(*FRESH, ("Old", D("2026-12-14")), ("Older", D("2026-10-22"))) == ["A", "B", "C", "+2 more"])
check("two weeks to the day doesn't", was(*FRESH, ("D", D("2026-12-15"))) == ["A", "B", "C", "D"])
check("three or fewer listed, nothing folds", was(*[(n, D("2026-10-22")) for n in "XYZ"]) == ["X", "Y", "Z"])
check("all old, the newest three still show",
      was(*[(f"P{i}", D(f"2026-10-{20 + i}")) for i in range(5)]) == ["P4", "P3", "P2", "+2 more"])
check("Still available keeps him up, until it lapses",
      was(*FRESH, ("Yes", D("2026-11-13", snoozed_until="2027-01-10"))) == ["A", "B", "C", "Yes"]
      and was(*FRESH, ("No", D("2026-11-13", snoozed_until="2026-12-28"))) == ["A", "B", "C", "+1 more"])
check("so does a new stance or note", len(was(*FRESH, ("S", D("2026-11-13", stance_at="2026-12-20")),
      ("N", D("2026-11-13", changed_at="2026-12-28T10:00:00-05:00")))) == 5)
check("a pick counts as listed but never folds",
      was(*FRESH[:2], ("Old", D("2026-10-22")), picks=[{"year": 2027, "round": "1st", "team": "Own", "added_at": "2026-10-01"}])
      == ["A", "B", "2027 1st", "+1 more"])

print("\nteam logos")
E = lambda name, id_="1", **kw: {"name": name, "id": id_, **kw}  # noqa: E731
got = tb.match_emojis([E("lakerstb", "1"), E("lakers", "2"), E("celtics_logo", "3"), E("UTA", "4"), E("wolvestb", "5"),
                       E("heat_check", "6"), E("knicks", "7", available=False), E("suns", "8", animated=True)])
check("the server's emojis are matched by team name", got.get("BOS") == "<:celtics_logo:3>" and got.get("UTA") == "<:UTA:4>", got)
check("the current logo wins over the throwback, which fills in alone",
      got["LAL"] == "<:lakers:2>" and got["MIN"] == "<:wolvestb:5>", got)
check("an emoji that only mentions a team is not its logo, nor is a locked one", "MIA" not in got and "NYK" not in got, got)
check("an animated one is tagged as such", got["PHX"] == "<a:suns:8>", got)
logod = tb.render("West", {"UTA": {"players": [{"player": "X"}]}, "LAL": {"players": [{"player": "Y"}]}}, BIOS, OVRS, SEASON,
                  CLAIMS, {"UTA": "<:UTA:4>"})["embeds"][0]["description"]
check("the logo sits before the team name, and a team without one is just its name",
      "<:UTA:4> __**Utah Jazz**__" in logod and "\n__**Los Angeles" in "\n" + logod, logod)

print("\nfits Discord")


def size(b):
    return sum(len(e["description"]) + len(e.get("title", "")) + len(e.get("footer", {}).get("text", "")) for e in b["embeds"])


for n, note in ((6, "x" * 300), (18, "x" * 300), (45, "x" * 300)):
    big = {t: {"players": [{"player": f"Some Longish Name{i}", "notes": note} for i in range(n)], "picks": [],
               "motive": {"direction": "buying", "salary": "take_on", "wants_positions": ["PG", "SG", "SF", "PF"],
                          "wants_assets": list(tb.ASSETS), "note": note}} for t in tb.CONFERENCES["East"]}
    b = tb.render("East", big, BIOS, OVRS, SEASON, CLAIMS, {t: f"<:{t}logo:{10**18}>" for t in big})
    joined = "\n".join(e["description"] for e in b["embeds"])
    check(f"{n} players a team with long notes stays under the limits",
          size(b) <= 6000 and all(len(e["description"]) <= 4096 for e in b["embeds"]), size(b))
    check("every team is still there", all(f"**{tb.TEAM_NAMES[t]}**" in joined for t in big))
check("a shortened list says how many are missing", len(set(re.findall(r"\+(\d+) more", joined))) == 1 and joined.count(" more") == 15)

print("\nposting and editing")
CALLS, MESSAGES, ERR, IDS = [], {}, {}, itertools.count(1)
NOW = [datetime(2027, 1, 4, 8, 0, tzinfo=LEAGUE_TZ)]
tb.league_now = lambda: NOW[0]


def fake(method, path, body=None):
    CALLS.append((method, path))
    err = ERR.get(method)
    if err and err[0] <= 0:
        raise err[1]
    if err:
        err[0] -= 1
    if method == "GET":
        return {"guild_id": "g"} if path.startswith("/channels") else [E("wizards", "9")]
    if method == "POST":
        mid = f"m{next(IDS)}"
        MESSAGES[mid] = body
        return {"id": mid}
    mid = path.rsplit("/", 1)[1]
    if mid not in MESSAGES:
        raise ch.DiscordError(404, tb.UNKNOWN_MESSAGE)
    if method == "DELETE":
        del MESSAGES[mid]
    else:
        MESSAGES[mid] = body
    return {}


def tick():
    CALLS.clear()
    try:
        tb.tick()
    except ch.DiscordError as exc:
        return exc
    return [m for m, _ in CALLS if m != "GET"]


ch._call = fake
STORE = {"WAS": {"players": [{"player": "Alex Sarr"}], "picks": []}}
rp.load_trading_block = lambda: STORE
pl.player_bios_shared, pl.ovr_shared = lambda: BIOS, lambda: OVRS
tb._pick_claims = lambda: CLAIMS
tb.season_clock.current_season = lambda: SEASON

check("the first board waits for 11am too", tick() == [])
NOW[0] = datetime(2027, 1, 4, 11, 0, tzinfo=LEAGUE_TZ)
check("the first run posts East then West", tick() == ["POST", "POST"]
      and [m["embeds"][0]["title"] for m in MESSAGES.values()] == ["Tradeblock · East", "Tradeblock · West"])
check("with the server's logo", "<:wizards:9> __**Washington" in list(MESSAGES.values())[0]["embeds"][0]["description"])
tick()
check("which is looked up once a day", CALLS == [], CALLS)
check("nothing changed, nothing sent", tick() == [])
STORE["WAS"]["players"].append({"player": "Cj Mccollum"})
check("a new listing edits only its conference", tick() == ["PATCH"])
check("the edit is on the board", "CJ McCollum" in list(MESSAGES.values())[0]["embeds"][0]["description"])
OVRS["sarr-alex"].append({"date": "c", "ovr": 86})
check("so does a new rating", tick() == ["PATCH"])
NOW[0] = datetime(2027, 1, 5, 10, 59, tzinfo=LEAGUE_TZ)
check("the next day waits for 11am", tick() == [])
NOW[0] = datetime(2027, 1, 5, 11, 0, tzinfo=LEAGUE_TZ)
before = set(MESSAGES)
check("then a new board goes up before the old one comes down", tick() == ["POST", "POST", "DELETE", "DELETE"])
check("only the new one is left", len(MESSAGES) == 2 and not before & set(MESSAGES))
check("once a day", tick() == [])

MESSAGES.pop(list(MESSAGES)[0])
STORE["WAS"]["players"].pop()
tick()
check("a board someone deleted is replaced whole", len(MESSAGES) == 2, MESSAGES.keys())

NOW[0] = datetime(2027, 1, 6, 11, 0, tzinfo=LEAGUE_TZ)
before = set(MESSAGES)
ERR["POST"] = [1, ch.DiscordError(500)]
r = tick()
check("a post that fails halfway leaves the old board up", isinstance(r, ch.DiscordError) and before <= set(MESSAGES))
ERR.clear()
tick()
check("the next try clears the half board and the old one", len(MESSAGES) == 2 and not before & set(MESSAGES), MESSAGES.keys())

NOW[0] = datetime(2027, 1, 6, 12, 0, tzinfo=LEAGUE_TZ)
state = tb._load_json(tb.BOARD_FILE, {})
state["emoji_date"], tb._emoji_try = "", 0
ERR["GET"] = [0, ch.DiscordError(500)]
check("a failed lookup keeps the last logos", tb._emojis(state, "2027-01-06") == {"WAS": "<:wizards:9>"})
ERR.clear()

NOW[0] = datetime(2027, 1, 7, 11, 0, tzinfo=LEAGUE_TZ)
ERR["DELETE"] = [0, ch.DiscordError(500)]
tick()
ERR.clear()
tick()
check("a delete that fails is tried again", len(MESSAGES) == 2, MESSAGES.keys())

NOW[0] = datetime(2027, 1, 8, 11, 0, tzinfo=LEAGUE_TZ)
real, tb._save_json = tb._save_json, lambda *a: (_ for _ in ()).throw(OSError("disk full"))
CALLS.clear()
try:
    tb.tick()
except OSError:
    pass
tb._save_json = real
check("nothing is posted when its id couldn't be saved", not [c for c in CALLS if c[0] != "GET"], CALLS)

tb.DISCORD_TRADEBLOCK_CHANNEL = ""
tb.start_tradeblock_board()
check("no channel, no thread", not tb._started)

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("ALL PASS")
