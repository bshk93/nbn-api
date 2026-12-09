"""The award race and the per-game league leaders, for drawn tweet charts.

A Python port of nbn-today's award-race.js (`players`, `qualifies`, `ladder`),
so a chart of the race shows the same ladder as /awards/race and the facts
@NBNLadder tweets (build/tweet_facts.js). tests/test_js_mirrors.py runs both
on the same rows; change the two together.

Reads the built player_seasons.csv and standings-history.csv on each call,
streaming only the asked-for season's rows: a chart is drawn a few times a
night, so nothing is cached.
"""
from __future__ import annotations

import csv
import math
from typing import Optional

from .constants import DERIVED_DIR

PLAYER_SEASONS_CSV = DERIVED_DIR / "players" / "player_seasons.csv"
STANDINGS_CSV = DERIVED_DIR / "standings" / "standings-history.csv"

AWARDS = ("MVP", "DPOY", "ROTY", "6MOY", "MIP")
AWARD_NAMES = {"MVP": "MVP", "DPOY": "DPOY", "ROTY": "Rookie of the Year",
               "6MOY": "Sixth Man", "MIP": "Most Improved"}
SUMS = ("G", "MIN", "PTS", "REB", "AST", "STL", "BLK", "GMSC")


def prev_season(s: str) -> str:
    a = int(s[:2]) - 1
    return f"{a:02d}-{a + 1:02d}"


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def season_rows(seasons: set) -> list[dict]:
    """player_seasons.csv rows for these seasons, plus a SEASON-only marker
    for every earlier season with games (ROTY needs to know who has played
    before, not what they did)."""
    out = []
    with PLAYER_SEASONS_CSV.open(newline="") as fh:
        for r in csv.DictReader(fh):
            s = r.get("SEASON") or ""
            if s in seasons:
                out.append(r)
            elif s and s < max(seasons) and _num(r.get("G")) > 0:
                out.append({"SEASON": s, "SLUG": r.get("SLUG"), "PLAYER": r.get("PLAYER"), "G": r.get("G")})
    return out


def win_pct() -> dict:
    """"season|TEAM" → win %, from W and L rounded as standings-history's PCT
    is (tweet_facts.js's pctOf)."""
    pct = {}
    with STANDINGS_CSV.open(newline="") as fh:
        for r in csv.DictReader(fh):
            w, l = _num(r.get("W")), _num(r.get("L"))
            g = w + l
            pct[f"{r.get('SEASON')}|{r.get('TEAM')}"] = round(1000 * w / g) / 1000 if g else _num(r.get("PCT"))
    return pct


def players(rows: list[dict], season: str, pct: dict) -> list[dict]:
    """award-race.js `players`: one line per player for a season."""
    out: dict = {}
    for r in rows:
        if r.get("SEASON") != season:
            continue
        k = r.get("SLUG") or r.get("PLAYER")
        g = _num(r.get("G"))
        p = out.get(k)
        if p is None:
            p = {"slug": r.get("SLUG"), "name": r.get("PLAYER"), "team": r.get("TEAM"), "teams": [],
                 "last": "", "draftYear": r.get("NBN_DFT_YR"), "winG": 0.0, **{f: 0.0 for f in SUMS}}
            out[k] = p
        for f in SUMS:
            p[f] += _num(r.get(f))
        tp = pct.get(f"{season}|{r.get('TEAM')}")
        p["winG"] += g * (0.5 if tp is None else tp)
        p["teams"].append(r.get("TEAM"))
        if (r.get("LAST_DATE") or "") >= p["last"]:
            p["last"], p["team"] = r.get("LAST_DATE") or "", r.get("TEAM")
    for p in out.values():
        p["gmscPg"] = p["GMSC"] / p["G"] if p["G"] else 0.0
        p["win"] = p["winG"] / p["G"] if p["G"] else 0.5
        p["mpg"] = p["MIN"] / p["G"] if p["G"] else 0.0
    return list(out.values())


def qualifies(lst: list[dict]) -> list[dict]:
    most = max([0.0] + [p["G"] for p in lst])
    return [p for p in lst if p["G"] > 0 and p["G"] >= most / 2]


def _score(key: str, p: dict) -> float:
    if key == "DPOY":
        if not p["MIN"]:
            return 0.0
        return ((p["STL"] + p["BLK"] + 0.15 * p["REB"]) / p["MIN"] * 36
                * math.sqrt(p["mpg"] / 36) * p["win"] ** 0.3)
    if key == "MVP":
        return p["gmscPg"] * math.sqrt(p["win"])
    if key == "MIP":
        return p["gmscPg"] - p["prevGmscPg"]
    return p["gmscPg"]


def ladder(key: str, rows: list[dict], season: str, pct: dict, starts: Optional[dict] = None) -> list[dict]:
    """award-race.js `ladder`: [{...player, score}] best first."""
    lst = qualifies(players(rows, season, pct))
    if key == "ROTY":
        played = [r for r in rows if (r.get("SEASON") or "") < season and _num(r.get("G")) > 0]
        if played:
            before = {r.get("SLUG") or r.get("PLAYER") for r in played}
            lst = [p for p in lst if (p["slug"] or p["name"]) not in before]
        else:
            yr = str(2000 + int(season[:2]))
            lst = [p for p in lst if str(p["draftYear"]) == yr]
    elif key == "MIP":
        prev = {p["slug"] or p["name"]: p for p in players(rows, prev_season(season), pct)}
        lst = [{**p, "prevGmscPg": prev[p["slug"] or p["name"]]["gmscPg"]} for p in lst
               if (q := prev.get(p["slug"] or p["name"])) and q["G"] >= 20]
    elif key == "6MOY":
        if not starts or not starts.get("team_games_known"):
            return []
        known_by = starts["team_games_known"]
        out = []
        for p in lst:
            known = min(p["G"], sum(known_by.get(t, 0) for t in p["teams"]))
            gs = ((starts.get("players") or {}).get(p["slug"]) or {}).get("gs", 0)
            if known > 0 and gs < known / 2:
                out.append({**p, "gs": gs, "known": known})
        lst = out
    scored = [{**p, "score": _score(key, p)} for p in lst]
    scored.sort(key=lambda p: -p["score"])
    return scored


def leaders(rows: list[dict], season: str, pct: dict, col: str) -> list[dict]:
    """tweet_facts.js `leaderBoard`: per-game leaders in `col` over the race's
    qualifiers (half the leader's games)."""
    totals: dict = {}
    for r in rows:
        if r.get("SEASON") == season:
            totals[r.get("SLUG")] = totals.get(r.get("SLUG"), 0.0) + _num(r.get(col))
    out = [{**p, "per": totals.get(p["slug"], 0.0) / p["G"]} for p in qualifies(players(rows, season, pct))]
    out.sort(key=lambda p: -p["per"])
    return out


def current(key: str, season: str) -> list[dict]:
    """Today's ladder for one award, read from the built files."""
    rows = season_rows({season, prev_season(season)})
    starts = None
    if key == "6MOY":
        from .game_starters import load, starts_by_player, _team_games_known
        entries = load(season)
        starts = {"players": starts_by_player(entries), "team_games_known": _team_games_known(entries)}
    return ladder(key, rows, season, win_pct(), starts)


def current_leaders(col: str, season: str) -> list[dict]:
    return leaders(season_rows({season}), season, win_pct(), col)
