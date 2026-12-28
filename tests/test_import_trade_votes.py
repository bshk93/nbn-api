"""The one-time import of emoji reactions as trade votes: which trade a post is,
which team a reaction means, who voted, and what a rerun may overwrite.
No Discord, no data directory.

    venv/bin/python -m tests.test_import_trade_votes
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import import_trade_votes as iv  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}{(' — ' + str(extra)) if extra and not cond else ''}")
    if not cond:
        FAILS.append(name)


POST = ("Trade 59:\nBOS receives: Kyrie Irving, Hansen Yang\n\nUTA receives: Dennis Schroder, "
        "SAS 2031 1st (top-10 protected)\n\nUTA releases: Jase Richardson, Kam Jones")
p = iv.parse_post(POST)
print("reading a post")
check("number, teams and assets", p["number"] == 59 and [s["team"] for s in p["sides"]] == ["BOS", "UTA"]
      and p["sides"][1]["receives"] == ["Dennis Schroder", "SAS 2031 1st (top-10 protected)"], p)
check("releases aren't something the team received", p["sides"][1]["releases"] == ["Jase Richardson", "Kam Jones"], p)
check("chatter isn't a trade", iv.parse_post("lmao BOS fleeced them") is None and iv.parse_post("") is None)


def trade(i, day, desc, teams=("BOS", "UTA")):
    return {"id": i, "type": "trade", "date": day, "description": desc, "details": {"teams": list(teams), "transfers": [
        {"from_team": "UTA", "to_team": "BOS", "assets": [{"type": "player", "slug": "irving-kyrie"}, {"type": "player", "slug": "yang-hansen"}]},
        {"from_team": "BOS", "to_team": "UTA", "assets": [{"type": "player", "slug": "schroder-dennis"}]}]}}


print("\nwhich trade it is")
T = [trade("now", "2026-12-27", "Trade 59"), trade("old", "2023-01-20", "Trade 59"), trade("other", "2026-12-26", "Trade 58")]
check("number, teams and date together", iv.match_trade(p, "2026-12-27", T)["id"] == "now")
check("the same number in another season is another trade", iv.match_trade(p, "2023-01-21", T)["id"] == "old")
check("nothing near that date is no match", iv.match_trade(p, "2025-05-01", T) is None)
check("a ledger row with no number matches on teams and a close date",
      iv.match_trade(p, "2026-06-20", [trade("bare", "2026-06-20", "")])["id"] == "bare")
check("two candidates is no match, not a guess",
      iv.match_trade(p, "2026-06-20", [trade("a", "2026-06-20", ""), trade("b", "2026-06-21", "")]) is None)

print("\nwhich team an emoji is")
for name, want in [("UTA", "UTA"), ("jazz", "UTA"), ("utah_jazz", "UTA"), ("bos_logo", "BOS"), ("UtahJazz", "UTA"),
                   ("celtics2", "BOS"), ("KEKW", None), ("jazz_celtics", None), ("heated", None),
                   *[(n + "tb", t) for n, t in [("wolves", "MIN"), ("pistons", "DET"), ("pelicans", "NOP"), ("hawks", "ATL"),
                     ("raptors", "TOR"), ("grizzlies", "MEM"), ("hornets", "CHA"), ("spurs", "SAS"), ("cavs", "CLE"),
                     ("rockets", "HOU"), ("magic", "ORL"), ("wizards", "WAS"), ("celtics", "BOS"), ("mavs", "DAL"),
                     ("sixers", "PHI"), ("warriors", "GSW"), ("kings", "SAC"), ("bucks", "MIL"), ("blazers", "POR"),
                     ("nets", "BKN"), ("clippers", "LAC"), ("pacers", "IND")]], ("spurms", "SAS")]:
    check(f"{name} -> {want}", iv.emoji_team(name) == want, iv.emoji_team(name))
check("an override wins", iv.emoji_team("greenguy", {"greenguy": "BOS"}) == "BOS")

print("\nwho voted")
votes, unlinked, torn = iv.tally({"BOS": {"1", "2", "9"}, "UTA": {"2", "8", "7"}}, {"1": "Ann", "2": "Bob", "7": "Cy"})
check("linked by name, others counted", votes == {"Ann": "BOS", "Cy": "UTA"} and unlinked == {"BOS": 1, "UTA": 1}, (votes, unlinked))
check("two teams is no vote", torn == 1 and "Bob" not in votes)
votes, unlinked, torn = iv.tally({"BOS": {"1"}, iv.EVEN: {"1", "2", "9"}}, {"1": "Ann", "2": "Bob"})
check("scales are a vote for Even, unless a team was picked too",
      votes == {"Bob": "even"} and unlinked == {"even": 1} and torn == 1, (votes, unlinked, torn))
from routers import trade_votes
check("Even is the same choice the buttons use", iv.EVEN == trade_votes.EVEN)
check("both forms of the scales count", all(e.startswith(iv.SCALES) for e in ("\u2696", "\u2696\ufe0f")))

print("\nwhat is stored")
names = {"irving-kyrie": "Kyrie Irving", "yang-hansen": "Hansen Yang", "schroder-dennis": "Dennis Schröder"}
sides = iv.build_sides(p, T[0], {}, {"irving-kyrie": [{"date": "2026-01-01", "ovr": 88}, {"date": "2027-01-01", "ovr": 80}]},
                       lambda s, b: names[s])
check("players are linked, with the rating of that day and the old team",
      sides[0]["receives"][0] == {"slug": "irving-kyrie", "name": "Kyrie Irving", "from": "UTA", "detail": "88 OVR"}, sides)
check("a different spelling still links when it's the only one left", sides[1]["receives"][0].get("slug") == "schroder-dennis", sides)
check("a pick keeps the post's words", sides[1]["receives"][1] == {"name": "SAS 2031 1st (top-10 protected)", "from": "BOS"}, sides)

print("\nrerunning")
rec = lambda v, **k: {"votes": v, "imported": True, **k}
R = {"choice": "BOS", "via": "reaction"}
out = iv.merge({"t": rec({"Ann": {"choice": "UTA", "via": "site"}, "Gone": R}), "card": {"votes": {"Z": R}}, "x": rec({})},
               {"t": rec({"Ann": R, "Bob": R}), "card": rec({"Ann": R}), "new": rec({"Ann": R})})
check("a real vote outranks a reaction, and a removed reaction goes",
      out["t"]["votes"] == {"Ann": {"choice": "UTA", "via": "site"}, "Bob": R}, out["t"])
check("a trade posted with buttons is left alone", out["card"] == {"votes": {"Z": R}})
check("the rest is kept or added", "x" in out and "new" in out)

print()
if FAILS:
    print(f"FAILED: {FAILS}")
    sys.exit(1)
print("ALL PASS")
