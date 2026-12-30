"""The live tradeblock board (routers/tradeblock_board.py): what it says, that
it stays short, what its dropdowns answer, and that it posts once a day, edits
only on a change and never leaves two boards up.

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


def message(blocks, claims=CLAIMS, logos=None):
    return tb.render(blocks, BIOS, OVRS, SEASON, claims, logos)


def section(blocks, head, **kw):
    """The lines under one heading, or [] when it isn't there."""
    for part in message(blocks, **kw)["embeds"][0]["description"].split("\n\n"):
        lines = part.split("\n")
        if head in lines[0]:
            return lines[1:]
    return []


print("\none team's block, behind the dropdown")
BLOCK = {"WAS": {
    "players": [{"player": "Cj Mccollum", "stance": "shopping", "notes": "a *big*\nask @everyone"},
                {"player": "Alex Sarr"}, {"player": "Jahmai Mashack"}, {"player": "Nobody Known"}],
    "picks": [{"year": 2028, "round": "2nd", "team": "from NYK"}, {"year": 2027, "round": "1st", "team": "Own"},
              {"year": 2026, "round": "1st", "team": "Own"}, {"year": 2029, "round": "1st", "team": "Own"}],
    "off_limits": {"players": [{"player": "Secret Star"}], "picks": []},
    "motive": {"direction": "buying", "salary": "shed", "wants_positions": ["SF"], "wants_assets": ["young"], "note": "call me"}},
    "UTA": {"players": [], "picks": [], "motive": {"direction": "selling", "wants_positions": ["PG", "SG", "SF", "PF", "C"]}}}
STORE = dict(BLOCK)
rp.load_trading_block = lambda: STORE
pl.player_bios_shared, pl.ovr_shared = lambda: BIOS, lambda: OVRS
tb._pick_claims = lambda: CLAIMS
tb.season_clock.current_season = lambda: SEASON
got = tb.team_card("WAS")["description"].split("\n")
check("the stance and note, then best player first, then picks by year", got == [
    "Buying · shedding salary · wants SF, young players", "*call me*", "",
    "**Alex Sarr** · C 85 · $14M", "🔥 **CJ McCollum** · PG 82 · $9.4M", "\u3000*a big ask @everyone*",
    "**Jahmai Mashack** · SG · two-way", "**Nobody Known**", "**2027 1st**", "**2028 2nd (NYK)**"], got)
check("so off limits, a used pick and a dealt one never show", not re.search("Secret|2026|2029", "\n".join(got)))
check("a stance with nothing listed says both",
      tb.team_card("UTA")["description"] == "Selling · wants any position\n\nNothing listed.", tb.team_card("UTA"))
check("a team that has said nothing still answers", tb.team_card("ATL")["description"] == "Nothing listed.")
pick = lambda v: tb.handle_component({"data": {"custom_id": "tradeblock:East", "values": v}})["data"]  # noqa: E731
check("a pick from the dropdown is answered to that person alone, pinging nobody",
      pick(["WAS"])["embeds"] == [tb.team_card("WAS")] and pick(["WAS"])["flags"] == 64
      and pick(["WAS"])["allowed_mentions"] == {"parse": []})
check("a made-up team is refused", "embeds" not in pick(["XXX"]) and "embeds" not in pick([]))
STORE["ATL"] = {"players": [{"player": f"Some Longish Name{i}", "notes": "x" * 300} for i in range(60)], "picks": []}
check("a huge block still fits", len(tb.team_card("ATL")["description"]) <= 4096)
STORE["ATL"]["players"] *= 5
check("and one too big even without notes is cut at a line", tb.team_card("ATL")["description"].endswith("\n…"))
del STORE["ATL"]
from routers import discord_league  # noqa: E402
check("/team block gives the same card", discord_league.block_response("WAS")["data"]["embeds"] == [tb.team_card("WAS")])

print("\nthe lists")


def squad(team, *players):
    """Put (name, ovr) players on a roster, for a league bigger than three."""
    slugs = []
    for name, ovr in players:
        first, last = name.split(" ", 1)
        slug = f"{last}-{first}".lower()
        BIOS[slug] = {"name": f"{last}, {first}".upper(), "position": {"primary": "PF"}}
        OVRS[slug] = [{"date": "a", "ovr": ovr}]
        slugs.append(slug)
    (TMP / f"{team.lower()}-roster.csv").write_text("SLUG\n" + "\n".join(slugs) + "\n")


squad("LAC", ("Al One", 90), ("Al Two", 89), ("Al Three", 88))
squad("GSW", ("Bo One", 87), ("Bo Two", 86))
squad("OKC", ("Cy One", 84), ("Cy Two", 83))
L = lambda *names, **kw: {"players": [{"player": n, **kw} for n in names], "picks": []}  # noqa: E731
BIG = {"LAC": L("Al Three", "Al One", "Al Two", stance="shopping"), "GSW": L("Bo One", "Bo Two", stance="shopping"),
       "OKC": L("Cy One", "Cy Two", stance="shopping"), "WAS": L("Alex Sarr", "Gone Guy")}
got = section(BIG, "Being shopped")
check("best first, two a team, five in all", got == [
    "**Al One** · PF 90 · LAC", "**Al Two** · PF 89 · LAC", "**Bo One** · PF 87 · GSW", "**Bo Two** · PF 86 · GSW",
    "**Cy One** · PF 84 · OKC"], got)
check("listening is its own list, and a name on no roster isn't in it",
      section(BIG, "listening") == ["**Alex Sarr** · C 85 · WAS"], section(BIG, "listening"))
check("no line is long enough to wrap much", all(len(x.replace("*", "")) <= 45 for x in got))
got = message(BLOCK)["embeds"][0]["description"]
check("who is buying and selling", "**Buying:** WAS\n**Selling:** UTA" in got, got)
check("off limits never shows", "Secret" not in str(message(BLOCK)))
check("a league with nothing listed says so", message({})["embeds"][0]["description"] == "Nothing listed.")


print("\nplayers nobody has confirmed")
top = lambda **kw: section({"WAS": L("Alex Sarr", **kw)}, "listening") != []  # noqa: E731
check("two weeks to the day is in the list, a day more isn't", top(added_at="2026-12-15") and not top(added_at="2026-12-14"))
check("Still available keeps him in, until it lapses",
      top(added_at="2026-11-13", snoozed_until="2027-01-10") and not top(added_at="2026-11-13", snoozed_until="2026-12-28"))
check("so does a new stance or note", top(added_at="2026-11-13", stance_at="2026-12-20")
      and top(added_at="2026-11-13", changed_at="2026-12-28T10:00:00-05:00"))
STORE["WAS"] = L("Alex Sarr", added_at="2026-10-01")
check("his team's card still shows him", "Alex Sarr" in tb.team_card("WAS")["description"])
STORE["WAS"] = BLOCK["WAS"]
check("his place goes to the next best", section({"LAC": L("Al One", added_at="2026-10-01"), "OKC": L("Cy One")}, "listening")
      == ["**Cy One** · PF 84 · OKC"])

print("\nlatest changes")
squad("GSW", ("Bo One", 87), ("Bo Two", 86), ("Bo Three", 70))
NEW = {"GSW": L("Bo Three", "Bo Two", "Bo One", added_at="2026-12-28"),
       "LAC": {"players": [{"player": "Al One", "added_at": "2026-11-01", "changed_at": "2026-12-29T09:00:00-05:00"},
                           {"player": "Al Two", "added_at": "2026-11-01"}], "picks": []},
       "MIA": {"players": [], "picks": [], "motive": {"direction": "selling", "updated_at": "2026-12-25"}},
       "WAS": {"players": [], "picks": [{"year": 2028, "round": "2nd", "team": "NYK", "added_at": "2026-12-26"}]},
       "OKC": L("Cy One", added_at="2026-12-21")}
got = section(NEW, "Latest")
check("newest first: new names, an edit, a pick, a stance; over a week old is left out", got == [
    "**LAC:** updated One", "**GSW:** listed One, Two +1", "**WAS:** listed 2028 2nd (NYK)",
    "**MIA:** updated what they want"], got)
check("four teams at most", len(section({t: L("X", added_at="2026-12-28") for t in tb.VALID_TEAMS}, "Latest")) == 4)
check("nothing lately, no heading", section({"OKC": L("Cy One", added_at="2026-12-21")}, "Latest") == [])

print("\nthe buttons and dropdowns")
rows = message(BLOCK, logos={"UTA": "<:UTA:4>", "PHX": "<a:suns:8>"})["components"]
menus = [r["components"][0] for r in rows[:2]]
opts = {o["value"]: o for m in menus for o in m["options"]}
check("every team is in one of the two, under Discord's 25", set(opts) == tb.VALID_TEAMS and [len(m["options"]) for m in menus] == [15, 15])
check("each says what's behind it, counting only picks still held",
      opts["WAS"]["description"] == "6 listed · Buying" and opts["ATL"]["description"] == "Nothing listed", opts["WAS"])
check("with its logo where the server has one", opts["UTA"]["emoji"] == {"id": "4", "name": "UTA", "animated": False}
      and opts["PHX"]["emoji"]["animated"] and "emoji" not in opts["ATL"])
check("the links are last", [b["url"] for b in rows[2]["components"]] == ["https://nbn.today/trade/#desk", "https://nbn.today/trade/#market"])

print("\nwording")
check("salary is whole millions from $10M up",
      [tb._dollars(n) for n in (850_000, 4_849_000, 9_949_000, 9_960_000, 50_100_000)] == ["$850K", "$4.8M", "$9.9M", "$10M", "$50M"])
check("a note saved mid-sentence ends in …, a finished one doesn't",
      tb._clip("Has to be", 200) == "Has to be…" and tb._clip("Picks or solid pf", 200) == "Picks or solid pf")
check("a note too long is cut at a word", tb._clip("wants a starting center back", 20) == "wants a starting…", tb._clip("wants a starting center back", 20))

print("\nteam logos")
E = lambda name, id_="1", **kw: {"name": name, "id": id_, **kw}  # noqa: E731
got = tb.match_emojis([E("lakerstb", "1"), E("lakers", "2"), E("celtics_logo", "3"), E("UTA", "4"), E("wolvestb", "5"),
                       E("heat_check", "6"), E("knicks", "7", available=False), E("suns", "8", animated=True)])
check("the server's emojis are matched by team name", got.get("BOS") == "<:celtics_logo:3>" and got.get("UTA") == "<:UTA:4>", got)
check("the current logo wins over the throwback, which fills in alone",
      got["LAL"] == "<:lakers:2>" and got["MIN"] == "<:wolvestb:5>", got)
check("an emoji that only mentions a team is not its logo, nor is a locked one", "MIA" not in got and "NYK" not in got, got)
check("an animated one is tagged as such", got["PHX"] == "<a:suns:8>", got)
check("a listed player wears his team's",
      section({"WAS": L("Alex Sarr")}, "listening", logos={"WAS": "<:w:1>"}) == ["<:w:1> **Alex Sarr** · C 85 · WAS"])

print("\nfits Discord")
full = {t: {**L(*(f"Some Longish Name{i}" for i in range(45)), added_at="2026-12-29", notes="x" * 300),
            "motive": {"direction": "buying"}} for t in tb.VALID_TEAMS}
size = len(message(full, logos={t: f"<:{t}logo:{10**18}>" for t in full})["embeds"][0]["description"])
check("a league listing everyone is still a short message", size < 1500, size)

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
# What the two-message board left behind, up when this one first runs.
MESSAGES.update(e1={}, w1={})
tb._save_json(tb.BOARD_FILE, {"channel": "chan", "date": "2027-01-04", "stale": [],
                              "messages": {"East": {"id": "e1", "hash": "x"}, "West": {"id": "w1", "hash": "x"}}})

check("the first board waits for 11am too", tick() == [])
NOW[0] = datetime(2027, 1, 4, 11, 0, tzinfo=LEAGUE_TZ)
check("the first run posts one message and clears the old East and West", tick() == ["POST", "DELETE", "DELETE"]
      and [m["embeds"][0]["title"] for m in MESSAGES.values()] == ["Tradeblock"])
check("with the server's logo", "<:wizards:9> **Alex Sarr**" in list(MESSAGES.values())[0]["embeds"][0]["description"])
tick()
check("which is looked up once a day", CALLS == [], CALLS)
check("nothing changed, nothing sent", tick() == [])
STORE["WAS"]["players"].append({"player": "Cj Mccollum"})
check("a new listing edits it", tick() == ["PATCH"])
check("the edit is on the board", "CJ McCollum" in list(MESSAGES.values())[0]["embeds"][0]["description"])
OVRS["sarr-alex"].append({"date": "c", "ovr": 86})
check("so does a new rating", tick() == ["PATCH"])
NOW[0] = datetime(2027, 1, 5, 10, 59, tzinfo=LEAGUE_TZ)
check("the next day waits for 11am", tick() == [])
NOW[0] = datetime(2027, 1, 5, 11, 0, tzinfo=LEAGUE_TZ)
before = set(MESSAGES)
check("then a new board goes up before the old one comes down", tick() == ["POST", "DELETE"])
check("only the new one is left", len(MESSAGES) == 1 and not before & set(MESSAGES))
check("once a day", tick() == [])

MESSAGES.pop(list(MESSAGES)[0])
STORE["WAS"]["players"].pop()
tick()
check("a board someone deleted is replaced", len(MESSAGES) == 1, MESSAGES.keys())

NOW[0] = datetime(2027, 1, 6, 11, 0, tzinfo=LEAGUE_TZ)
before = set(MESSAGES)
ERR["POST"] = [0, ch.DiscordError(500)]
r = tick()
check("a post that fails leaves the old board up", isinstance(r, ch.DiscordError) and before <= set(MESSAGES))
ERR.clear()
tick()
check("the next try replaces it", len(MESSAGES) == 1 and not before & set(MESSAGES), MESSAGES.keys())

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
check("a delete that fails is tried again", len(MESSAGES) == 1, MESSAGES.keys())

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
