"""Pick'em — a daily fantasy lineup game on NBN's own box scores.

Each game day, a member sets six players from the teams playing that day: one
per position (PG, SG, SF, PF, C) plus a sixth man of any position. There is no
salary cap; the skill is guessing who has the big night.

  * **Eligibility.** A player fits a slot if it is his 2K primary position or
    his effective secondary (`players.effective_secondary`, the same § 2.3
    reading team pages use). A player 2K doesn't carry falls back to his bio's
    `pos` list. Only `player` and `two-way` types are in the pool.
  * **Lock.** The whole lineup locks when the day's games start, which is
    when the league's Twitch stream goes live: every game is streamed. The
    schedule's `time_et` is the real NBA tip-off and says nothing about when
    our games are played, so it is never used. The API only sees the stream
    when something asks Twitch (the homepage banner does, every minute while
    anyone browses), so a day also locks on the first box score for that
    date, its VOD link or "done" mark on the streaming day, and at the
    latest once the day is over. "The day" is the game day
    (`routers/game_day.py`), not the ET date: last night's stream running
    past midnight, or dropping and coming back at 1am, is still last night's
    games, so it neither locks today nor ends last night early. The first of
    these is recorded in `pickem-locks.json` and is permanent. Other members' lineups stay hidden
    until the lock.
  * **Scoring.** DraftKings classic: PTS 1, 3PM +0.5, REB 1.25, AST 1.5,
    STL 2, BLK 2, TO -0.5, plus +1.5 for a double-double and +3 for a
    triple-double (a triple-double earns both). Scored straight from the raw
    box scores, so a day fills in as its games are uploaded; a player with no
    line that day scores 0.
  * **Standings.** Daily, weekly (Monday to Sunday) and season totals.
  * **Leaders.** `GET /api/pickem/leaders`: every player's fantasy points this
    season, scored as above, for reference while picking.
  * **Prizes.** `PRIZES`, in NB¥, to first place: 100 for each day, 1,000 for
    the season, none for the week. Every tied winner gets the full prize. A
    day pays once all its box scores are in. The season is the regular season
    only: playoff days still pay their day prize but don't count toward the
    season total, which pays once the last regular-season day is over and
    final. `settle()` pays them, from the box score
    commit and from every standings read, and is idempotent by ledger `ref`
    (`pickem:day:<date>:<member>`, `pickem:season:<season>:<member>`).
  * **Discord.** Each payout is announced in the bets channel (the same
    webhook as bets and futures): a day's result with the winning lineup, and
    the season winner. Only what `settle()` just paid is posted, so a day is
    announced once.

Storage: `pickem-{season}.json` in DATA_DIR, `{date: {member: {lineup, teams,
saved_at}}}`.

    venv/bin/python -m tests.test_pickem
"""
from __future__ import annotations

import csv
import threading
from datetime import date as Date, datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel

from .auth import _resolve_token, get_token_info, require_any_role
from .boxscores import allstats_path
from .coaching_settings import _roster_slugs
from .constants import DATA_DIR, VALID_TEAMS, logger
from .game_day import game_day, stream_game_day
from .league_time import LEAGUE_TZ, league_now
from .names import player_name
from .players import _primary_pos, effective_secondary, load_attributes, load_ovr, load_player_bios
from .schedule import _load as load_schedule, _time_key
from .season_calendar import last_regular_date
from .storage import _load_json, _save_json, log_write
from . import wallet
import season_clock

router = APIRouter()

POSITIONS = ["PG", "SG", "SF", "PF", "C"]
SLOTS = [*POSITIONS, "6TH"]
POOL_TYPES = {"player", "two-way"}

SCORING = {"P": 1.0, "3PM": 0.5, "R": 1.25, "A": 1.5, "S": 2.0, "B": 2.0, "TO": -0.5}
DOUBLE_DOUBLE_BONUS = 1.5
TRIPLE_DOUBLE_BONUS = 3.0
DD_CATS = ("P", "R", "A", "S", "B")

# NB¥ for first place, set by the league 2026-10-22. 0 means no prize.
PRIZES = {"day": 100, "week": 0, "season": 1000}

LOCKS_FILE = DATA_DIR / "pickem-locks.json"
LOCK_WHY = {
    "stream": "the stream went live",
    "boxscore": "a box score came in",
    "vod": "the day's stream was posted",
    "day over": "the day ended",
}

_pickem_lock = threading.Lock()


def _file(season: str):
    return DATA_DIR / f"pickem-{season}.json"


def _load(season: str) -> dict:
    return _load_json(_file(season), {})


def _save(season: str, data: dict):
    _save_json(_file(season), data)


def _check_date(date: str) -> str:
    try:
        return Date.fromisoformat(date).isoformat()
    except ValueError:
        raise HTTPException(status_code=422, detail=f"date must be YYYY-MM-DD, got {date!r}")


# ── Slate ────────────────────────────────────────────────────────────────────

def slate_games(date: str) -> tuple[str, list[dict]]:
    season = season_clock.season_for_date(date)
    games = [g for g in load_schedule(season).get("games", []) if g.get("date") == date]
    games.sort(key=lambda g: _time_key(g.get("time_et", "")))
    return season, games


def stream_status() -> dict:
    """The homepage banner's cached answer: {live, started_at, title, ...}."""
    from .stream_live import stream_live
    return stream_live()


def _streaming_day(date: str) -> dict:
    from .streaming_days import load_streaming_days
    return load_streaming_days().get(date) or {}


def _record_lock(date: str, why: str, stream: Optional[dict] = None) -> dict:
    """Lock `date`, once. A day's record also keeps its reopen history, so
    "locked" is the presence of `why`, not of the record."""
    with _pickem_lock:
        locks = _load_json(LOCKS_FILE, {})
        rec = locks.setdefault(date, {})
        if not rec.get("why"):
            rec.update(at=league_now().isoformat(timespec="seconds"), why=why)
            if stream:
                rec["stream"] = {k: stream.get(k) for k in ("started_at", "title")}
            _save_json(LOCKS_FILE, locks)
        return rec


def _game_stream(date: str, status: dict) -> bool:
    """A live stream counts as the day's games starting unless someone
    reopened the day because of that very stream, or it is another day's
    games: a stream still running past midnight ET, or restarted after it, is
    the previous day's (it locked 2026-10-25 on the 10/24 stream once)."""
    if not status.get("live"):
        return False
    started = status.get("started_at")
    day = stream_game_day(started)
    if day and day != date:
        return False
    ignored = (_load_json(LOCKS_FILE, {}).get(date) or {}).get("ignore_streams") or []
    return started not in ignored


def lock_state(date: str, rows: list[dict]) -> Optional[dict]:
    """{at, why} once the day is locked; None while lineups are open."""
    rec = _load_json(LOCKS_FILE, {}).get(date) or {}
    if rec.get("why"):
        return rec
    status = stream_status()
    today = game_day(status, league_now().date().isoformat())
    if date < today:
        end = Date.fromisoformat(date) + timedelta(days=1)
        return {"at": datetime(end.year, end.month, end.day, tzinfo=LEAGUE_TZ).isoformat(), "why": "day over"}
    if date > today:
        return None
    if any((r.get("DATE") or "").strip() == date for r in rows):
        return _record_lock(date, "boxscore")
    day = _streaming_day(date)
    if day.get("done") or day.get("youtube_url"):
        return _record_lock(date, "vod")
    if _game_stream(date, status):
        return _record_lock(date, "stream", status)
    return None


def note_stream_live(status: dict) -> None:
    """Called by routers/stream_live.py whenever it sees the channel live, so
    the lock is stamped even if nobody opens Pick'em during the stream."""
    day = stream_game_day(status.get("started_at")) or league_now().date().isoformat()
    _, games = slate_games(day)
    if games and _game_stream(day, status):
        _record_lock(day, "stream", status)


def reopen(date: str, by: str) -> dict:
    """Undo a lock that a stream caused when the stream wasn't the day's
    games. Only a stream lock: a box score, a VOD or the day ending means
    games were played. The stream that caused it is ignored from then on, so
    it can't relock the day; a later stream (the real games) still can."""
    with _pickem_lock:
        locks = _load_json(LOCKS_FILE, {})
        rec = locks.get(date) or {}
        if rec.get("why") != "stream":
            raise HTTPException(status_code=409, detail=(
                "That day isn't locked." if not rec.get("why") else
                f"That day locked because {LOCK_WHY.get(rec['why'], rec['why'])}, so its games have been played."))
        started = (rec.get("stream") or {}).get("started_at")
        if started:
            rec.setdefault("ignore_streams", []).append(started)
        rec.setdefault("reopened", []).append({
            "at": league_now().isoformat(timespec="seconds"), "by": by,
            "lock_at": rec["at"], "stream": rec.get("stream"),
        })
        for k in ("at", "why", "stream"):
            rec.pop(k, None)
        _save_json(LOCKS_FILE, locks)
        return rec


def positions_of(slug: str, bio: dict, attrs: dict) -> list[str]:
    primary = _primary_pos(slug, attrs, bio)
    if not primary:
        return [p for p in POSITIONS if p in (bio.get("pos") or [])]
    sec = effective_secondary(slug, bio, attrs)
    return [primary] + ([sec] if sec and sec != primary else [])


def season_averages(rows: list[dict], bios: dict, before: str) -> dict[str, tuple[float, int]]:
    """slug -> (fantasy points per game, games) over box scores before `before`."""
    by_name = _slug_by_name(bios)
    tot: dict[str, list] = {}
    for r in rows:
        if (r.get("DATE") or "") >= before or not _int(r.get("M")):
            continue
        slug = by_name.get((r.get("PLAYER") or "").strip().upper())
        if slug:
            t = tot.setdefault(slug, [0.0, 0])
            t[0] += fantasy_points(r)
            t[1] += 1
    return {k: (round(v[0] / v[1], 1), v[1]) for k, v in tot.items()}


def leaders(season: str, rows: Optional[list[dict]] = None) -> list[dict]:
    """Every player's fantasy points this season, scored the same way as a
    lineup: total, per game, last five, best game. A DNP isn't a game. The
    team is today's roster, else the last team he played for."""
    rows = box_rows(season) if rows is None else rows
    bios = load_player_bios()
    attrs = load_attributes()
    by_name = _slug_by_name(bios)
    roster_team = {s: t for t in sorted(VALID_TEAMS) for s in _roster_slugs(t)}
    games: dict[str, list[tuple[str, str, float, int]]] = {}
    for r in rows:
        mins = _int(r.get("M"))
        if not mins:
            continue
        slug = by_name.get((r.get("PLAYER") or "").strip().upper())
        if slug:
            games.setdefault(slug, []).append(((r.get("DATE") or "").strip(), (r.get("TEAM") or "").strip(),
                                               fantasy_points(r), mins))
    out = []
    for slug, g in games.items():
        g.sort()
        fps = [x[2] for x in g]
        last5 = fps[-5:]
        bio = bios.get(slug) or {}
        out.append({
            "slug": slug,
            "name": bio.get("name", slug),
            "team": roster_team.get(slug) or g[-1][1],
            "positions": positions_of(slug, bio, attrs),
            "gp": len(g),
            "min": round(sum(x[3] for x in g) / len(g), 1),
            "fp": round(sum(fps), 2),
            "fp_avg": round(sum(fps) / len(fps), 1),
            "last5": round(sum(last5) / len(last5), 1),
            "best": max(fps),
            "best_date": g[fps.index(max(fps))][0],
        })
    return sorted(out, key=lambda p: (-p["fp_avg"], -p["gp"], p["name"]))


def player_pool(games: list[dict], averages: Optional[dict] = None) -> dict[str, dict]:
    bios = load_player_bios()
    ovr = load_ovr()
    attrs = load_attributes()
    averages = averages or {}
    pool = {}
    for g in games:
        for team, opp, home in ((g["away_team"], g["home_team"], False),
                                (g["home_team"], g["away_team"], True)):
            for slug in _roster_slugs(team):
                bio = bios.get(slug) or {}
                if bio.get("type") not in POOL_TYPES:
                    continue
                hist = ovr.get(slug) or []
                pool[slug] = {
                    "slug": slug,
                    "name": bio.get("name", slug),
                    "team": team,
                    "opp": opp,
                    "home": home,
                    "positions": positions_of(slug, bio, attrs),
                    "ovr": hist[-1]["ovr"] if hist else None,
                    "photo_url": bio.get("photo_url") or "",
                    "type": bio.get("type"),
                    "fp_avg": averages.get(slug, (None, 0))[0],
                    "gp": averages.get(slug, (None, 0))[1],
                }
    return pool


def check_lineup(lineup: dict, pool: dict[str, dict]) -> list[str]:
    """Every reason this lineup can't be saved; empty when it can."""
    errs = []
    missing = [s for s in SLOTS if not lineup.get(s)]
    if missing:
        errs.append(f"Fill every slot (missing {', '.join(missing)}).")
    extra = [s for s in lineup if s not in SLOTS]
    if extra:
        errs.append(f"Unknown slot(s): {', '.join(extra)}.")
    picked = [lineup[s] for s in SLOTS if lineup.get(s)]
    if len(set(picked)) != len(picked):
        errs.append("A player can only fill one slot.")
    for s in SLOTS:
        slug = lineup.get(s)
        if not slug:
            continue
        p = pool.get(slug)
        if not p:
            errs.append(f"{slug} isn't playing today.")
        elif s != "6TH" and s not in p["positions"]:
            errs.append(f"{p['name']} can't play {s} (he plays {'/'.join(p['positions']) or 'no listed position'}).")
    return errs


# ── Scoring ──────────────────────────────────────────────────────────────────

def _int(v) -> int:
    try:
        return int(float(v or 0))
    except (TypeError, ValueError):
        return 0


def fantasy_points(row: dict) -> float:
    stats = {k: _int(row.get(k)) for k in SCORING}
    pts = sum(SCORING[k] * stats[k] for k in SCORING)
    tens = sum(1 for k in DD_CATS if stats[k] >= 10)
    if tens >= 2:
        pts += DOUBLE_DOUBLE_BONUS
    if tens >= 3:
        pts += TRIPLE_DOUBLE_BONUS
    return round(pts, 2)


def box_rows(season: str) -> list[dict]:
    rows = []
    for gt in ("REG", "PLAYOFF"):
        path = allstats_path(season, gt)
        if path.exists():
            with open(path, newline="") as f:
                rows.extend(csv.DictReader(f))
    return rows


def _slug_by_name(bios: dict) -> dict[str, str]:
    """Box score rows carry a name, not a slug: the same match as
    `boxscores._bios_by_name`."""
    out = {}
    for slug, bio in bios.items():
        n = (bio.get("name") or "").strip().upper()
        if n:
            out.setdefault(n, slug)
    return out


def day_lines(rows: list[dict], date: str, bios: dict) -> tuple[dict[str, dict], set[str]]:
    """slug -> {fp, line} for every box score line that date, and the teams
    that have a box score in."""
    by_name = _slug_by_name(bios)
    out, teams = {}, set()
    for r in rows:
        if (r.get("DATE") or "").strip() != date:
            continue
        teams.add((r.get("TEAM") or "").strip())
        slug = by_name.get((r.get("PLAYER") or "").strip().upper())
        if not slug:
            continue
        out[slug] = {
            "fp": fantasy_points(r),
            "line": {k.lower(): _int(r.get(k)) for k in ("M", "P", "R", "A", "S", "B", "3PM", "TO")},
        }
    return out, teams


def score_entry(entry: dict, lines: dict[str, dict]) -> dict:
    slots = {}
    for s in SLOTS:
        slug = entry["lineup"].get(s)
        got = lines.get(slug)
        slots[s] = {"slug": slug, "fp": got["fp"] if got else 0.0,
                    "line": got["line"] if got else None}
    return {"total": round(sum(v["fp"] for v in slots.values()), 2), "slots": slots}


def week_of(date: str) -> str:
    """The Monday that starts this date's week."""
    d = Date.fromisoformat(date)
    return (d - timedelta(days=d.weekday())).isoformat()


# ── Routes ───────────────────────────────────────────────────────────────────

class EntryIn(BaseModel):
    lineup: dict[str, str]


@router.get("/api/pickem/leaders")
def get_leaders(season: Optional[str] = None):
    """Declared before /api/pickem/{date}, which would otherwise take it."""
    season = season or season_clock.current_season()
    return {"season": season, "players": leaders(season)}


@router.get("/api/pickem/{date}")
def get_day(date: str, authorization: Optional[str] = Header(None)):
    date = _check_date(date)
    season, games = slate_games(date)
    me = (_resolve_token(authorization) or {}).get("name")

    bios = load_player_bios()
    rows = box_rows(season)
    lock = lock_state(date, rows) if games else None
    locked = lock is not None
    lines, box_teams = day_lines(rows, date, bios)
    slate_teams = {t for g in games for t in (g["away_team"], g["home_team"])}
    entries = _load(season).get(date, {})

    out_entries = []
    for member, e in entries.items():
        if not locked and member != me:
            continue
        scored = score_entry(e, lines) if locked else None
        out_entries.append({"member": member, "lineup": e["lineup"], "saved_at": e.get("saved_at"),
                            "score": scored})
    out_entries.sort(key=lambda x: -(x["score"]["total"] if x["score"] else 0))

    # Locked days keep their names even after a player is traded away.
    pool = player_pool(games, season_averages(rows, bios, date)) if games else {}
    names = {s: (bios.get(s) or {}).get("name", s) for e in entries.values() for s in e["lineup"].values()}

    return {
        "date": date,
        "season": season,
        "games": [{"away": g["away_team"], "home": g["home_team"], "time_et": g.get("time_et", ""),
                   "final": g["away_team"] in box_teams and g["home_team"] in box_teams} for g in games],
        "locked": locked,
        "locked_at": lock["at"] if lock else None,
        "locked_because": LOCK_WHY.get(lock["why"], lock["why"]) if lock else None,
        "lock_why": lock["why"] if lock else None,
        "lock_stream": lock.get("stream") if lock else None,
        "reopened": (_load_json(LOCKS_FILE, {}).get(date) or {}).get("reopened", []),
        "final": bool(games) and slate_teams <= box_teams,
        "players": sorted(pool.values(), key=lambda p: (-(p["ovr"] or 0), p["name"])),
        "names": names,
        "entries": out_entries,
        "entry_count": len(entries),
        # Who has a lineup in is public before the lock; what it is is not.
        "entrants": sorted(entries, key=str.lower),
        "scoring": {**SCORING, "DD": DOUBLE_DOUBLE_BONUS, "TD": TRIPLE_DOUBLE_BONUS},
    }


@router.put("/api/pickem/{date}/entry")
def put_entry(date: str, body: EntryIn, info: dict = Depends(get_token_info)):
    date = _check_date(date)
    season, games = slate_games(date)
    if not games:
        raise HTTPException(status_code=404, detail="No games that day.")
    if lock_state(date, box_rows(season)):
        raise HTTPException(status_code=409, detail="Lineups for that day are locked.")
    lineup = {k.upper(): v for k, v in body.lineup.items() if v}
    pool = player_pool(games)
    errs = check_lineup(lineup, pool)
    if errs:
        raise HTTPException(status_code=422, detail=" ".join(errs))
    with _pickem_lock:
        data = _load(season)
        data.setdefault(date, {})[info["name"]] = {
            "lineup": {s: lineup[s] for s in SLOTS},
            "teams": {s: pool[lineup[s]]["team"] for s in SLOTS},
            "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        _save(season, data)
    log_write(info, f"pickem lineup {date}")
    return {"ok": True, "lineup": data[date][info["name"]]["lineup"]}


@router.delete("/api/pickem/{date}/entry")
def delete_entry(date: str, info: dict = Depends(get_token_info)):
    date = _check_date(date)
    season, games = slate_games(date)
    if games and lock_state(date, box_rows(season)):
        raise HTTPException(status_code=409, detail="Lineups for that day are locked.")
    with _pickem_lock:
        data = _load(season)
        if data.get(date, {}).pop(info["name"], None) is not None:
            _save(season, data)
    return {"ok": True}


def standings(season: str, today: Optional[str] = None) -> dict:
    """Daily results, weekly and season totals, over every locked day."""
    data = _load(season)
    bios = load_player_bios()
    rows = box_rows(season)
    days, weeks, totals = [], {}, {}
    last = last_regular_date(load_schedule(season).get("games", []))
    for date in sorted(data):
        _, games = slate_games(date)
        if not data[date] or not lock_state(date, rows):
            continue
        lines, box_teams = day_lines(rows, date, bios)
        slate_teams = {t for g in games for t in (g["away_team"], g["home_team"])}
        scores = {m: score_entry(e, lines)["total"] for m, e in data[date].items()}
        ranked = sorted(scores.items(), key=lambda x: -x[1])
        top = ranked[0][1] if ranked else 0
        days.append({"date": date, "final": slate_teams <= box_teams,
                     "winners": [m for m, s in ranked if s == top and top > 0],
                     "scores": [{"member": m, "total": s} for m, s in ranked]})
        wk = weeks.setdefault(week_of(date), {})
        for m, s in scores.items():
            wk[m] = round(wk.get(m, 0) + s, 2)
            if last and date > last:      # playoffs: no season total
                continue
            t = totals.setdefault(m, {"member": m, "total": 0.0, "days": 0, "day_wins": 0, "best": 0.0})
            t["total"] = round(t["total"] + s, 2)
            t["days"] += 1
            t["best"] = max(t["best"], s)
            if m in days[-1]["winners"]:
                t["day_wins"] += 1
    return {
        "season": season,
        "prizes": PRIZES,
        "season_totals": sorted(totals.values(), key=lambda t: -t["total"]),
        "weeks": [{"week_of": w, "scores": [{"member": m, "total": s}
                                            for m, s in sorted(v.items(), key=lambda x: -x[1])]}
                  for w, v in sorted(weeks.items(), reverse=True)],
        "days": list(reversed(days)),
    }


@router.post("/api/pickem/{date}/reopen")
def reopen_day(date: str, info: dict = Depends(require_any_role("streamer", "bod"))):
    """Reopen a day a non-game stream locked. Streamers and the board."""
    date = _check_date(date)
    reopen(date, info["name"])
    log_write(info, f"pickem reopen {date}")
    return {"ok": True}


def season_over(season: str, st: dict) -> bool:
    """The last regular-season day has passed and every day up to it is final."""
    last = last_regular_date(load_schedule(season).get("games", []))
    if not last or game_day(stream_status(), league_now().date().isoformat()) <= last:
        return False
    return all(d["final"] for d in st["days"] if d["date"] <= last)


def settle(season: str) -> list[dict]:
    """Pay every prize that is due and not yet paid. Returns the lines paid."""
    if not wallet.enabled("pickem"):
        return []
    st = standings(season)
    due = []
    if PRIZES["day"]:
        for d in st["days"]:
            if d["final"]:
                for m in d["winners"]:
                    due.append({"member": m, "delta": PRIZES["day"], "kind": "pickem",
                                "reason": f"Pick'em: won {d['date']}", "ref": f"pickem:day:{d['date']}:{m}"})
    totals = st["season_totals"]
    if PRIZES["season"] and totals and totals[0]["total"] > 0 and season_over(season, st):
        top = totals[0]["total"]
        for t in totals:
            if t["total"] == top:
                due.append({"member": t["member"], "delta": PRIZES["season"], "kind": "pickem",
                            "reason": f"Pick'em: won the {season} season",
                            "ref": f"pickem:season:{season}:{t['member']}"})
    if not due:
        return []
    # Held across the check and the post, so two settles can't both pay.
    with wallet.lock:
        paid = {r.get("ref") for r in wallet.read_ledger() if r.get("kind") == "pickem"}
        lines = [ln for ln in due if ln["ref"] not in paid]
        if lines:
            wallet.post(lines)
    if lines:
        announce(season, st, lines)
    return lines


# ── Discord ──────────────────────────────────────────────────────────────────

def _post_discord(embed: dict) -> None:
    """The bets channel. Its own function so tests can catch what is sent."""
    from .bets import _discord_post_bet
    _discord_post_bet(embed)


def _nby(n: float) -> str:
    return f"NB¥{n:,.0f}"


def _who(members: list[str]) -> str:
    names = [f"**{m}**" for m in members]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def announce(season: str, st: dict, lines: list[dict]) -> None:
    """Post what `settle()` just paid. Never raises: the payout already landed."""
    try:
        days = {d["date"]: d for d in st["days"]}
        bios = load_player_bios()
        rows = box_rows(season)
        data = _load(season)
        for date in sorted({ln["ref"].split(":")[2] for ln in lines if ln["ref"].startswith("pickem:day:")}):
            _post_discord(day_embed(date, days[date], data.get(date, {}), day_lines(rows, date, bios)[0], bios))
        if any(ln["ref"].startswith("pickem:season:") for ln in lines):
            _post_discord(season_embed(season, st))
    except Exception as e:  # noqa: BLE001
        logger.warning("pickem announce failed: %s", e)


def day_embed(date: str, day: dict, entries: dict, lines: dict, bios: dict) -> dict:
    winners, scores = day["winners"], day["scores"]
    top = scores[0]["total"]
    label = Date.fromisoformat(date).strftime("%a, %b %-d")
    head = (f"{_who(winners)} wins with **{top:.1f}** (+{_nby(PRIZES['day'])})" if len(winners) == 1
            else f"{_who(winners)} tie at **{top:.1f}** (+{_nby(PRIZES['day'])} each)")
    rest = [s for s in scores if s["member"] not in winners][:3]
    board = " · ".join(f"{s['member']} {s['total']:.1f}" for s in rest)
    parts = [head]
    if board:
        parts.append(f"Next: {board}")
    for m in winners:
        sc = score_entry(entries[m], lines)["slots"]
        picks = " · ".join(
            f"{'6th' if s == '6TH' else s} {player_name((bios.get(v['slug']) or {}).get('name', v['slug']))} {v['fp']:.1f}"
            for s, v in sc.items())
        parts.append(f"{'Winning lineup' if len(winners) == 1 else m}: {picks}")
    parts.append(f"{len(scores)} lineup{'s' if len(scores) != 1 else ''} · "
                 f"[Full scores](https://nbn.today/bet/?date={date}#pickem)")
    return {"title": f"🎯  Pick'em — {label}", "description": "\n\n".join(parts), "color": 0x3498db}


def season_embed(season: str, st: dict) -> dict:
    totals = st["season_totals"]
    top = totals[0]["total"]
    winners = [t for t in totals if t["total"] == top]
    head = (f"{_who([t['member'] for t in winners])} {'wins' if len(winners) == 1 else 'share'} the {season} season "
            f"with **{top:,.1f}** points (+{_nby(PRIZES['season'])}{'' if len(winners) == 1 else ' each'})")
    plural = lambda n, word: f"{n} {word}{'' if n == 1 else 's'}"
    detail = "\n".join(
        (f"{w['member']}: " if len(winners) > 1 else "")
        + f"{plural(w['days'], 'day')} played, {plural(w['day_wins'], 'day win')}, best day {w['best']:.1f}"
        for w in winners)
    rest = [t for t in totals if t["total"] != top][:4]
    board = "\n".join(f"{i}. {t['member']} {t['total']:,.1f}" for i, t in enumerate(rest, len(winners) + 1))
    parts = [head, detail] + ([board] if board else []) + ["[Standings](https://nbn.today/bet/#pickem)"]
    return {"title": f"🏆  Pick'em season champion — {season}", "description": "\n\n".join(parts), "color": 0xf1c40f}


def settle_quietly(season: str) -> None:
    """For callers whose own work must not fail on a payout (the box score
    commit, a standings read)."""
    try:
        settle(season)
    except Exception as e:  # noqa: BLE001
        logger.warning("pickem settle failed for %s: %s", season, e)


@router.get("/api/pickem")
def get_standings(season: Optional[str] = None):
    season = season or season_clock.current_season()
    settle_quietly(season)
    return standings(season)
