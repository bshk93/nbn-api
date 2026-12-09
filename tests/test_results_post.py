"""The night's results post to #standings-and-stats (`routers/results_post.py`).

Pinned: the card's lines (top scorer, OT, records, series), each game posts
once, a refused post records nothing, and with no webhook the commit hook does
nothing at all. Discord, the box scores and the posted log are all stubbed;
writes only to a temp dir.

    venv/bin/python -m tests.test_results_post
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import routers.results_post as rp  # noqa: E402
import routers.boxscores as bs  # noqa: E402

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def pl(name, pts, reb=0, ast=0, stl=0, blk=0, mins=48):
    return {"player": name, "pts": pts, "reb": reb, "ast": ast, "stl": stl, "blk": blk, "min": mins}


def game(home, away, hs, as_, gtype="REG", mins=48):
    return {"home_team": home, "away_team": away, "home_score": hs, "away_score": as_,
            "gametype": gtype,
            "home_players": [pl("GREEN, JALEN", 28, reb=6, mins=mins)] + [pl("X, Y", 4, mins=mins)] * 4,
            "away_players": [pl("MCCOLLUM, CJ", 31, ast=9, stl=3, mins=mins)] + [pl("X, Z", 2, mins=mins)] * 4}


INDEX = [
    {"date": "2026-12-01", "home_team": "NYK", "away_team": "BOS", "home_score": 100, "away_score": 90, "gametype": "REG"},
    {"date": "2026-12-06", "home_team": "NYK", "away_team": "PHI", "home_score": 102, "away_score": 104, "gametype": "REG"},
    {"date": "2026-12-07", "home_team": "NYK", "away_team": "BOS", "home_score": 99, "away_score": 90, "gametype": "REG"},
    {"date": "2026-06-10", "home_team": "ORL", "away_team": "PHX", "home_score": 99, "away_score": 90, "gametype": "PLAYOFF"},
    {"date": "2026-06-12", "home_team": "PHX", "away_team": "ORL", "home_score": 99, "away_score": 90, "gametype": "PLAYOFF"},
    {"date": "2026-06-14", "home_team": "ORL", "away_team": "PHX", "home_score": 119, "away_score": 114, "gametype": "PLAYOFF"},
]
bs.get_boxscore_games = lambda season=None, team=None: INDEX

print("a card's lines")
f = rp._game_field(game("NYK", "PHI", 102, 104), "2026-12-06", "26-27", rp._records("26-27", "2026-12-06"))
check("winner first", f["name"] == "PHI 104 – NYK 102")
check("winner's top scorer first, display names", f["value"].startswith("CJ McCollum 31 pts, 9 ast, 3 stl · Jalen Green 28 pts, 6 reb"))
check("records count through the date, not after", "PHI 1-0 · NYK 1-1" in f["value"])
check("box score link is away-home", "game=PHI-NYK)" in f["value"])
ot = rp._game_field(game("NYK", "PHI", 110, 104, mins=53), "2026-12-06", "26-27", {})
check("overtime from minutes", ot["name"].endswith("(OT)"))
po = rp._game_field(game("ORL", "PHX", 119, 114, "PLAYOFF"), "2026-06-14", "25-26", {})
check("playoff series instead of records", "ORL leads series 2–1" in po["value"])

print("posting")
tmp = Path(tempfile.mkdtemp())
rp.POSTED_FILE = tmp / "posted.json"
rp.WEBHOOK = "https://discord.invalid/webhook"
night = [game("NYK", "PHI", 102, 104)]
bs.get_boxscores = lambda date, season=None: night
sent = []


class Resp:
    def __init__(self, ok): self.is_success, self.status_code, self.text = ok, 200 if ok else 500, ""


ok = True
rp.httpx.post = lambda url, json, timeout: (sent.append(json), Resp(ok))[1]

out = rp.post_results("2026-12-06", "26-27")
check("first call posts the game", out["posted"] == 1 and len(sent) == 1)
check("titled Results", sent[0]["embeds"][0]["title"].startswith("\U0001f3c0 Results"))
out = rp.post_results("2026-12-06", "26-27")
check("second call posts nothing", out["posted"] == 0 and len(sent) == 1)
night.append(game("BOS", "MIA", 90, 80))
out = rp.post_results("2026-12-06", "26-27")
check("a late game posts alone", out["posted"] == 1 and len(sent[-1]["embeds"][0]["fields"]) == 1)
check("titled More results", "More results" in sent[-1]["embeds"][0]["title"])
night.append(game("LAL", "GSW", 90, 80))
ok = False
try:
    rp.post_results("2026-12-06", "26-27")
    check("a refused post raises", False)
except RuntimeError:
    check("a refused post raises", True)
ok = True
out = rp.post_results("2026-12-06", "26-27")
check("and is retried next time", out["posted"] == 1)
out = rp.post_results("2026-12-06", "26-27", dry_run=True)
check("dry run with nothing new", out["posted"] == 0)

print("the commit hook")
rp.WEBHOOK = ""
called = []
rp._night_done = lambda *a: called.append(a) or True
rp.maybe_post_night("2026-12-06", "26-27", set())
check("no webhook: does nothing", not called)

if FAILS:
    print(f"\n{len(FAILS)} failed")
    sys.exit(1)
print("\nall ok")
