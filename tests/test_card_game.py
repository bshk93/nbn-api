"""`routers/card_game.py` — the card game engine. Pins, on a made-up league:

  * the same seed plays the same game, and a game never ends tied
  * an average five scores about what the league scores, with about its shots
  * a lineup is five different players
  * a better five wins most of the time, and a worse one still wins some
  * rarity helps: an all-Gold five beats its own Base copy, but not every time
  * a better defence (DBPM) holds the same offence to fewer points
  * five players who never shoot are forced to, and shoot worse for it

    venv/bin/python -m tests.test_card_game
"""
from __future__ import annotations

import csv
import statistics
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import routers.card_game as cg  # noqa: E402

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def row(slug, team="AAA", scale=1.0, shoot=1.0, season="21-22"):
    """An 82-game, 30-minute season: about 16 points on league-average
    shooting. `scale` multiplies volume, `shoot` multiplies makes."""
    fga, tpa, fta = 13 * 82 * scale, 5 * 82 * scale, 4 * 82 * scale
    fgm, tpm, ftm = fga * 0.47 * shoot, tpa * 0.35 * shoot, fta * 0.78
    return {"PLAYER": slug.title(), "SLUG": slug, "SEASON": season, "TEAM": team, "G": 82,
            "MIN": 30 * 82, "PTS": round(2 * (fgm - tpm) + 3 * tpm + ftm), "FGM": round(fgm),
            "FGA": round(fga), "3PM": round(tpm), "3PA": round(tpa), "FTM": round(ftm),
            "FTA": round(fta), "OREB": 82, "REB": 82 * 5, "AST": 82 * 3, "STL": 82,
            "BLK": 41, "TOV": round(82 * 2 * scale), "PF": 82 * 2}


TMP = Path(tempfile.mkdtemp(prefix="nbn-card-game-test-"))
ROWS = [row(f"avg-{i}") for i in range(10)]
ROWS += [row(f"star-{i}", scale=1.5, shoot=1.12) for i in range(5)]
ROWS += [row(f"scrub-{i}", scale=0.9, shoot=0.88) for i in range(5)]
ROWS += [row(f"ghost-{i}", scale=0.15) for i in range(5)]
with (TMP / "player_seasons.csv").open("w", newline="") as f:
    w = csv.DictWriter(f, list(ROWS[0]))
    w.writeheader()
    w.writerows(ROWS)
with (TMP / "player-value.csv").open("w", newline="") as f:
    w = csv.DictWriter(f, ["SLUG", "SEASON", "TEAM", "TYPE", "DBPM"])
    w.writeheader()
    for i in range(5, 10):
        w.writerow({"SLUG": f"avg-{i}", "SEASON": "21-22", "TEAM": "AAA", "TYPE": "REG", "DBPM": 2.0})

S = cg.Seasons(TMP / "player_seasons.csv", TMP / "player-value.csv")
LG = S.league("21-22")


def five(prefix, tier="base", start=0):
    return [S.card("21-22", "AAA", f"{prefix}-{i}", tier) for i in range(start, start + 5)]


def series(a, b, n=300, seed=0):
    """(home win share, mean home score, mean away score) over n games."""
    games = [cg.play(a(), b(), LG, seed=seed + i) for i in range(n)]
    return (sum(g["winner"] == "home" for g in games) / n,
            statistics.mean(g["home"]["score"] for g in games),
            statistics.mean(g["away"]["score"] for g in games))


print("one game")
g1 = cg.play(five("avg"), five("star"), LG, seed=42, log=True)
g2 = cg.play(five("avg"), five("star"), LG, seed=42, log=True)
check("same seed, same game", g1 == g2)
check("the box adds up to the score",
      all(sum(p["PTS"] for p in g1[s]["players"]) == g1[s]["score"] for s in ("home", "away")))
check("quarters add up to the score",
      sum(q[0] for q in g1["quarters"]) == g1["home"]["score"] and sum(q[1] for q in g1["quarters"]) == g1["away"]["score"])
check("there is a play-by-play", len(g1["log"]) > 150)
check("never a tie", all(cg.play(five("avg"), five("avg", start=5), LG, seed=i)["home"]["score"]
                         != cg.play(five("avg"), five("avg", start=5), LG, seed=i)["away"]["score"] for i in range(200)))

print("lineups")
for name, lineup in [("four cards", five("avg")[:4]),
                     ("the same player twice", five("avg")[:4] + [S.card("21-22", "AAA", "avg-0", "gold")])]:
    try:
        cg.play(lineup, five("star"), LG)
        check(f"{name} is refused", False)
    except ValueError:
        check(f"{name} is refused", True)
try:
    S.card("21-22", "AAA", "avg-0", "platinum")
    check("an unknown tier is refused", False)
except ValueError:
    check("an unknown tier is refused", True)

print("calibration")
games = [cg.play(five("avg"), five("avg", start=5), LG, seed=1000 + i) for i in range(300)]
fga = statistics.mean(sum(p["FGA"] for p in g["home"]["players"]) for g in games)
real_fga = sum(r["FGA"] for r in ROWS[:5]) / 82 * 48 / 30
check(f"an average five takes about its real shots ({fga:.1f} vs {real_fga:.1f})", abs(fga - real_fga) / real_fga < 0.08)

print("who wins")
win, _, _ = series(lambda: five("star"), lambda: five("scrub"))
check(f"stars beat scrubs most of the time ({win:.0%})", 0.85 < win < 1.0)
win, _, _ = series(lambda: five("avg"), lambda: five("avg", start=0), seed=500)
check(f"a five against itself is a coin flip ({win:.0%})", 0.4 < win < 0.6)
win, _, _ = series(lambda: five("avg", "gold"), lambda: five("avg"), seed=2000)
check(f"all Gold beats its own Base five, not always ({win:.0%})", 0.58 < win < 0.85)
win_s, _, _ = series(lambda: five("avg", "silver"), lambda: five("avg"), seed=2000)
check(f"Silver helps less than Gold ({win_s:.0%})", 0.5 < win_s < win)

print("defence")
_, _, allowed_bad = series(lambda: five("avg"), lambda: five("star"), seed=3000)
_, _, allowed_good = series(lambda: five("avg", start=5), lambda: five("star"), seed=3000)
check(f"a +2 DBPM five allows fewer points ({allowed_good:.1f} vs {allowed_bad:.1f})", allowed_good < allowed_bad - 4)

print("fit")
ghosts = cg._Side(five("ghost"), LG)
stars = cg._Side(five("star"), LG)
check("five non-shooters shoot worse", ghosts.fit < 0)
check("five stars get a small lift, capped", 0 < stars.fit <= cg.USAGE_CAP)

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("CARD GAME TESTS PASS")
