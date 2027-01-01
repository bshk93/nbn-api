import asyncio
import csv
import json
import os
import re
import secrets
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import httpx
import ptyprocess
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from .constants import (
    DERIVED_DIR,
    DATA_DIR, CAP_LEVELS_FILE, ROOKIE_SCALE_FILE, AWARDS_CONFIG_FILE,
    AWARDS_HISTORY_FILE, PLAYER_BIOS_FILE, LEAGUE_STATE_FILE,
    CALENDAR_EVENTS_FILE, CALENDAR_GAMES_FILE, TRIVIA_SCORES_PATH,
    JOIN_SUBMISSIONS_FILE, JOIN_BLACKLIST_FILE, MEMBER_SEEN_FILE,
    TRANSACTIONS_FILE,
    VALID_TEAMS, logger,
)
from . import audit
from . import discord_transport
from .roster_log_relay import _chunks
from .storage import _load_json, _save_json, log_write, _current_league_year
from .auth import (
    get_token_info, has_role, require_role, require_admin,
    load_tokens, _resolve_token,
)
from . import wallet
from .picks_scheduler import wake_picks_horizon_scheduler
from . import season_calendar
from . import game_starters
from .names import player_name
from .league_time import league_today_str
from .constants import SITE_DIR as _SITE_DIR

router = APIRouter()

CLAUDE_BIN = Path("/home/skim/.local/bin/claude")
NBN_TODAY_DIR = _SITE_DIR  # constants.SITE_DIR

DISCORD_STANDINGS_WEBHOOK = os.environ.get("DISCORD_STANDINGS_WEBHOOK", "")
NBN_STANDINGS_CSV = DERIVED_DIR / "standings" / "standings-history.csv"


# ── Cap levels ────────────────────────────────────────────────────────────────

class CapLevel(BaseModel):
    cap: int
    apron1: int
    apron2: int
    hard_cap: int = 0
    ntmle_amount: int = 0
    tmle_amount: int = 0
    bae_amount: int = 0
    room_amount: int = 0
    early_bird_amount: int = 0  # 105% of the prior season's average salary (§ 3.8)
    eaps: int = 0          # Estimated Average Player Salary — cap-hold threshold (§ 3.10)
    min_salary_scale: dict[str, int] = {}  # keyed "0".."9","10+" — years of experience (§ 2.1a, § 3.12)
    # True when these figures are a projection (grown off a prior season), not
    # the number the league has actually announced yet. Lets out-year checks
    # (extension_cap_position, extension_max_year1's EAPS branch) score against
    # something instead of refusing outright on cap == 0 — see BACKLOG.md's
    # "27-28/28-29/29-30 have no cap" entry. The committee clears it when they
    # enter the real, announced figure.
    is_estimate: bool = False


def _extensions_touching_season(season: str) -> list[dict]:
    """Extension/extend-and-trade ledger entries whose contract prices `season`.

    Used to flag deals that were validated against an *estimated* cap once the
    real figure for that season lands — see `put_cap_level` below. Informational
    only: nothing here re-validates or voids a transaction, same as every other
    manual-review item in the rulebook.
    """
    txns = json.loads(TRANSACTIONS_FILE.read_text()) if TRANSACTIONS_FILE.exists() else []
    out = []
    for txn in txns:
        if txn.get("type") not in ("extension", "extend_and_trade"):
            continue
        details = txn.get("details") or {}
        salaries = ((details.get("contract") or {}).get("salaries")) or {}
        if season in salaries:
            out.append({
                "id": txn.get("id"),
                "team": details.get("team"),
                "player": details.get("player"),
                "date": txn.get("date"),
            })
    return out


# ── Liveness ────────────────────────────────────────────────────────────────
# Public, unauthenticated, and cheap. `Restart=always` on nbn-api.service covers
# a crash; this covers the case it can't see — a process that is still answering
# but has lost the data directory underneath it, at which point every roster,
# bio and cap read returns nonsense rather than an error.
#
# 503 rather than 200-with-a-field when that happens, so a monitor that only
# knows about status codes still catches it.


@router.get("/api/health")
def get_health(response: Response):
    data_dir_ok = DATA_DIR.is_dir() and os.access(DATA_DIR, os.R_OK)
    if not data_dir_ok:
        response.status_code = 503
    return {
        "status": "ok" if data_dir_ok else "degraded",
        "data_dir": data_dir_ok,
        "time": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/api/edits")
def get_edits(limit: int = Query(200, ge=1, le=1000),
              file: Optional[str] = None,
              actor: Optional[str] = None,
              key: Optional[str] = None):
    """The append-only edit log for the writes that bypass the ledger.

    Public (made so 2026-09-01, was admin-only) — the player page's Edit
    History section calls this unauthenticated, scoped with `key=<slug>` so a
    visitor only ever sees diffs mentioning that one player. `file` and
    `actor` match exactly, `key` is a substring of a diff entry's key —
    `key=curry-stephen` answers "what has anyone changed about this player",
    `file=uta-roster.csv` answers "who moved UTA's roster". Newest first. See
    routers/audit.py. Coaching settings are left out: they are private to
    each team.
    """
    return {"entries": audit.read_entries(limit=limit, file=file, actor=actor, key=key,
                                          public=True)}


@router.get("/api/cap-levels")
def get_cap_levels():
    if not CAP_LEVELS_FILE.exists():
        return {}
    return json.loads(CAP_LEVELS_FILE.read_text())


@router.put("/api/cap-levels/{season}")
def put_cap_level(season: str, body: CapLevel, info: dict = Depends(require_role("rosters"))):
    levels = json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {}
    was_estimate = bool((levels.get(season) or {}).get("is_estimate"))
    levels[season] = body.model_dump()
    _save_json(CAP_LEVELS_FILE, levels)
    log_write(info, f"PUT cap-levels/{season} — cap={body.cap} apron1={body.apron1} apron2={body.apron2} hard_cap={body.hard_cap} ntmle={body.ntmle_amount} tmle={body.tmle_amount} bae={body.bae_amount} room={body.room_amount} early_bird={body.early_bird_amount} eaps={body.eaps} is_estimate={body.is_estimate}")

    result = dict(levels[season])
    if was_estimate and not body.is_estimate:
        flagged = _extensions_touching_season(season)
        if flagged:
            logger.info(
                "cap-levels/%s: real figures replaced an estimate — %d extension(s) priced against "
                "the estimate need review: %s",
                season, len(flagged), [f["id"] for f in flagged],
            )
        result["flagged_extensions"] = flagged
    return result


# ── League year (the one season clock — cap/contracts, box scores, and the build) ──
# The season is derived from today's date plus any rollover overrides stored in
# league-state.json (season_clock.py). BOD sets a season's effective start date to
# roll it over on a date other than the default July 1 (e.g. start it early). Box
# scores and the stats build read this same clock — see season_clock.py's docstring.

class LeagueRollover(BaseModel):
    effective: str  # YYYY-MM-DD


@router.get("/api/league-year")
def get_league_year():
    rollovers = _load_json(LEAGUE_STATE_FILE, {}).get("rollovers", {})
    season = _current_league_year()
    return {"current_season": season, "rollovers": rollovers,
            "calendar": season_calendar.season_calendar(season),
            "in_season": season_calendar.is_regular_season(league_today_str())}


@router.put("/api/league-year/{season}")
def put_league_rollover(season: str, body: LeagueRollover, info: dict = Depends(require_role("bod"))):
    if not re.fullmatch(r"\d{2}-\d{2}", season):
        raise HTTPException(status_code=422, detail="season must be YY-YY format")
    try:
        datetime.strptime(body.effective, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=422, detail="effective must be YYYY-MM-DD")
    state = _load_json(LEAGUE_STATE_FILE, {})
    state.setdefault("rollovers", {})[season] = body.effective
    _save_json(LEAGUE_STATE_FILE, state)
    log_write(info, f"PUT league-year/{season} — effective={body.effective}")
    wake_picks_horizon_scheduler()
    return {"current_season": _current_league_year(), "rollovers": state["rollovers"]}


@router.delete("/api/league-year/{season}")
def delete_league_rollover(season: str, info: dict = Depends(require_role("bod"))):
    state = _load_json(LEAGUE_STATE_FILE, {})
    if state.get("rollovers", {}).pop(season, None) is not None:
        _save_json(LEAGUE_STATE_FILE, state)
        log_write(info, f"DELETE league-year/{season} — reset to default")
    wake_picks_horizon_scheduler()
    return {"current_season": _current_league_year(), "rollovers": state.get("rollovers", {})}


class SeasonDates(BaseModel):
    trade_deadline: Optional[str] = None   # YYYY-MM-DD; "" clears it
    draft_days: Optional[list[str]] = None  # YYYY-MM-DD each; [] clears them


@router.put("/api/league-year/{season}/dates")
def put_season_dates(season: str, body: SeasonDates, info: dict = Depends(require_role("bod"))):
    """Set a season's trade deadline and draft days (routers/season_calendar.py).
    Opening night isn't set here: it's the first game on the schedule.

    Each date must fall inside the season's own league year, so the June draft
    that ends 26-27 is filed under 26-27 and can't be filed under 27-28 by
    mistake. A field left out of the body is left alone."""
    if not re.fullmatch(r"\d{2}-\d{2}", season):
        raise HTTPException(status_code=422, detail="season must be YY-YY format")
    given = ([body.trade_deadline] if body.trade_deadline else []) + list(body.draft_days or [])
    for d in given:
        try:
            datetime.strptime(d, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(status_code=422, detail=f"{d!r} is not a YYYY-MM-DD date")
        if season_calendar._season_for_date(d) != season:
            raise HTTPException(status_code=422,
                                detail=f"{d} is in the {season_calendar._season_for_date(d)} league year, not {season}")
    state = _load_json(LEAGUE_STATE_FILE, {})
    dates = state.setdefault("season_dates", {}).setdefault(season, {})
    if body.trade_deadline is not None:
        if body.trade_deadline:
            dates["trade_deadline"] = body.trade_deadline
        else:
            dates.pop("trade_deadline", None)
    if body.draft_days is not None:
        if body.draft_days:
            dates["draft_days"] = sorted(set(body.draft_days))
        else:
            dates.pop("draft_days", None)
    if not dates:
        state["season_dates"].pop(season, None)
    _save_json(LEAGUE_STATE_FILE, state)
    log_write(info, f"PUT league-year/{season}/dates — {json.dumps(dates, sort_keys=True)}")
    return {"season": season, **season_calendar.season_calendar(season)}


# ── Awards config ─────────────────────────────────────────────────────────────

_INDIVIDUAL_AWARDS = ["MVP", "DPOY", "ROTY", "6MOY", "MIP"]
# (ballot_key, tier_size, num_tiers, scoring_per_tier)
_TEAM_AWARDS = [
    ("All-NBN",     5, 3, [5, 3, 1]),
    ("All-Defense", 5, 2, [5, 3]),
    ("All-Rookie",  5, 2, [5, 3]),
]

def _compute_season_awards(ballots: dict, bios: dict) -> dict:
    missing = []

    def to_name(slug):
        bio = bios.get(slug)
        if not bio:
            missing.append(slug)
            return f"UNKNOWN({slug})"
        return bio["name"]

    result = {}

    for key in _INDIVIDUAL_AWARDS:
        scores: dict[str, int] = {}
        for team_ballot in ballots.values():
            for i, slug in enumerate(team_ballot.get(key, [])[:3]):
                if slug:
                    scores[slug] = scores.get(slug, 0) + [5, 3, 1][i]
        if scores:
            winner = max(scores, key=lambda s: scores[s])
            result[key] = [to_name(winner)]
        else:
            result[key] = []

    for ballot_key, tier_size, num_tiers, scoring in _TEAM_AWARDS:
        scores = {}
        for team_ballot in ballots.values():
            for idx, slug in enumerate(team_ballot.get(ballot_key, [])):
                if not slug:
                    continue
                tier = idx // tier_size
                if tier < len(scoring):
                    scores[slug] = scores.get(slug, 0) + scoring[tier]
        ranked = sorted(scores, key=lambda s: scores[s], reverse=True)
        if ballot_key == "All-NBN":
            for t in range(num_tiers):
                tier_slugs = ranked[t * tier_size:(t + 1) * tier_size]
                result[f"All-NBN-{t + 1}"] = [to_name(s) for s in tier_slugs]
        else:
            result[ballot_key] = [to_name(s) for s in ranked[:tier_size * num_tiers]]

    if missing:
        raise ValueError(f"Unknown player slugs in ballots: {', '.join(sorted(set(missing)))}")

    return result


class AwardsSeasonConfig(BaseModel):
    revealed: bool = False


@router.get("/api/awards-config")
def get_awards_config():
    if not AWARDS_CONFIG_FILE.exists():
        return {}
    return json.loads(AWARDS_CONFIG_FILE.read_text())


@router.put("/api/awards-config/{season}")
def put_awards_config(season: str, body: AwardsSeasonConfig, info: dict = Depends(require_admin)):
    if body.revealed:
        ballots_path = _awards_ballots_path(season)
        if not ballots_path.exists():
            raise HTTPException(status_code=422, detail=f"No ballot data for season {season} — cannot reveal")
        ballots = json.loads(ballots_path.read_text())
        bios = json.loads(PLAYER_BIOS_FILE.read_text()) if PLAYER_BIOS_FILE.exists() else {}
        try:
            season_awards = _compute_season_awards(ballots, bios)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
        history = json.loads(AWARDS_HISTORY_FILE.read_text()) if AWARDS_HISTORY_FILE.exists() else {}
        history[season] = season_awards
        _save_json(AWARDS_HISTORY_FILE, history)

    config = json.loads(AWARDS_CONFIG_FILE.read_text()) if AWARDS_CONFIG_FILE.exists() else {}
    config[season] = body.model_dump()
    _save_json(AWARDS_CONFIG_FILE, config)
    log_write(info, f"PUT awards-config/{season} — revealed={body.revealed}")
    return config[season]


# ── Awards ballots ────────────────────────────────────────────────────────────

def _awards_ballots_path(season: str) -> Path:
    if not re.fullmatch(r'\d{2}-\d{2}', season):
        raise HTTPException(status_code=422, detail="season must be YY-YY format")
    return DATA_DIR / f"awards-ballots-{season}.json"


@router.get("/api/awards-ballots/{season}")
def get_awards_ballots(season: str, info: Optional[dict] = None, authorization: Optional[str] = Header(None)):
    path = _awards_ballots_path(season)

    config = json.loads(AWARDS_CONFIG_FILE.read_text()) if AWARDS_CONFIG_FILE.exists() else {}
    revealed = config.get(season, {}).get("revealed", False)
    if not revealed:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=403, detail="Awards not yet revealed")
        token = authorization[7:]
        tokens = load_tokens()
        token_info = tokens.get(token)
        if not token_info or not (has_role(token_info, "bod") or has_role(token_info, "admin")):
            raise HTTPException(status_code=403, detail="Awards not yet revealed")

    if not path.exists():
        raise HTTPException(status_code=404, detail="No ballot data for this season")
    return json.loads(path.read_text())


@router.put("/api/awards-ballots/{season}")
def put_awards_ballots(season: str, body: dict, info: dict = Depends(require_role("rosters"))):
    path = _awards_ballots_path(season)
    _save_json(path, body)
    log_write(info, f"PUT awards-ballots/{season}")
    return {"ok": True}


@router.get("/api/awards-ballots/{season}/{team}")
def get_team_ballot(season: str, team: str, authorization: Optional[str] = Header(None)):
    team = team.upper()
    if team not in VALID_TEAMS:
        raise HTTPException(status_code=404, detail="Unknown team")
    path = _awards_ballots_path(season)
    config = json.loads(AWARDS_CONFIG_FILE.read_text()) if AWARDS_CONFIG_FILE.exists() else {}
    revealed = config.get(season, {}).get("revealed", False)
    if not revealed:
        info = _resolve_token(authorization)
        if not info:
            raise HTTPException(status_code=401, detail="Invalid token")
        roles = set(info.get("roles", []))
        if not (has_role(info, "admin") or has_role(info, "bod") or team.lower() in roles):
            raise HTTPException(status_code=403, detail="Unauthorized")
    if not path.exists():
        return {}
    return json.loads(path.read_text()).get(team, {})


def _check_sixth_men(season: str, body: dict) -> None:
    """§ 8.1: a 6MOY vote for a player who started at least half his games with
    known starters is a 422 naming him, and nothing is saved. Only the owners'
    own ballot save checks this; the office's whole-season PUT stays a
    correction path."""
    picks = [s for s in (body.get("6MOY") or []) if s]
    if not picks:
        return
    status = game_starters.sixth_man_status(season)
    bad = [s for s in picks if not status.get(s, {"eligible": True})["eligible"]]
    if not bad:
        return
    bios = _load_json(PLAYER_BIOS_FILE, {})
    names = [f"{player_name((bios.get(s) or {}).get('name') or s)} (started {status[s]['gs']} of {status[s]['known']})"
             for s in bad]
    raise HTTPException(status_code=422, detail={
        "message": "Not eligible for 6MOY, which needs more games off the bench than started (§ 8.1): "
                   + "; ".join(names),
        "ineligible": [{"slug": s, **status[s]} for s in bad],
    })


@router.put("/api/awards-ballots/{season}/{team}")
def put_team_ballot(season: str, team: str, body: dict, authorization: Optional[str] = Header(None)):
    team = team.upper()
    if team not in VALID_TEAMS:
        raise HTTPException(status_code=404, detail="Unknown team")
    info = _resolve_token(authorization)
    if not info:
        raise HTTPException(status_code=401, detail="Invalid token")
    roles = set(info.get("roles", []))
    if not (has_role(info, "admin") or has_role(info, "rosters") or team.lower() in roles):
        raise HTTPException(status_code=403, detail="Unauthorized")
    config = json.loads(AWARDS_CONFIG_FILE.read_text()) if AWARDS_CONFIG_FILE.exists() else {}
    if config.get(season, {}).get("revealed", False):
        raise HTTPException(status_code=403, detail="Cannot edit a revealed season")
    path = _awards_ballots_path(season)
    _check_sixth_men(season, body)
    ballots = json.loads(path.read_text()) if path.exists() else {}
    ballots[team] = body
    _save_json(path, ballots)
    log_write(info, f"PUT awards-ballots/{season}/{team}")
    return {"ok": True, "team": team}


@router.delete("/api/awards-ballots/{season}/{team}")
def delete_team_ballot(season: str, team: str, info: dict = Depends(require_role("rosters"))):
    team = team.upper()
    if team not in VALID_TEAMS:
        raise HTTPException(status_code=404, detail="Unknown team")
    path = _awards_ballots_path(season)
    if not path.exists():
        raise HTTPException(status_code=404, detail="No ballot data for this season")
    ballots = json.loads(path.read_text())
    if team not in ballots:
        raise HTTPException(status_code=404, detail=f"No ballot for {team}")
    del ballots[team]
    _save_json(path, ballots)
    log_write(info, f"DELETE awards-ballots/{season}/{team}")
    return {"ok": True}


# ── Rookie scale ──────────────────────────────────────────────────────────────

@router.get("/api/rookie-scale")
def get_rookie_scale():
    if not ROOKIE_SCALE_FILE.exists():
        return {}
    return json.loads(ROOKIE_SCALE_FILE.read_text())


@router.put("/api/rookie-scale/{year}")
def put_rookie_scale(year: int, body: list[list[int]], info: dict = Depends(require_role("rosters"))):
    scale = json.loads(ROOKIE_SCALE_FILE.read_text()) if ROOKIE_SCALE_FILE.exists() else {}
    scale[str(year)] = body
    _save_json(ROOKIE_SCALE_FILE, scale)
    log_write(info, f"PUT rookie-scale/{year} — {len(body)} picks")
    return scale[str(year)]


# ── Trivia scores ─────────────────────────────────────────────────────────────

def load_trivia_scores() -> list:
    return _load_json(TRIVIA_SCORES_PATH, [])


def save_trivia_scores(scores: list):
    _save_json(TRIVIA_SCORES_PATH, scores)


class TriviaScoreSubmit(BaseModel):
    score: int


class TriviaAnswerSubmit(BaseModel):
    streak: int


@router.get("/api/trivia/scores")
def get_trivia_scores():
    scores = load_trivia_scores()
    best: dict[str, dict] = {}
    for s in scores:
        name = s.get("name", "?")
        if name not in best or s["score"] > best[name]["score"]:
            best[name] = s
    return sorted(best.values(), key=lambda s: s["score"], reverse=True)[:20]


@router.post("/api/trivia/scores")
def post_trivia_score(body: TriviaScoreSubmit, info: dict = Depends(get_token_info)):
    if not info.get("name"):
        raise HTTPException(status_code=401, detail="Authentication required")
    if body.score < 0:
        raise HTTPException(status_code=422, detail="Score must be non-negative")
    scores = load_trivia_scores()
    scores.append({
        "name": info["name"],
        "score": body.score,
        "date": league_today_str(),
    })
    save_trivia_scores(scores)
    log_write(info, f"POST trivia/scores — score={body.score}")
    return {"ok": True}


@router.post("/api/trivia/answer")
def post_trivia_answer(body: TriviaAnswerSubmit, info: dict = Depends(get_token_info)):
    """Award NB¥ for a correct trivia answer. Reward = 2^(streak-1), capped at 512;
    no reward past the 10th in a row (streak keeps going for the leaderboard only)."""
    if not info.get("name"):
        raise HTTPException(status_code=401, detail="Authentication required")
    if body.streak < 1:
        raise HTTPException(status_code=422, detail="streak must be >= 1")
    # Paused at the 2026-09 reset, and must stay paused until the server tracks
    # the streak itself: `streak` comes from the browser, so as written this
    # pays whatever a client claims, as often as it asks.
    if not wallet.enabled("trivia"):
        return {"ok": True, "reward": 0.0, "balance": wallet.balance(info["name"])}
    reward = 0.0 if body.streak > 10 else float(min(2 ** (body.streak - 1), 512))
    if reward == 0.0:
        return {"ok": True, "reward": 0.0, "balance": wallet.balance(info["name"])}
    new_bal = wallet.credit(info["name"], reward, "trivia", f"Trivia streak {body.streak} reward")
    log_write(info, f"POST trivia/answer — streak={body.streak} reward={reward}")
    return {"ok": True, "reward": reward, "balance": new_bal}


# ── Calendar events ───────────────────────────────────────────────────────────

class CalendarEventIn(BaseModel):
    date: str
    label: str


def _load_calendar_events() -> list[dict]:
    return _load_json(CALENDAR_EVENTS_FILE, [])


def _save_calendar_events(events: list[dict]):
    _save_json(CALENDAR_EVENTS_FILE, events)


def _recurring_events() -> list[dict]:
    """League dates that fall by rule every year, computed rather than typed
    in. `recurring: true` tells the calendar there's nothing to delete; the
    id is stable so a page can key on it. From the first league year (20-21)
    through next season, so the coming one is visible before it starts."""
    cur = int(_current_league_year().split("-")[0])
    out = []
    for y in range(20, cur + 2):
        season = f"{y:02d}-{(y + 1) % 100:02d}"
        date = season_calendar.team_option_deadline(season)
        if date:
            out.append({"id": f"recurring:team-option-deadline:{season}", "date": date,
                        "label": "Rookie-scale team option deadline", "recurring": True})
    return out


@router.get("/api/calendar/events")
def get_calendar_events():
    events = _load_calendar_events() + _recurring_events()
    return sorted(events, key=lambda e: e["date"])


@router.post("/api/calendar/events")
def create_calendar_event(body: CalendarEventIn, info: dict = Depends(require_role("bod"))):
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", body.date):
        raise HTTPException(status_code=422, detail="date must be YYYY-MM-DD")
    if not body.label.strip():
        raise HTTPException(status_code=422, detail="label is required")
    events = _load_calendar_events()
    event_id = secrets.token_hex(8)
    event = {"id": event_id, "date": body.date, "label": body.label.strip()}
    events.append(event)
    _save_calendar_events(events)
    log_write(info, f"POST calendar/events — {body.date} {body.label!r}")
    return event


@router.delete("/api/calendar/events/{event_id}")
def delete_calendar_event(event_id: str, info: dict = Depends(require_role("bod"))):
    events = _load_calendar_events()
    remaining = [e for e in events if e["id"] != event_id]
    if len(remaining) == len(events):
        raise HTTPException(status_code=404, detail="Event not found")
    _save_calendar_events(remaining)
    log_write(info, f"DELETE calendar/events/{event_id}")
    return {"ok": True}


# ── Calendar games ────────────────────────────────────────────────────────────

class CalendarGameIn(BaseModel):
    date: str
    home_team: str
    away_team: str
    note: str = ""


def _load_calendar_games() -> list[dict]:
    return _load_json(CALENDAR_GAMES_FILE, [])


def _save_calendar_games(games: list[dict]):
    _save_json(CALENDAR_GAMES_FILE, games)


@router.get("/api/calendar/games")
def get_calendar_games():
    return sorted(_load_calendar_games(), key=lambda g: g["date"])


@router.post("/api/calendar/games")
def create_calendar_game(body: CalendarGameIn, info: dict = Depends(require_role("bod"))):
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", body.date):
        raise HTTPException(status_code=422, detail="date must be YYYY-MM-DD")
    ht = body.home_team.strip().upper()
    at = body.away_team.strip().upper()
    if ht not in VALID_TEAMS:
        raise HTTPException(status_code=422, detail=f"Unknown home team: {ht}")
    if at not in VALID_TEAMS:
        raise HTTPException(status_code=422, detail=f"Unknown away team: {at}")
    if ht == at:
        raise HTTPException(status_code=422, detail="home_team and away_team must differ")
    games = _load_calendar_games()
    game_id = secrets.token_hex(8)
    game = {"id": game_id, "date": body.date, "home_team": ht, "away_team": at, "note": body.note.strip()}
    games.append(game)
    _save_calendar_games(games)
    log_write(info, f"POST calendar/games — {body.date} {at}@{ht}" + (f" ({body.note})" if body.note else ""))
    return game


@router.delete("/api/calendar/games/{game_id}")
def delete_calendar_game(game_id: str, info: dict = Depends(require_role("bod"))):
    games = _load_calendar_games()
    remaining = [g for g in games if g["id"] != game_id]
    if len(remaining) == len(games):
        raise HTTPException(status_code=404, detail="Game not found")
    _save_calendar_games(remaining)
    log_write(info, f"DELETE calendar/games/{game_id}")
    return {"ok": True}


# ── Discord standings webhook ─────────────────────────────────────────────────

def _season_label(season: str) -> str:
    parts = season.split("-")
    if len(parts) == 2:
        return f"20{parts[0]}–{parts[1]}"
    return season


def _build_standings_payload(season: str) -> dict:
    if not NBN_STANDINGS_CSV.exists():
        raise FileNotFoundError("standings-history.csv not found")

    with open(NBN_STANDINGS_CSV, newline="") as f:
        rows = [r for r in csv.DictReader(f) if r.get("SEASON", "").strip() == season]

    if not rows:
        raise ValueError(f"No standings data found for season {season!r}")

    east = sorted(
        [r for r in rows if r["SEED"].startswith("East")],
        key=lambda r: int(r["SEED_NUM"]),
    )
    west = sorted(
        [r for r in rows if r["SEED"].startswith("West")],
        key=lambda r: int(r["SEED_NUM"]),
    )

    has_results = any(
        r.get("PLAYOFF_RESULT", "").strip() not in ("", "Missed")
        for r in rows
    )

    RESULT_CODE = {
        "Champion":    "CHAMP",
        "Runner-Up":   "FINAL",
        "Conf Finals": "CF   ",
        "First Round": "R1   ",
        "Missed":      "",
        "":            "",
    }

    def fmt_conf(teams: list[dict]) -> str:
        hdr = f" #  Team    W    L    PCT"
        if has_results:
            hdr += "   Result"
        lines = [hdr, "─" * len(hdr)]
        for t in teams:
            seed = int(t["SEED_NUM"])
            w    = int(t["W"])
            l    = int(t["L"])
            pct  = float(t["PCT"])
            res  = t.get("PLAYOFF_RESULT", "").strip()
            pct_str = f"{pct:.3f}"[1:]
            row  = f"{seed:2}  {t['TEAM']:<4}  {w:3}  {l:3}  {pct_str}"
            if has_results:
                row += f"  {RESULT_CODE.get(res, ''):5}"
            lines.append(row)
            if seed == 8 and seed < len(teams):
                lines.append("·" * 26)
        return "```\n" + "\n".join(lines) + "\n```"

    now = datetime.now(timezone.utc).isoformat()
    return {
        "username": "NBN League Office",
        "avatar_url": "https://nbn.today/logo.png",
        "embeds": [{
            "title": f"\U0001f4ca NBN Standings — {_season_label(season)}",
            "color": 0x3b82f6,
            "fields": [
                {"name": "\U0001f535 Eastern Conference", "value": fmt_conf(east)},
                {"name": "\U0001f534 Western Conference", "value": fmt_conf(west)},
            ],
            "footer": {"text": "Nothing But Net · nbn.today/standings"},
            "timestamp": now,
        }],
    }


@router.post("/api/admin/discord/post-standings")
def post_standings_to_discord(
    season: str = Query(..., description="Season code, e.g. 25-26"),
    info: dict = Depends(require_role("admin")),
):
    if not re.match(r"^\d{2}-\d{2}$", season):
        raise HTTPException(status_code=422, detail="season must be YY-YY format, e.g. 25-26")
    try:
        payload = _build_standings_payload(season)
    except (FileNotFoundError, ValueError) as e:
        raise HTTPException(status_code=422, detail=str(e))

    try:
        resp = httpx.post(DISCORD_STANDINGS_WEBHOOK, json=payload, timeout=10)
    except httpx.RequestError as e:
        raise HTTPException(status_code=502, detail=f"Discord request failed: {e}")

    if not resp.is_success:
        raise HTTPException(
            status_code=502,
            detail=f"Discord returned {resp.status_code}: {resp.text[:300]}",
        )

    log_write(info, f"POST discord/standings — season={season}")
    return {"ok": True, "season": season}


# ── Join interest form ────────────────────────────────────────────────────────

_BACKGROUND_OPTIONS = {"gm-league", "2k", "scouting", "stathead", "fan"}
_SOCIAL_PLATFORMS   = {"Instagram", "Twitter/X", "Facebook", "TikTok", "YouTube", "Twitch", "Other"}
_JOIN_RATE_LIMIT    = 3   # max submissions per IP per 24h

_DISCORD_JOIN_CHANNEL = "720017805847691458"   # #recruiting-committee
_RECRUITER_ROLE       = "664731951621472256"   # the role that channel is open to
_JOIN_MAX_MESSAGES    = 5    # per application; the form's long answers have no length limit
_JOIN_MAX_BURST       = 20   # messages an hour, so a spam run can't ping all night
_JOIN_BURST_WINDOW    = 3600

def _join_messages(sub: dict) -> list[dict]:
    """The notice as Discord message bodies, split at its 2,000-character limit.
    Only the first pings, and only Recruiter: the rest is a stranger's text, so
    an @everyone typed into the form must not fire."""
    flags_str = f"\n⚠️ flags: `{', '.join(sub['flags'])}`" if sub["flags"] else ""
    content = (
        f"<@&{_RECRUITER_ROLE}> **New join application**{flags_str}\n"
        f"Discord: `{sub['discord']}` · Reddit: `{sub['reddit']}` · "
        f"{sub['social_platform']}: `{sub['social_handle']}`\n"
        f"Location: {sub['location']} · Activity: `{sub['activity_level']}`\n"
        f"Background: {', '.join(sub['background'])}\n"
        f"Notes: {sub['background_notes']}\n\n"
        f"**Teams interest:** {sub['teams_interest']}\n"
        f"**Team plan:** {sub['team_plan']}\n\n"
        f"**How they found us:**\n{sub['how_found']}"
    )
    chunks = _chunks(content)
    if len(chunks) > _JOIN_MAX_MESSAGES:
        chunks = chunks[:_JOIN_MAX_MESSAGES - 1] + ["*(Cut here. The rest is at https://nbn.today/committees/recruiting/)*"]
    return [{"content": c, "allowed_mentions": {"parse": [], "roles": [] if i else [_RECRUITER_ROLE]}}
            for i, c in enumerate(chunks)]

def _notify_join_discord(sub: dict):
    # The shared queue retries a rate limit and logs anything Discord rejects.
    for payload in _join_messages(sub):
        discord_transport.send(_DISCORD_JOIN_CHANNEL, payload,
                               max_burst=_JOIN_MAX_BURST, burst_window=_JOIN_BURST_WINDOW)

_FAST_SUBMIT_MS     = 5_000  # flag if form submitted in under 5 seconds

def _join_ip(request: Request) -> Optional[str]:
    fwd = request.headers.get("x-forwarded-for", "")
    return fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else None)

def _fingerprint_key(timezone: Optional[str], screen: Optional[str], language: Optional[str]) -> Optional[str]:
    if timezone and screen and language:
        return f"{timezone}|{screen}|{language}"
    return None


class JoinSubmission(BaseModel):
    discord: str
    reddit: str
    social_platform: str
    social_handle: str
    location: str
    how_found: str
    teams_interest: str
    team_plan: str
    background: list[str]
    background_notes: str
    activity_level: str
    # security fields (client-supplied, never shown as errors to user)
    _honeypot:         Optional[str] = None
    time_to_submit_ms: Optional[int] = None
    tz:                Optional[str] = None
    screen:            Optional[str] = None
    lang:              Optional[str] = None

    model_config = {"populate_by_name": True, "extra": "allow"}


@router.post("/api/join")
def post_join(body: JoinSubmission, request: Request):
    def require(val: Optional[str], field: str) -> str:
        v = (val or "").strip()
        if not v:
            raise HTTPException(status_code=422, detail=f"{field} is required")
        return v

    discord        = require(body.discord,        "discord")
    reddit         = require(body.reddit,         "reddit")
    social_platform  = require(body.social_platform, "social_platform")
    social_handle    = require(body.social_handle,   "social_handle")
    location         = require(body.location,        "location")
    how_found        = require(body.how_found,       "how_found")
    teams_interest   = require(body.teams_interest,  "teams_interest")
    team_plan        = require(body.team_plan,        "team_plan")
    background_notes = require(body.background_notes,"background_notes")
    activity_level   = require(body.activity_level,  "activity_level")

    if len(discord) > 100:
        raise HTTPException(status_code=422, detail="discord name too long")
    if social_platform not in _SOCIAL_PLATFORMS:
        raise HTTPException(status_code=422, detail="unrecognized social platform")
    if not body.background:
        raise HTTPException(status_code=422, detail="background must have at least one selection")
    invalid = set(body.background) - _BACKGROUND_OPTIONS
    if invalid:
        raise HTTPException(status_code=422, detail=f"unrecognized background option(s): {', '.join(sorted(invalid))}")

    ip         = _join_ip(request)
    user_agent = request.headers.get("user-agent")
    referrer   = request.headers.get("referer")
    honeypot   = getattr(body, "_honeypot", None) or (body.model_extra or {}).get("_honeypot")
    fp_key     = _fingerprint_key(body.tz, body.screen, body.lang)

    # ── Rate limit ────────────────────────────────────────────────────────────
    if ip:
        cutoff = datetime.now(timezone.utc).timestamp() - 86400
        existing = _load_json(JOIN_SUBMISSIONS_FILE, [])
        recent_from_ip = sum(
            1 for s in existing
            if s.get("ip") == ip
            and datetime.fromisoformat(s["submitted_at"].replace("Z", "+00:00")).timestamp() > cutoff
        )
        if recent_from_ip >= _JOIN_RATE_LIMIT:
            raise HTTPException(status_code=429, detail="Too many submissions from this IP")

    # ── Security flags ────────────────────────────────────────────────────────
    flags: list[str] = []

    if honeypot:
        flags.append("honeypot_triggered")

    if body.time_to_submit_ms is not None and body.time_to_submit_ms < _FAST_SUBMIT_MS:
        flags.append(f"fast_submit:{body.time_to_submit_ms}ms")

    blacklist = _load_json(JOIN_BLACKLIST_FILE, {"ips": [], "fingerprints": []})
    if ip and ip in blacklist.get("ips", []):
        flags.append("blacklisted_ip")
    if fp_key and fp_key in blacklist.get("fingerprints", []):
        flags.append("blacklisted_fingerprint")

    member_seen = _load_json(MEMBER_SEEN_FILE, {})
    ip_matches: list[str] = []
    for member, seen in member_seen.items():
        if ip and ip in seen.get("ips", []):
            ip_matches.append(member)
        if (fp_key and body.tz in seen.get("timezones", [])
                and body.screen in seen.get("screens", [])
                and body.lang in seen.get("languages", [])):
            flags.append(f"fingerprint_match:{member}")
    # Single IP match = likely same household/person; multiple = shared NAT/VPN, ignore
    if len(ip_matches) == 1:
        flags.append(f"ip_match:{ip_matches[0]}")

    # ── Store ─────────────────────────────────────────────────────────────────
    submission = {
        "id":              secrets.token_hex(8),
        "submitted_at":    datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "flags":           flags,
        "ip":              ip,
        "user_agent":      user_agent,
        "referrer":        referrer,
        "fingerprint":     fp_key,
        "time_to_submit_ms": body.time_to_submit_ms,
        "discord":         discord,
        "reddit":          reddit,
        "social_platform": social_platform,
        "social_handle":   social_handle,
        "location":        location,
        "how_found":       how_found,
        "teams_interest":  teams_interest,
        "team_plan":       team_plan,
        "background":      body.background,
        "background_notes": background_notes,
        "activity_level":  activity_level,
        "status":          "new",
    }
    with _join_lock:
        submissions = _load_json(JOIN_SUBMISSIONS_FILE, [])
        submissions.append(submission)
        _save_json(JOIN_SUBMISSIONS_FILE, submissions)
    _notify_join_discord(submission)
    return {"ok": True}


# What a recruiter may read. The IP, user agent, referrer and fingerprint are
# left out: `flags` already says what they turned up.
_JOIN_PUBLIC_FIELDS = (
    "id", "submitted_at", "flags", "discord", "reddit", "social_platform", "social_handle",
    "location", "how_found", "teams_interest", "team_plan", "background", "background_notes",
    "activity_level", "status", "status_by", "status_at",
)
_JOIN_STATUSES = ("new", "contacted", "joined", "passed")
_join_lock = threading.Lock()   # the form and a status change rewrite the same file

@router.get("/api/join")
def get_join_submissions(info: dict = Depends(require_role("recruiter"))):
    subs = _load_json(JOIN_SUBMISSIONS_FILE, [])
    for s in subs:
        s.setdefault("status", "new")   # sent in before statuses existed
    if has_role(info, "admin"):
        return subs
    return [{k: s.get(k) for k in _JOIN_PUBLIC_FIELDS} for s in subs]


class JoinStatus(BaseModel):
    status: str


@router.put("/api/join/{sub_id}/status")
def put_join_status(sub_id: str, body: JoinStatus, info: dict = Depends(require_role("recruiter"))):
    if body.status not in _JOIN_STATUSES:
        raise HTTPException(status_code=422, detail=f"status must be one of: {', '.join(_JOIN_STATUSES)}")
    with _join_lock:
        subs = _load_json(JOIN_SUBMISSIONS_FILE, [])
        sub = next((s for s in subs if s.get("id") == sub_id), None)
        if not sub:
            raise HTTPException(status_code=404, detail="Application not found")
        sub.update(status=body.status, status_by=info["name"],
                   status_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        _save_json(JOIN_SUBMISSIONS_FILE, subs)
    log_write(info, f"PUT join/{sub_id}/status — {body.status}")
    return {k: sub.get(k) for k in _JOIN_PUBLIC_FIELDS}


# ── Join blacklist ─────────────────────────────────────────────────────────────

def _load_blacklist() -> dict:
    return _load_json(JOIN_BLACKLIST_FILE, {"ips": [], "fingerprints": []})

def _save_blacklist(bl: dict):
    _save_json(JOIN_BLACKLIST_FILE, bl)


class BlacklistIP(BaseModel):
    ip: str

class BlacklistFingerprint(BaseModel):
    fingerprint: str  # "timezone|screen|language"


@router.get("/api/join/blacklist")
def get_blacklist(info: dict = Depends(require_admin)):
    return _load_blacklist()

@router.post("/api/join/blacklist/ip")
def add_blacklist_ip(body: BlacklistIP, info: dict = Depends(require_admin)):
    bl = _load_blacklist()
    if body.ip not in bl["ips"]:
        bl["ips"].append(body.ip)
        _save_blacklist(bl)
    log_write(info, f"join/blacklist/ip ADD {body.ip}")
    return bl

@router.delete("/api/join/blacklist/ip/{ip}")
def remove_blacklist_ip(ip: str, info: dict = Depends(require_admin)):
    bl = _load_blacklist()
    bl["ips"] = [x for x in bl["ips"] if x != ip]
    _save_blacklist(bl)
    log_write(info, f"join/blacklist/ip REMOVE {ip}")
    return bl

@router.post("/api/join/blacklist/fingerprint")
def add_blacklist_fingerprint(body: BlacklistFingerprint, info: dict = Depends(require_admin)):
    bl = _load_blacklist()
    if body.fingerprint not in bl["fingerprints"]:
        bl["fingerprints"].append(body.fingerprint)
        _save_blacklist(bl)
    log_write(info, f"join/blacklist/fingerprint ADD {body.fingerprint}")
    return bl

@router.delete("/api/join/blacklist/fingerprint/{fp:path}")
def remove_blacklist_fingerprint(fp: str, info: dict = Depends(require_admin)):
    bl = _load_blacklist()
    bl["fingerprints"] = [x for x in bl["fingerprints"] if x != fp]
    _save_blacklist(bl)
    log_write(info, f"join/blacklist/fingerprint REMOVE {fp}")
    return bl


# ── WebSocket: claude session ─────────────────────────────────────────────────

@router.websocket("/api/ws/claude")
async def ws_claude(websocket: WebSocket, token: str = Query(...)):
    tokens = load_tokens()
    info = tokens.get(token)
    if not info or not has_role(info, "admin"):
        await websocket.close(code=4003)
        return

    await websocket.accept()
    log_write(info, "WS claude session started")

    proc = ptyprocess.PtyProcess.spawn(
        [str(CLAUDE_BIN), "/parse-boxscores"],
        cwd=str(NBN_TODAY_DIR),
        env={**os.environ, "TERM": "xterm-256color", "COLUMNS": "220", "LINES": "50"},
        dimensions=(50, 220),
    )

    loop = asyncio.get_event_loop()

    async def pty_to_ws():
        while proc.isalive():
            try:
                data = await loop.run_in_executor(None, proc.read, 4096)
                await websocket.send_bytes(data)
            except (EOFError, Exception):
                break
        try:
            await websocket.close()
        except Exception:
            pass

    async def ws_to_pty():
        try:
            while True:
                msg = await websocket.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if "bytes" in msg and msg["bytes"]:
                    proc.write(msg["bytes"])
                elif "text" in msg and msg["text"]:
                    try:
                        ctrl = json.loads(msg["text"])
                        if ctrl.get("type") == "resize":
                            proc.setwinsize(ctrl["rows"], ctrl["cols"])
                    except Exception:
                        proc.write(msg["text"].encode())
        except (WebSocketDisconnect, Exception):
            pass
        finally:
            if proc.isalive():
                proc.terminate(force=True)
            log_write(info, "WS claude session ended")

    await asyncio.gather(pty_to_ws(), ws_to_pty())
