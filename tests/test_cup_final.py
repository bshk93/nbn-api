"""The NBA Cup final counts for nothing — no record, no stats.

As in the NBA (and in 2K's own standings), the final is played and box-scored
but left out of the regular-season record. Its rows stay in the season file
tagged `gametype=CUP`; every reader that adds games up skips them through
`pipeline.counts`, and the commit path tags them from the schedule note.

Pins: what `counts` treats as an exhibition; that the build loader and the API
game index both drop those rows; and that only the final (not a quarterfinal or
the "Semi Finals") is recognised from the schedule. Synthetic files only.

    venv/bin/python -m tests.test_cup_final
"""
from __future__ import annotations

import csv
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from routers import boxscores, game_highs as gh  # noqa: E402
from routers import schedule as sched  # noqa: E402
from stats_build import pipeline  # noqa: E402

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def row(team, opp, date, wl, gametype="REG"):
    return {"TEAM": team, "DATE": date, "OPP": opp, "PLAYER": f"{team} GUY", "M": "30",
            "P": "100" if wl == "W" else "90", "TEAM_PTS": "100" if wl == "W" else "90",
            "OPP_TEAM_PTS": "90" if wl == "W" else "100", "WL": wl, "gametype": gametype}


def test_counts():
    print("counts")
    check("REG counts", pipeline.counts({"gametype": "REG"}))
    check("PLAYOFF counts", pipeline.counts({"gametype": "PLAYOFF"}))
    check("a blank gametype counts (older files)", pipeline.counts({}))
    check("CUP does not", not pipeline.counts({"gametype": "CUP"}))
    check("case and spaces don't matter", not pipeline.counts({"gametype": " cup "}))


def test_loaders_drop_cup():
    print("loaders")
    rows = [row("MIA", "@BOS", "2026-12-04", "W"), row("BOS", "MIA", "2026-12-04", "L"),
            row("MIA", "OKC", "2026-12-11", "L", "CUP"), row("OKC", "@MIA", "2026-12-11", "W", "CUP")]
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "allstats-26-27.csv"
        with path.open("w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
        loaded = dict(pipeline.load_allstats(Path(d)))["26-27"]
        check("build loader keeps the counting game", len(loaded) == 2)
        check("build loader drops the final", all(r["DATE"] != "2026-12-11" for r in loaded))
        idx = list(gh.iter_games(Path(d)))
        check("API game index drops the final", [r["DATE"] for r in idx] == ["2026-12-04"] * 2)
        mia = [g for g in pipeline.team_games(pipeline.load_game_rows(Path(d), "26-27"))
               if g["TEAM"] == "MIA"]
        check("MIA has one game, a win, not 1-1", [g["WIN"] for g in mia] == [True])


def test_is_cup_final():
    print("schedule recognition")
    games = [
        {"date": "2026-12-04", "home_team": "BOS", "away_team": "MIA", "note": "NBN Cup Quarterfinals"},
        {"date": "2026-12-08", "home_team": "MIL", "away_team": "MIA", "note": "NBN Cup Semi Finals"},
        {"date": "2026-12-11", "home_team": "MIA", "away_team": "OKC", "note": "NBN Cup Finals"},
        {"date": "2026-11-13", "home_team": "MIA", "away_team": "CLE", "note": "NBA Cup"},
        {"date": "2026-12-12", "home_team": "MIA", "away_team": "OKC", "note": ""},
    ]
    real = sched._load
    sched._load = lambda season: {"season": season, "games": games}
    try:
        f = boxscores._is_cup_final
        check("the final", f("2026-12-11", "MIA", "OKC", "26-27"))
        check("either side home", f("2026-12-11", "OKC", "MIA", "26-27"))
        check("not the semifinal ('Semi Finals')", not f("2026-12-08", "MIL", "MIA", "26-27"))
        check("not the quarterfinal", not f("2026-12-04", "BOS", "MIA", "26-27"))
        check("not a group game", not f("2026-11-13", "MIA", "CLE", "26-27"))
        check("not the same teams on another night", not f("2026-12-12", "MIA", "OKC", "26-27"))
    finally:
        sched._load = real


if __name__ == "__main__":
    test_counts()
    test_loaders_drop_cup()
    test_is_cup_final()
    print(f"\n{'FAILED: ' + ', '.join(FAILS) if FAILS else 'all passed'}")
    sys.exit(1 if FAILS else 0)
