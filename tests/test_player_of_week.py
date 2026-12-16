"""Regression tests for routers/player_of_week.py — Players of the Week and Month.

What must keep being true:

  * weeks run Monday to Sunday, and October's games count toward November;
  * each conference gets its own winner, by the team a player played for last;
  * the win factor rewards a winning week but a 0-3 week doesn't zero anyone;
  * a week needs all but one of the most games anyone played in it;
  * a period of the open season is final only once it has ended and every
    scheduled game in it has a box score;
  * a player's wins list only final periods.

    venv/bin/python -m tests.test_player_of_week
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from routers import game_highs as gh  # noqa: E402
from routers import player_of_week as pow_  # noqa: E402

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def g(player, team, date, P=20, wl="W", season="26-27"):
    return {"PLAYER": player, "TEAM": team, "OPP": "XXX", "DATE": date, "SEASON": season,
            "gametype": "REG", "M": 36, "P": P, "R": 5, "A": 5, "S": 1, "B": 1, "TO": 2, "PF": 2,
            "FGM": P // 2, "FGA": P, "3PM": 1, "3PA": 3, "FTM": 0, "FTA": 0, "OR": 1, "DR": 4,
            "WL": wl, "TEAM_PTS": 110, "OPP_TEAM_PTS": 100}


# Week of Mon 2026-10-26: EAST STAR (BOS) 3 games at 30, 3-0; LOSER (NYK)
# 3 games at 34, 0-3; TWO (BOS) 1 game at 50 (not enough games);
# WEST JOK (DEN) 3 games at 25. Sat 10-31 is October, Sun 11-01 November.
GAMES = [
    *[g("STAR, A", "BOS", d, P=30) for d in ("2026-10-27", "2026-10-29", "2026-10-31")],
    *[g("LOSER, B", "NYK", d, P=34, wl="L") for d in ("2026-10-27", "2026-10-29", "2026-11-01")],
    g("TWO, C", "BOS", "2026-10-27", P=50),
    *[g("JOK, D", "DEN", d, P=25) for d in ("2026-10-26", "2026-10-28", "2026-11-01")],
    # Next week: TRADED plays two for DEN (West) then one for BOS (East).
    g("TRADED, E", "DEN", "2026-11-02", P=40),
    g("TRADED, E", "DEN", "2026-11-03", P=40),
    g("TRADED, E", "BOS", "2026-11-05", P=40),
    g("JOK, D", "DEN", "2026-11-04", P=10),
    g("JOK, D", "DEN", "2026-11-06", P=10),
]

index = gh.GameIndex(iter(GAMES))
closed = pow_.season_awards(index, "26-27", today="2027-06-01", open_season=False)
w1, w2 = closed["weeks"]

check("weeks start on Monday", w1["start"] == "2026-10-26" and w1["end"] == "2026-11-01")
check("week numbers count from 1", w1["week"] == 1 and w2["week"] == 2)
check("East winner is the 3-0 scorer, not the 0-3 one", w1["east"][0]["player"] == "STAR, A")
check("0-3 scorer still ranks", any(r["player"] == "LOSER, B" for r in w1["east"]))
check("one-game player doesn't qualify in a three-game week",
      w1["min_games"] == 2 and all(r["player"] != "TWO, C" for r in w1["east"]))
check("West winner", w1["west"][0]["player"] == "JOK, D")
check("conference follows the last team", w2["east"][0]["player"] == "TRADED, E"
      and all(r["player"] != "TRADED, E" for r in w2["west"]))
check("October folds into November", [m["month"] for m in closed["months"]] == ["2026-11"]
      and closed["months"][0]["label"] == "October–November")
check("record carried", w1["east"][0]["w"] == 3 and w1["east"][0]["l"] == 0)
check("smoothed win factor", abs(pow_.score(30, 3, 0) - 10 * (1 / 5) ** 0.5) < 1e-9)

# Open season: week 2 isn't over on 11-07; week 1 is over but a scheduled
# game on 10-30 has no box score.
played = {(r["DATE"], r["TEAM"]) for r in GAMES}
sched = [(r["DATE"], r["TEAM"]) for r in GAMES]
open_ = pow_.season_awards(index, "26-27", today="2026-11-07", open_season=True,
                           played=played, scheduled=sched + [("2026-10-30", "MIA")])
check("unplayed scheduled game holds its week open", not open_["weeks"][0]["final"])
check("running week is not final", not open_["weeks"][1]["final"])
open_ = pow_.season_awards(index, "26-27", today="2026-11-07", open_season=True,
                           played=played, scheduled=sched)
check("week final once ended and every game played", open_["weeks"][0]["final"])

seasons = {"26-27": open_}
wins = pow_.player_wins(seasons, "jok-d")
check("player wins list only final periods", [w["label"] for w in wins] == ["Week 1"])

msg = pow_.build_message("26-27", "week", w1)["embeds"][0]
check("post names both winners", "East:" in msg["description"] and "West:" in msg["description"])

if FAILS:
    print(f"\n{len(FAILS)} failed")
    sys.exit(1)
print("\nall passed")
