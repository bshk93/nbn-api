"""`stats_build/achievements.py` — player achievements.

What would make it lie is pinned, on made-up seasons written to a temp dir:

- **Regular season and playoffs never mix.** A 70-point playoff game is not
  Empty Calories; a regular-season streak doesn't run on into the playoffs; a
  playoff streak resets each postseason. A regular-season streak does carry
  across seasons.
- **A streak is earned once per run**, and its detail says how long it went.
- **Leaders and shares wait for the season to end** (its playoff file
  exists); thresholds that only go up are awarded the game they're crossed.
- **Hot Potato is four teams, not three. Carry Job needs 41 games.**
- **Closer goes to the clinching game's best Game Score on the winning side.**
- **Live data**: it runs, every KEY is in the catalog, and every SLUG is one
  `player_seasons.csv` knows.

    venv/bin/python -m tests.test_achievements
"""
from __future__ import annotations

import csv
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from routers.constants import DATA_DIR  # noqa: E402
from stats_build import achievements as a  # noqa: E402

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


COLS = ["TEAM", "DATE", "OPP", "PLAYER", "M", "P", "R", "OR", "DR", "A", "S", "B", "TO",
        "FGM", "FGA", "3PM", "3PA", "FTM", "FTA", "PF", "OPP_TEAM", "WL", "GAME", "ROUND"]


def line(player, team, day, opp="BBB", wl="W", rnd="", **stats):
    row = dict.fromkeys(COLS, "0")
    row.update({"TEAM": team, "DATE": day, "OPP": opp, "OPP_TEAM": opp, "PLAYER": player,
                "M": "30", "WL": wl, "ROUND": rnd, "GAME": ""})
    row.update({k: str(v) for k, v in stats.items()})
    return row


def write(d: Path, name: str, rows: list[dict]):
    with (d / name).open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=COLS)
        w.writeheader()
        w.writerows(rows)


def days(start: str, n: int) -> list[str]:
    d0 = date.fromisoformat(start)
    return [(d0 + timedelta(days=i)).isoformat() for i in range(n)]


def run(files: dict[str, list[dict]]) -> list[list]:
    with tempfile.TemporaryDirectory() as tmp:
        for name, rows in files.items():
            write(Path(tmp), name, rows)
        return a.achievements(Path(tmp))


def keys(rows, slug=None, kind=None):
    return [r[2] for r in rows if (slug is None or r[0] == slug) and (kind is None or r[4] == kind)]


print("catalog")
check("every key is unique", len(a.KEYS) == len(set(a.KEYS)))
check("every key the code awards is in the catalog",
      set(a.LEADERS) | set(a.SEASON_TOTALS) | set(a.CAREER) | set(a.STREAKS) | set(a.PO_STREAKS)
      <= set(a.KEYS))

print("regular season and playoffs never mix")
reg = [line("SCORER, ONE", "AAA", "2021-01-01", P=70, FGM=25, FGA=40)]
po = [line("SCORER, ONE", "AAA", "2021-05-01", rnd="1", P=70, FGM=25, FGA=40)]
rows = run({"allstats-20-21.csv": reg, "allstats-playoffs-21.csv": po})
check("70 in the regular season is Empty Calories", keys(rows, kind="REG").count("pts_70") == 1)
check("70 in the playoffs is Playoff 50, not Empty Calories",
      keys(rows, kind="PLAYOFF") == ["po_50"])

print("streaks")
s1 = [line("HOT, HAND", "AAA", d, P=20) for d in days("2021-01-01", 12)]
s2 = [line("HOT, HAND", "AAA", d, P=22) for d in days("2021-11-01", 10)]
rows = run({"allstats-20-21.csv": s1, "allstats-21-22.csv": s2})
got = [r for r in rows if r[2] == "streak_20"]
check("a regular-season run carries across seasons (12 + 10 = 22 straight)", len(got) == 1)
check("earned the game it reached 20, in the second season",
      got and got[0][3] == "21-22" and got[0][6] == days("2021-11-01", 10)[7])
check("detail says how long it finally went", got and got[0][7] == "22 straight 20-point games")

broken = s1[:10] + [line("HOT, HAND", "AAA", "2021-02-01", P=5)] + \
    [line("HOT, HAND", "AAA", d, P=20) for d in days("2021-02-02", 10)]
check("a game under the bar breaks the run", keys(run({"allstats-20-21.csv": broken})).count("streak_20") == 0)

reg = [line("HOT, HAND", "AAA", d, P=30) for d in days("2021-01-01", 19)]
po = [line("HOT, HAND", "AAA", d, rnd="1", P=30) for d in days("2021-05-01", 3)]
rows = run({"allstats-20-21.csv": reg, "allstats-playoffs-21.csv": po})
check("19 regular-season games + playoff games don't make a 20-game streak",
      "streak_20" not in keys(rows))

po1 = [line("HOT, HAND", "AAA", d, rnd="1", P=30) for d in days("2021-05-01", 3)]
po2 = [line("HOT, HAND", "AAA", d, rnd="1", P=30) for d in days("2022-05-01", 3)]
reg2 = [line("HOT, HAND", "AAA", "2021-12-01", P=5)]
rows = run({"allstats-20-21.csv": reg[:1], "allstats-playoffs-21.csv": po1,
            "allstats-21-22.csv": reg2, "allstats-playoffs-22.csv": po2})
check("a playoff streak resets each postseason (3 + 3 is not 5 straight)",
      "po_streak_25" not in keys(rows))
po5 = [line("HOT, HAND", "AAA", d, rnd="1", P=30) for d in days("2021-05-01", 6)]
rows = run({"allstats-20-21.csv": reg[:1], "allstats-playoffs-21.csv": po5})
check("5 straight in one postseason is a Playoff Takeover, once", keys(rows).count("po_streak_25") == 1)

print("leaders wait, thresholds don't")
big = [line("BIG, VOLUME", "AAA", d, P=50, M=48) for d in days("2021-01-01", 41)]
rows = run({"allstats-20-21.csv": big})
check("no league leader while the season has no playoff file", "lead_pts" not in keys(rows))
check("2K Club is awarded the game he crossed 2,000",
      [r[6] for r in rows if r[2] == "pts_2000"] == [days("2021-01-01", 41)[39]])
iron = [line("IRON, MAN", "AAA", d, M=48) for d in days("2021-01-01", 70)]
check("Iron Man is awarded the game he reached 3,000 minutes (63rd at 48 a game)",
      [r[6] for r in run({"allstats-20-21.csv": iron}) if r[2] == "iron_man"] == [days("2021-01-01", 70)[62]])
rows = run({"allstats-20-21.csv": big, "allstats-playoffs-21.csv": []})
check("league leader once the playoff file exists", "lead_pts" in keys(rows))

print("Hot Potato and Carry Job")
trav = [line("BAG, PACKED", t, d) for t, d in zip(["AAA", "CCC", "DDD"], days("2021-01-01", 3))]
check("three teams is not Hot Potato", "hot_potato" not in keys(run({"allstats-20-21.csv": trav})))
trav.append(line("BAG, PACKED", "EEE", "2021-01-04"))
check("four teams is", "hot_potato" in keys(run({"allstats-20-21.csv": trav})))

def carry(n):
    rows = []
    for d in days("2021-01-01", n):
        rows += [line("STAR, ONE", "AAA", d, P=30), line("HELP, ER", "AAA", d, P=70)]
    return rows
check("30% of team points over 40 games is not a Carry Job",
      "carry_job" not in keys(run({"allstats-20-21.csv": carry(40), "allstats-playoffs-21.csv": []}), "star-one"))
check("over 41 games it is",
      "carry_job" in keys(run({"allstats-20-21.csv": carry(41), "allstats-playoffs-21.csv": []}), "star-one"))

print("Closer")
po = []
for i, d in enumerate(days("2021-05-01", 4)):
    po += [line("GOOD, ONE", "AAA", d, rnd="1", P=10 + i, FGM=4, FGA=8),
           line("BETTER, ONE", "AAA", d, rnd="1", P=20 if i == 3 else 1, FGM=8, FGA=10),
           line("OTHER, SIDE", "BBB", d, opp="AAA", wl="L", rnd="1", P=40, FGM=15, FGA=20)]
rows = run({"allstats-20-21.csv": [], "allstats-playoffs-21.csv": po})
closers = [r for r in rows if r[2] == "closer"]
check("the fourth win's best Game Score on the winners is the Closer",
      [(r[0], r[6]) for r in closers] == [("better-one", "2021-05-04")])

# The real box scores: only where they exist (the box). In CI or on a laptop
# the fixtures above still run, and this section says it was skipped.
if (DATA_DIR / "player-bios.json").exists():
    print("live data")
    live = a.achievements(DATA_DIR)
    check(f"runs ({len(live)} awards)", len(live) > 100)
    check("every KEY is in the catalog", {r[2] for r in live} <= set(a.KEYS))
    seasons_csv = DATA_DIR / "derived" / "players" / "player_seasons.csv"
    known = {r["SLUG"] for r in csv.DictReader(seasons_csv.open())} if seasons_csv.exists() else set()
    missing = {r[0] for r in live} - known
    check(f"every SLUG is in player_seasons.csv ({len(missing)} missing)", known and not missing)
else:
    print(f"live data: SKIPPED (no data dir at {DATA_DIR})")

if FAILS:
    print(f"\n{len(FAILS)} FAILED")
    sys.exit(1)
print("\nall checks passed")
