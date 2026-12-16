"""Players of the Week and Month — `GET /api/player-of-week`, behind /awards/weekly.

One East and one West winner for every Monday-to-Sunday week of the regular
season, and for every month, picked by a formula (not a vote) from the box
scores. The weeks follow the game dates, which run on the real calendar.

The formula, for a player's games in the period:

    score = Game Score per game × √((W + 1) / (G + 2))

W and G are his team's wins and games in the games he played. The win factor
is smoothed (+1/+2) so a 0-3 week doesn't zero a 40-point scorer, and a 3-0
week doesn't triple anyone. To qualify he must play at least `max(1, top - 1)`
games of a week, or 60% of a month's, where `top` is the most games any player
played in it. His conference is the one of the team he played for last in the
period.

Months follow the NBA's: October's games count toward November's award, and
April gets its own. A period is final once it has ended in league time and
every scheduled game dated in it has a box score (or its season is over); a
period still running is returned with `final: false`, its leaders so far.

Nothing is read here: it is all derived from the single-game highs index
(`game_highs.get_index`), which already holds every game, and recomputed when
that index is rebuilt (every box score commit). The answer is ~1,000 small
rows for all seasons.

`post_weekly` posts each newly final week and month to #leaguetalk once; the
daily 11:00 timer (`post_tonight.py`) calls it.

    venv/bin/python -m tests.test_player_of_week
"""
from __future__ import annotations

import csv
import math
import threading
from collections import defaultdict
from datetime import date, timedelta
from typing import Optional

from fastapi import APIRouter, HTTPException, Query

from . import game_highs as gh
from .constants import DATA_DIR
from .league_time import league_today_str
from .names import player_name
from .playoff_odds import EAST
from .storage import _load_json

router = APIRouter()

POSTED_FILE = DATA_DIR / "player-of-week-posted.json"
SITE = "https://nbn.today"
TOP = 3                 # leaders kept per conference per period
MONTH_SHARE = 0.6

FORMULA = ("Game Score per game × √((W + 1) / (G + 2)), W and G being his team's "
           "record in the games he played. A week needs all but one of the most "
           "games anyone played that week; a month needs 60% of them.")

MONTHS = ("", "January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December")


def _monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def _month_key(d: date) -> str:
    """The award month a game counts toward: October folds into November."""
    if d.month == 10:
        return f"{d.year}-11"
    return f"{d.year}-{d.month:02d}"


def _month_label(key: str) -> str:
    m = int(key[5:])
    return "October–November" if m == 11 else MONTHS[m]


def _month_end(key: str) -> date:
    y, m = int(key[:4]), int(key[5:])
    first_next = date(y + (m == 12), 1 if m == 12 else m + 1, 1)
    return first_next - timedelta(days=1)


def conference(team: str) -> str:
    return "east" if team in EAST else "west"


def score(gmsc_total: float, g: int, w: int) -> float:
    return (gmsc_total / g) * math.sqrt((w + 1) / (g + 2)) if g else 0.0


def _leaders(players: dict, min_games: int) -> dict:
    """The top TOP per conference among players with `min_games` or more."""
    out = {"east": [], "west": []}
    for p in players.values():
        if p["g"] < min_games:
            continue
        g = p["g"]
        out[conference(p["team"])].append({
            "slug": p["slug"], "player": p["player"], "team": p["team"],
            "g": g, "w": p["w"], "l": g - p["w"],
            "pts": round(p["P"] / g, 1), "reb": round(p["R"] / g, 1), "ast": round(p["A"] / g, 1),
            "stl": round(p["S"] / g, 1), "blk": round(p["B"] / g, 1),
            "fg_pct": round(p["FGM"] / p["FGA"], 3) if p["FGA"] else None,
            "gmsc": round(p["gmsc"] / g, 1),
            "score": round(score(p["gmsc"], g, p["w"]), 2),
        })
    for conf in out:
        out[conf].sort(key=lambda r: (-r["score"], -r["gmsc"], r["player"]))
        out[conf] = out[conf][:TOP]
    return out


def season_awards(index, season: str, *, today: str, open_season: bool,
                  played: Optional[set] = None, scheduled: Optional[list] = None) -> dict:
    """Every week and month of one regular season.

    `open_season` is whether the season can still gain games (the current one
    before its playoffs). `scheduled` is its schedule's (date, home) pairs and
    `played` the (date, team) pairs with a box score; a period of an open
    season is final once `today` is past its end and every scheduled game
    dated in it has been played.
    """
    st, m, c = index.strings.values, index.meta, index.cols
    sid = index.strings.ids.get(season)
    if sid is None:
        return {"season": season, "weeks": [], "months": []}
    gmsc = index.values["GMSC"]
    # period key -> slug -> running totals, kept in date order so `team` ends
    # as the last team he played for in the period.
    weeks: dict = defaultdict(dict)
    months: dict = defaultdict(dict)
    rows = [i for i in range(index.n) if m["season"][i] == sid and not index.playoff[i]]
    rows.sort(key=lambda i: st[m["date"][i]])
    for i in rows:
        d = date.fromisoformat(st[m["date"][i]])
        slug = st[m["slug"][i]]
        win = st[m["wl"][i]] == "W"
        for bucket, key in ((weeks, _monday(d).isoformat()), (months, _month_key(d))):
            p = bucket[key].get(slug)
            if p is None:
                p = bucket[key][slug] = {"slug": slug, "player": st[m["player"][i]], "g": 0, "w": 0,
                                         "gmsc": 0.0, "P": 0, "R": 0, "A": 0, "S": 0, "B": 0,
                                         "FGM": 0, "FGA": 0}
            p["team"] = st[m["team"][i]]
            p["g"] += 1
            p["w"] += win
            p["gmsc"] += gmsc[i]
            for k in ("P", "R", "A", "S", "B", "FGM", "FGA"):
                p[k] += c[k][i]

    def final(end: date) -> bool:
        if not open_season:
            return True
        if today <= end.isoformat():
            return False
        e = end.isoformat()
        return all((d, h) in played for d, h in (scheduled or []) if d <= e)

    out_weeks = []
    for n, key in enumerate(sorted(weeks), 1):
        start = date.fromisoformat(key)
        end = start + timedelta(days=6)
        players = weeks[key]
        top = max(p["g"] for p in players.values())
        out_weeks.append({"week": n, "start": key, "end": end.isoformat(), "final": final(end),
                          "min_games": max(1, top - 1), **_leaders(players, max(1, top - 1))})
    out_months = []
    for key in sorted(months):
        players = months[key]
        top = max(p["g"] for p in players.values())
        need = max(1, math.ceil(top * MONTH_SHARE))
        end = _month_end(key)
        out_months.append({"month": key, "label": _month_label(key), "end": end.isoformat(),
                           "final": final(end), "min_games": need, **_leaders(players, need)})
    return {"season": season, "weeks": out_weeks, "months": out_months}


# ── Loading and caching ──────────────────────────────────────────────────────

_lock = threading.Lock()
_cache: dict = {"key": None, "seasons": {}}


def _schedule_pairs(season: str) -> list:
    games = _load_json(DATA_DIR / f"schedule-{season}.json", {}).get("games", [])
    return [(g.get("date", ""), g.get("home_team", "")) for g in games]


def _played_pairs(season: str) -> set:
    """(date, team) for every regular-season box score line, from the raw
    file itself: the index leaves out the Cup final (`counts`), which is still
    a scheduled game, so reading played games off the index would hold its
    week open forever."""
    out = set()
    for s, playoffs, path in gh.iter_raw_files(DATA_DIR):
        if s == season and not playoffs:
            with path.open(newline="", encoding="utf-8") as fh:
                for r in csv.DictReader(fh):
                    out.add(((r.get("DATE") or "").strip(), (r.get("TEAM") or "").strip()))
    return out


def all_seasons() -> dict:
    """season -> season_awards, for every season in the index."""
    index, index_key = gh.get_index()
    today = league_today_str()
    key = (index_key, today)
    with _lock:
        if _cache["key"] == key:
            return _cache["seasons"]
        current = index.seasons[-1] if index.seasons else ""
        st = index.strings.values
        has_po = {st[index.meta["season"][i]] for i in range(index.n) if index.playoff[i]}
        out = {}
        for season in index.seasons:
            open_season = season == current and season not in has_po
            kw = {}
            if open_season:
                kw = {"played": _played_pairs(season), "scheduled": _schedule_pairs(season)}
            out[season] = season_awards(index, season, today=today, open_season=open_season, **kw)
        _cache["key"], _cache["seasons"] = key, out
        return out


def player_wins(seasons: dict, slug: str) -> list:
    """Every final week and month a player won, oldest first."""
    out = []
    for season, s in seasons.items():
        for kind, periods in (("week", s["weeks"]), ("month", s["months"])):
            for p in periods:
                if not p["final"]:
                    continue
                for conf in ("east", "west"):
                    if p[conf] and p[conf][0]["slug"] == slug:
                        out.append({"kind": kind, "season": season, "conf": conf,
                                    "label": f"Week {p['week']}" if kind == "week" else p["label"],
                                    "start": p.get("start"), "end": p["end"],
                                    "team": p[conf][0]["team"]})
    return out


@router.get("/api/player-of-week")
def get_player_of_week(season: str = Query(default=""), slug: str = Query(default="")):
    """`?season=` one season's weeks and months (default the latest);
    `?slug=` every award one player has won."""
    seasons = all_seasons()
    if slug:
        return {"slug": slug, "wins": player_wins(seasons, slug)}
    if not seasons:
        return {"season": season, "seasons": [], "weeks": [], "months": [], "formula": FORMULA}
    season = season or max(seasons)
    if season not in seasons:
        raise HTTPException(status_code=404, detail=f"no games for season {season!r}")
    return {**seasons[season], "seasons": sorted(seasons), "formula": FORMULA}


# ── The #leaguetalk post ─────────────────────────────────────────────────────

def _fmt_day(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{MONTHS[d.month][:3]} {d.day}"


def _line(conf: str, r: dict) -> str:
    return (f"**{'East' if conf == 'east' else 'West'}:** {player_name(r['player'])} ({r['team']}), "
            f"{r['pts']} pts, {r['reb']} reb, {r['ast']} ast, {r['w']}-{r['l']}")


def build_message(season: str, kind: str, period: dict) -> dict:
    if kind == "week":
        title = (f"Players of the Week: Week {period['week']} "
                 f"({_fmt_day(period['start'])} to {_fmt_day(period['end'])})")
    else:
        title = f"Players of the Month: {period['label']}"
    lines = [_line(conf, period[conf][0]) for conf in ("east", "west") if period[conf]]
    return {"embeds": [{"title": title, "description": "\n".join(lines),
                        "url": f"{SITE}/awards/weekly/?season={season}",
                        "color": 0xF5B301}]}


def due_posts(seasons: dict, posted: dict) -> list:
    """(season, kind, period) for each final period of the latest season not
    yet posted. A period that ended more than eight days ago is skipped, so a
    first run (or a long outage) never floods the channel with old awards."""
    if not seasons:
        return []
    season = max(seasons)
    cutoff = (date.fromisoformat(league_today_str()) - timedelta(days=8)).isoformat()
    out = []
    for kind, periods in (("week", seasons[season]["weeks"]), ("month", seasons[season]["months"])):
        for p in periods:
            pid = f"{season}|{kind}|{p.get('start') or p['month']}"
            if p["final"] and pid not in posted and p["end"] >= cutoff and (p["east"] or p["west"]):
                out.append((pid, season, kind, p))
    return out


def post_weekly(*, dry_run: bool = False) -> list:
    from datetime import datetime, timezone
    from . import discord_transport as transport
    from .storage import _save_json
    from .stream_notify import DISCORD_LEAGUETALK_CHANNEL as channel

    posted = _load_json(POSTED_FILE, {})
    done = []
    for pid, season, kind, period in due_posts(all_seasons(), posted):
        payload = build_message(season, kind, period)
        if dry_run:
            done.append({"id": pid, "posted": False, "reason": "dry run", "payload": payload})
            continue
        if not transport.configured(channel):
            done.append({"id": pid, "posted": False, "reason": "DISCORD_LEAGUETALK_CHANNEL or bot token unset"})
            break
        if not transport.send(channel, payload, max_burst=4, burst_window=3600) or not transport.flush(60):
            done.append({"id": pid, "posted": False, "reason": "refused by the transport"})
            break
        posted[pid] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        _save_json(POSTED_FILE, dict(sorted(posted.items())[-300:]))
        done.append({"id": pid, "posted": True})
    return done
