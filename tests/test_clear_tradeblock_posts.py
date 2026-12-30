"""Clearing the tradeblock channel's old posts (clear_tradeblock_posts.py), and
traded picks coming off a block: who gets listed, what gets deleted, and what
must never be. No Discord, no data directory.

    venv/bin/python -m tests.test_clear_tradeblock_posts
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import clear_tradeblock_posts as cp  # noqa: E402
import routers.players as pl  # noqa: E402
import routers.roster_picks as rp  # noqa: E402
import routers.tradeblock_board as tb  # noqa: E402
from routers.fo_channels import DiscordError  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}{(' — ' + str(extra)) if extra and not cond else ''}")
    if not cond:
        FAILS.append(name)


DAL = {"fox-deaaron": "De'Aaron Fox", "zubac-ivica": "Ivica Zubac", "green-javonte": "Javonte Green",
       "hardaway-tim": "Tim Hardaway", "lavine-zach": "Zach LaVine"}
WAS = {"sarr-alex": "Alex Sarr", "mccollum-cj": "CJ McCollum"}
ROSTERS = {"DAL": DAL, "WAS": WAS}
EVERYONE = [*DAL.values(), *WAS.values(), "Jalen Green"]


def read(text, roster=DAL):
    listed, no = cp.read_post(text, roster, EVERYONE)
    return {s: v["note"] for s, v in listed.items()}, no


print("reading a post")
got, _ = read("**Trade block**\nDeAaron Fox - PF or picks\n• ivica zubac (picks)\nTim Hardaway Jr. – free\nZach Lavine")
check("names in any case and punctuation, each with its own note",
      got == {"fox-deaaron": "PF or picks", "zubac-ivica": "picks", "hardaway-tim": "free", "lavine-zach": ""}, got)
check("several on a line carry no note", read("Fox, Zubac and LaVine are available")[0]
      == {"fox-deaaron": "", "zubac-ivica": "", "lavine-zach": ""}, read("Fox, Zubac and LaVine are available"))
check("another team's Green isn't this team's", read("Offering picks for Jalen Green")[0] == {})
check("a last name needs its capital", read("got the green light")[0] == {} and "green-javonte" in read("Green is out there")[0])
check("what he wants back doesn't make him unavailable", read("Fox - need a PF")[0] == {"fox-deaaron": "need a PF"})
got, no = read("Available:\nZubac\n\nUntouchable:\nFox\nLaVine\n\nHardaway")
check("a heading covers the lines under it, until a gap",
      set(got) == {"zubac-ivica", "hardaway-tim"} and no == {"fox-deaaron", "lavine-zach"}, (got, no))
check("crossed out or not for trade is not a listing",
      read("~~Fox~~\nI won't trade Zubac\nLaVine")[0] == {"lavine-zach": ""})

print("\nthe plan")
rp.log_write = lambda *a, **k: None


def msg(i, content="", who="Mav", uid="1", day="2026-12-20", **k):
    return {"id": str(i), "timestamp": f"{day}T00:00:00+00:00", "content": content, "type": 0,
            "author": {"id": uid, "username": who, "bot": k.pop("bot", False)}, **k}


BLOCKS = {t: rp._normalize_team_block(b) for t, b in {
    "DAL": {"players": [{"player": "Ivica Zubac"}], "off_limits": {"players": [{"player": "Zach LaVine"}]}},
    "WAS": {}}.items()}
MSGS = [msg(1, "Fox - old note", day="2026-10-01"), msg(2, "Fox - new note\nZubac\nLaVine\nAlex Sarr?"),
        msg(3, "Wizards block:\nCJ McCollum", who="Guest", uid="9"), msg(4, "Alex Sarr", who="Nobody", uid="8"),
        msg(5, bot=True, embeds=[{"title": "Tradeblock · East"}]), msg(6, bot=True, embeds=[{"title": "x"}]), msg(9, bot=True, embeds=[{"title": "Tradeblock"}]),
        msg(11, bot=True, embeds=[{"title": "📌 How the tradeblock works"}]),
        msg(10, bot=True, embeds=[{"title": "Joel Embiid is on the block"}]),
        msg(7, "rules", pinned=True), msg(8, bot=True, embeds=[{"title": "DAL block update"}])]
plan = cp.build_plan(MSGS, {"6"}, BLOCKS, ROSTERS, EVERYONE, {"1": {"DAL"}})
adds = {a["slug"]: a for a in plan["add"]}
check("the author's team, else the team the post names", set(adds) == {"fox-deaaron", "mccollum-cj"}, adds)
check("the newest post's note wins", adds["fox-deaaron"]["notes"] == "new note")
check("already listed, and off limits on the site, aren't added",
      [a["slug"] for a in plan["already"]] == ["zubac-ivica"] and [a["slug"] for a in plan["not_added"]] == ["lavine-zach"])
check("the live board and pins are kept, old bot posts aren't", sorted(plan["delete"]) == ["1", "2", "3", "4", "8"], plan["delete"])
check("a post with no team is reported in full", [p["id"] for p in plan["posts"] if not p["read"]] == ["4"])
plan2 = cp.build_plan(MSGS, {"6"}, BLOCKS, ROSTERS, EVERYONE, {"1": {"DAL"}, "Nobody": {"WAS"}}, since="2026-12-21")
check("--since adds nobody older but still deletes", plan2["add"] == [] and len(plan2["delete"]) == 5)
check("--author gives a post its team", "sarr-alex" in {a["slug"] for a in cp.build_plan(
    MSGS, {"6"}, BLOCKS, ROSTERS, EVERYONE, {"Nobody": {"WAS"}})["add"]})
cp.report(plan)

print("\nsaving to the site")
CLAIMS = {(2027, 1, "ORL"): {"MIL"}, (2027, 1, "DAL"): {"DAL"}}
tb._pick_claims = lambda: CLAIMS
STORE = {"DAL": BLOCKS["DAL"], "WAS": BLOCKS["WAS"], "MIL": {"players": [], "picks": [
    {"year": 2026, "round": "1st", "team": "ORL"}, {"year": 2027, "round": "1st", "team": "ORL"}]}}
SAVES = []
rp.load_trading_block = lambda: {t: rp._normalize_team_block(v) for t, v in STORE.items()}
rp.save_trading_block = lambda d: (STORE.update(d), SAVES.append(1))
added, dropped = cp.update_site(plan["add"], {**ROSTERS, "WAS": {}})
fox = STORE["DAL"]["players"][-1]
check("listed as Listening, with the note", (fox["player"], fox["stance"], fox["notes"]) == ("De'Aaron Fox", "listening", "new note"), fox)
check("someone who left since the plan is skipped", STORE["WAS"]["players"] == [] and len(added) == 1)
check("a used pick comes off, a held one stays",
      [t for t, _ in dropped] == ["MIL"] and [p["year"] for p in STORE["MIL"]["picks"]] == [2027], STORE["MIL"])
cp.update_site(plan["add"], {**ROSTERS, "WAS": {}})
check("a rerun changes nothing", len(SAVES) == 1 and len(STORE["DAL"]["players"]) == 2)

print("\ndeleting")
cp.board_ids = lambda: {"3"}
CALLS = []


def call(method, path):
    CALLS.append(path.rsplit("/", 1)[1])
    if CALLS[-1] == "4":
        raise DiscordError(404)


done = cp.delete_posts("chan", ["8", "4", "3", "10"], call, pause=0)
check("oldest first, never the live board, gone is fine", CALLS == ["4", "8", "10"] and done["deleted"] == 2 and done["gone"] == 1, (CALLS, done))

print("\na trade takes picks off the block")
pl.load_player_bios = lambda: {}
from routers import fo_hooks  # noqa: E402
fo_hooks.left_roster = lambda removals: None
STORE.clear()
STORE["DAL"] = {"players": [], "picks": [{"year": 2027, "round": "1st", "team": "Own"}, {"year": 2027, "round": "1st", "team": "from ORL"}],
                "off_limits": {"players": [], "picks": [{"year": 2030, "round": "1st", "team": "DAL"}]}}
STORE["MIL"] = {"players": [], "picks": [{"year": 2026, "round": "1st", "team": "ORL"}]}
pl._scrub_trading_block({}, {}, pick_teams=["DAL"])
check("a dealt pick comes off, off limits included; one still held stays",
      len(STORE["DAL"]["picks"]) == 1 and STORE["DAL"]["off_limits"]["picks"] == [], STORE["DAL"])
check("a team that traded no pick is left alone", len(STORE["MIL"]["picks"]) == 1)


def broken():
    raise RuntimeError("no store")


for claims in (broken, dict):
    tb._pick_claims = claims
    pl._scrub_trading_block({}, {}, pick_teams=["DAL"])
check("unreadable picks take nothing off and don't fail the trade", len(STORE["DAL"]["picks"]) == 1)

print(f"\n{'FAILED: ' + ', '.join(FAILS) if FAILS else 'all passed'}")
sys.exit(1 if FAILS else 0)
