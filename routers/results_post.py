"""The night's game results, posted to #standings-and-stats.

One Discord message per night, not one per game: each game is a field with
the score, each side's top scorer, and the records (or the series, in the
playoffs). It goes through the same webhook as the standings post
(`DISCORD_STANDINGS_WEBHOOK`, "NBN.Today STATS").

Two ways in:

- **On its own**, from the box score commit path: once every game the
  schedule has on that date has a box score, the night posts. A playoff date
  isn't on the schedule, so it posts once nothing is left in the upload queue
  for it.
- **By hand**, `POST /api/discord/post-results?date=` (`stats` or
  `rosters`), for a night whose last game never came in. The stats-night
  skill calls it at the end as a backstop; a repeat call posts nothing.

Each game posts once. `discord-results-posted.json` records what went out,
per date, and only after Discord accepted it; a later call posts just the
games added since ("More results"). With no webhook set (tests, dev) nothing
posts and nothing is written.
"""
from __future__ import annotations

import os
import threading
from datetime import date as _date, datetime, timezone

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query

from .auth import require_any_role
from .constants import DATA_DIR, PENDING_BOXSCORES_DIR, logger
from .names import player_name
from .storage import _current_league_year, _load_json, _save_json, log_write

router = APIRouter()

WEBHOOK = os.environ.get("DISCORD_STANDINGS_WEBHOOK", "")
POSTED_FILE = DATA_DIR / "discord-results-posted.json"
KEEP_DATES = 60          # the posted log keeps this many recent dates
SITE = "https://nbn.today"

# Commits land one game at a time; two finishing together must not both post.
_lock = threading.Lock()


def _game_key(g: dict) -> str:
    return f"{g['away_team']}-{g['home_team']}"


def _records(season: str, through: str) -> dict[str, list[int]]:
    """Regular-season [W, L] per team, counting games on or before `through`."""
    from .boxscores import get_boxscore_games
    rec: dict[str, list[int]] = {}
    for g in get_boxscore_games(season=season, team=None):
        if g["gametype"] != "REG" or g["date"] > through:
            continue
        home_won = g["home_score"] > g["away_score"]
        for team, won in ((g["home_team"], home_won), (g["away_team"], not home_won)):
            r = rec.setdefault(team, [0, 0])
            r[0 if won else 1] += 1
    return rec


def _series(season: str, through: str, a: str, b: str) -> dict[str, int]:
    """Playoff wins between two teams, counting games on or before `through`."""
    from .boxscores import get_boxscore_games
    wins = {a: 0, b: 0}
    for g in get_boxscore_games(season=season, team=None):
        if g["gametype"] != "PLAYOFF" or g["date"] > through:
            continue
        if {g["home_team"], g["away_team"]} != {a, b}:
            continue
        winner = g["home_team"] if g["home_score"] > g["away_score"] else g["away_team"]
        wins[winner] += 1
    return wins


def _top_line(players: list[dict]) -> str:
    """'Jalen Green 28 pts, 6 reb': the side's top scorer, with any other
    number worth saying."""
    if not players:
        return ""
    p = max(players, key=lambda p: (p["pts"], p["reb"] + p["ast"]))
    bits = [f"{p['pts']} pts"]
    for key, label, floor in (("reb", "reb", 5), ("ast", "ast", 5),
                              ("stl", "stl", 3), ("blk", "blk", 3)):
        if p[key] >= floor:
            bits.append(f"{p[key]} {label}")
    return f"{player_name(p['player'])} {', '.join(bits)}"


def _ot_label(g: dict) -> str:
    """'OT' / '2OT' from summed minutes: 240 is regulation, 25 per overtime."""
    from .boxscores import _ot_periods
    mins = max(sum(p["min"] for p in g.get(f"{s}_players", [])) for s in ("home", "away"))
    n = _ot_periods(mins)
    return "" if n == 0 else ("OT" if n == 1 else f"{n}OT")


def _game_field(g: dict, date: str, season: str, records: dict) -> dict:
    home, away = g["home_team"], g["away_team"]
    hs, as_ = g["home_score"] or 0, g["away_score"] or 0
    w, l = (home, away) if hs > as_ else (away, home)
    ws, ls = max(hs, as_), min(hs, as_)
    name = f"{w} {ws} – {l} {ls}"
    ot = _ot_label(g)
    if ot:
        name += f" ({ot})"

    lines = [" · ".join(x for x in (_top_line(g[f"{s}_players"])
                                    for s in (("home", "away") if w == home else ("away", "home"))) if x)]
    if g["gametype"] == "PLAYOFF":
        s = _series(season, date, w, l)
        if s[w] == s[l]:
            lines.append(f"Series tied {s[w]}–{s[l]}")
        else:
            lead = w if s[w] > s[l] else l
            n, m = max(s.values()), min(s.values())
            lines.append(f"{lead} {'wins' if n == 4 else 'leads'} series {n}–{m}")
    else:
        lines.append(" · ".join(f"{t} {records.get(t, [0, 0])[0]}-{records.get(t, [0, 0])[1]}"
                                for t in (w, l)))
    url = f"{SITE}/boxscores/?date={date}&game={away}-{home}"
    lines[-1] += f" · [Box score]({url})"
    return {"name": name, "value": "\n".join(x for x in lines if x)[:1024], "inline": False}


def _nice_date(date: str) -> str:
    d = _date.fromisoformat(date)
    return f"{d.strftime('%a')}, {d.strftime('%b')} {d.day}"


def build_payload(date: str, season: str, games: list[dict], more: bool) -> dict:
    """The webhook body for `games` (from `GET /api/boxscores`) on `date`."""
    records = _records(season, date)
    games = sorted(games, key=lambda g: (g["gametype"] != "PLAYOFF", _game_key(g)))
    title = f"\U0001f3c0 {'More results' if more else 'Results'} — {_nice_date(date)}"
    return {
        "embeds": [{
            "title": title,
            "url": f"{SITE}/boxscores/?date={date}",
            "color": 0x3b82f6,
            "fields": [_game_field(g, date, season, records) for g in games][:25],
            "footer": {"text": "Nothing But Net · nbn.today/boxscores"},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }],
    }


def post_results(date: str, season: str, dry_run: bool = False) -> dict:
    """Post `date`'s games that haven't gone out yet. Returns what it did.
    Raises RuntimeError when Discord refuses (nothing is recorded then)."""
    from .boxscores import get_boxscores
    with _lock:
        posted = _load_json(POSTED_FILE, {})
        done = set(posted.get(date, []))
        games = [g for g in get_boxscores(date=date, season=season)
                 if g["home_score"] is not None and g["away_score"] is not None]
        new = [g for g in games if _game_key(g) not in done]
        if not new:
            return {"posted": 0, "already": len(done)}
        payload = build_payload(date, season, new, more=bool(done))
        if dry_run:
            return {"posted": 0, "would_post": len(new), "payload": payload}
        if not WEBHOOK:
            return {"posted": 0, "reason": "no webhook configured"}
        try:
            resp = httpx.post(WEBHOOK, json=payload, timeout=10)
        except httpx.RequestError as e:
            raise RuntimeError(f"Discord request failed: {e}") from e
        if not resp.is_success:
            raise RuntimeError(f"Discord returned {resp.status_code}: {resp.text[:300]}")
        posted[date] = sorted(done | {_game_key(g) for g in new})
        for old in sorted(posted)[:-KEEP_DATES]:
            del posted[old]
        _save_json(POSTED_FILE, posted)
        return {"posted": len(new), "already": len(done)}


def _night_done(date: str, season: str, entered: set) -> bool:
    """Every scheduled game on `date` has a box score. A date the schedule
    doesn't carry (playoffs) is done once nothing is left to upload for it."""
    from .schedule import _load
    from . import boxscore_shots as shots
    fixtures = {frozenset({g["home_team"], g["away_team"]})
                for g in _load(season)["games"] if g["date"] == date}
    if fixtures:
        return fixtures <= entered
    pending = [m for _, m in shots._items(PENDING_BOXSCORES_DIR) if m.get("date") == date]
    return bool(entered) and not pending


def maybe_post_night(date: str, season: str, entered: set) -> None:
    """Called after a box score commits. Posts in the background once the
    night is complete, so a commit never waits on Discord. Never raises."""
    if not WEBHOOK:
        return
    try:
        if not _night_done(date, season, entered):
            return
    except Exception as exc:
        logger.warning("results post: night check failed for %s: %s", date, exc)
        return

    def run():
        try:
            out = post_results(date, season)
            if out.get("posted"):
                logger.info("results post: %s — %d game(s) to Discord", date, out["posted"])
        except Exception as exc:
            logger.warning("results post failed for %s: %s", date, exc)

    threading.Thread(target=run, daemon=True).start()


@router.post("/api/discord/post-results")
def post_results_endpoint(
    date: str = Query(..., description="YYYY-MM-DD"),
    season: str = Query(default=None, description="Season code, e.g. 26-27"),
    dry_run: bool = Query(default=False),
    info: dict = Depends(require_any_role("stats", "rosters")),
):
    try:
        _date.fromisoformat(date)
    except ValueError:
        raise HTTPException(status_code=422, detail="date must be YYYY-MM-DD")
    season = season or _current_league_year()
    try:
        out = post_results(date, season, dry_run=dry_run)
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
    if out.get("posted"):
        log_write(info, f"POST discord/results — {date}, {out['posted']} game(s)")
    return {"ok": True, "date": date, "season": season, **out}
