"""A daily record of where every team sat, so the question can be asked later.

Every cap figure the site shows is *now*. There is no history of where a team
sat, which costs three things at once:

- § 7.3's second-apron pick freeze needs a four-year lookback on apron position.
  Nothing was banking that time, so the freeze was not "blocked until 2029" —
  it was blocked until four years after someone started recording. This starts
  the clock.
- "When did this team cross the first apron" is unanswerable on a team page.
- It is the same forensic material the edit log (`routers/audit.py`) wants,
  from the other end: that one says who changed a figure, this one says what
  the figure was on a given day.

Consistent with the standing rule to snapshot state *at* the moment it is true
rather than reconstructing it later by replaying the ledger — a reconstruction
would inherit every gap in the backfilled ledger, and the ledger does not carry
the roster CSV edits that move these figures anyway.

Storage is `cap-history.jsonl` in NBS_DATA_DIR: one line per team per
day, append-only, never rewritten. It sits at the data-dir root rather than
under `derived/` because the build cannot regenerate it — it is an observation,
not an aggregate — so `nbs-snapshot.timer` backs it up with the rest of the
league state.

Written by the daily timer (`snapshot_cap_history.py`), readable at
`GET /api/cap-history`.

The routes are `/api/cap-history*` and not `/api/team-state/history` on purpose:
`roster_picks.py` already owns `GET /api/team-state/{team}`, which would capture
a `history` path segment as a team name depending on router include order. A
separate prefix cannot collide however the routers are ordered.
"""

import csv
import json
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from .auth import require_role
from .players import _display_name, player_bios_shared
from .constants import CAP_LEVELS_FILE, DATA_DIR, DERIVED_DIR, VALID_TEAMS, logger
from .roster_picks import get_season_state, load_team_state
from .storage import _current_league_year, _load_json, _parse_dollar, read_csv
from . import season_calendar
from .league_time import league_today_str
from .transactions import (_compute_team_salary, _compute_team_salary_ex_holds,
                           _draft_rights_hold, _draft_rights_hold_due,
                            _is_standard_roster_slot, _real_empty_roster_charge)

router = APIRouter()

HISTORY_FILE = DATA_DIR / "cap-history.jsonl"


def _cap_levels_for(season: str, levels: Optional[dict] = None) -> dict:
    """`levels` is the whole cap-levels record, when the caller already holds
    one (fair value prices a past day on the record as it stood that day)."""
    levels = (_load_json(CAP_LEVELS_FILE, {}) if levels is None else levels).get(season, {})
    # 27-28 onward are on file with cap/apron1/apron2 all literally 0 — the
    # committee figures have not been entered yet. A 0 threshold is "unknown",
    # not "every team is over it", so it is normalised to None here; the rest of
    # the codebase makes the same reading (§ 3.11 skips its max-salary check on
    # a 0 cap rather than miscalculating).
    return {k: (levels.get(k) or None) for k in ("cap", "apron1", "apron2")}


def _apron_position(salary_ex_holds: int, levels: dict) -> Optional[str]:
    """Which apron tier a team sits in, on the same basis the validators use:
    Team Salary excluding free-agent holds (§ 1.3). None when under the first
    apron *or* when the thresholds for that season aren't known yet."""
    if levels["apron2"] is not None and salary_ex_holds >= levels["apron2"]:
        return "second_apron"
    if levels["apron1"] is not None and salary_ex_holds >= levels["apron1"]:
        return "first_apron"
    return None


def _roster_counts(team: str, bios: dict, season: Optional[str] = None) -> dict:
    path = DATA_DIR / f"{team.lower()}-roster.csv"
    if not path.exists():
        return {"roster": 0, "two_way": 0, "fa_holds": 0}
    _, rows = read_csv(path)
    standard = two_way = fa_holds = 0
    for row in rows:
        bio = bios.get((row.get("SLUG") or "").strip(), {})
        bio_type = bio.get("type", "")
        if bio_type == "two-way":
            two_way += 1
        # draft-rights (held, unsigned pick) and dead (cap hit, no player) are
        # roster CSV rows but occupy no standard slot — same exemption the
        # roster page's own count uses (_is_standard_roster_slot). Missing
        # this counted an unsigned pick's draft rights as a live body, which
        # is how a 15-man SAS roster with one held pick showed as 16/15.
        elif _is_standard_roster_slot(bio_type):
            standard += 1
            # A team's own UFA/RFA stays on the roster as a hold and is in
            # `standard` above. Counted separately so the rosters committee
            # board can show the roster without them. Display only: every
            # rule still reads `roster`.
            if season and (bio.get("cap_holds") or {}).get(season) in ("UFA", "RFA"):
                fa_holds += 1
    return {"roster": standard, "two_way": two_way, "fa_holds": fa_holds}


PLAYER_SEASONS_CSV = DERIVED_DIR / "players" / "player_seasons.csv"
_games_cache: tuple = (None, {})   # ((path, mtime, season), {slug: games})


def season_games(season: str) -> dict[str, int]:
    """slug -> regular-season games played in `season`, summed over teams (a
    traded player has one § 2.2 limit). One season is kept, until the next build."""
    global _games_cache
    try:
        key = (str(PLAYER_SEASONS_CSV), PLAYER_SEASONS_CSV.stat().st_mtime_ns, season)
    except FileNotFoundError:
        return {}
    cached = _games_cache
    if cached[0] == key:
        return cached[1]
    games: dict[str, int] = {}
    with PLAYER_SEASONS_CSV.open(newline="") as fh:
        for r in csv.DictReader(fh):
            if r.get("SEASON") == season and r.get("SLUG"):
                games[r["SLUG"]] = games.get(r["SLUG"], 0) + int(float(r.get("G") or 0))
    _games_cache = (key, games)
    return games


def two_way_games(team: str, bios: dict, season: str) -> list[dict]:
    """Each two-way player on the team with the games he has played, most
    first, for § 2.2's 50-game limit."""
    path = DATA_DIR / f"{team.lower()}-roster.csv"
    if not path.exists():
        return []
    games = season_games(season)
    out = []
    for row in read_csv(path)[1]:
        slug = (row.get("SLUG") or "").strip()
        bio = bios.get(slug) or {}
        if bio.get("type") == "two-way":
            out.append({"slug": slug, "name": _display_name(bio.get("name") or slug),
                        "games": games.get(slug, 0)})
    return sorted(out, key=lambda p: (-p["games"], p["slug"]))


def _draft_rights(team: str, bios: dict, season: Optional[str] = None) -> list[dict]:
    """The team's unsigned draft rights, with any stash on record and the § 7.1
    hold each one carries in `season` (0 for none, None when one is due but the
    draft has no rookie scale on file to price it). The hold is already inside
    `salary` and `holds`; it is listed so pages adding up a roster themselves
    use this figure and don't price it again. `cap-health.js` reads this to flag a pick left unsigned past the
    § 7.1 deadline with no stash, and a § 7.1 stash from an earlier season."""
    path = DATA_DIR / f"{team.lower()}-roster.csv"
    if not path.exists():
        return []
    _, rows = read_csv(path)
    out = []
    for row in rows:
        slug = (row.get("SLUG") or "").strip()
        bio = bios.get(slug) or {}
        if bio.get("type") != "draft-rights":
            continue
        stash = bio.get("stash") or None
        out.append({
            "slug": slug,
            "name": _display_name(bio.get("name") or "") or slug,
            "draft_year": bio.get("draft_year"),
            "draft_round": bio.get("draft_round"),
            "stash": ({"basis": stash.get("basis"), "season": stash.get("season")}
                      if stash else None),
            "hold": ((_draft_rights_hold(bio, season) or None)
                     if season and _draft_rights_hold_due(bio, season) else 0),
        })
    return out


_NOT_MONEY_TYPES = {"draft-rights"}
_HOLD_TAGS = {"UFA", "RFA"}


def _payroll(team: str, bios: dict, season: str, roster: Optional[list[str]] = None,
             deadcap: Optional[list[dict]] = None) -> tuple[int, int]:
    """(payroll, dead cap): what the team actually pays this season.

    Not a cap figure, and not to be used as one. Cap math counts placeholders
    that cost nothing: a UFA/RFA hold, the hold on unsigned draft rights, a
    § 3.15 offer-sheet hold and the § 2.1a Empty Roster Charge. All four are
    left out here. Kept for the Front Office Ledger (`stats_build/finances.py`),
    which shows payroll as money spent. Dead cap is in the total, because it is
    money owed, and is also returned on its own so the ledger can show it.

    `roster` (slugs) and `deadcap` (the dead cap CSV's rows) replace reading
    the team's two files, for a caller pricing a day on what was true then.
    """
    payroll = dead = 0
    if roster is None:
        path = DATA_DIR / f"{team.lower()}-roster.csv"
        roster = [(r.get("SLUG") or "").strip() for r in read_csv(path)[1]] if path.exists() else []
    for slug in roster:
        bio = bios.get(slug, {})
        if bio.get("type") in _NOT_MONEY_TYPES:
            continue
        if (bio.get("cap_holds") or {}).get(season) in _HOLD_TAGS:
            continue
        payroll += _parse_dollar((bio.get("salaries") or {}).get(season, ""))
    if deadcap is None:
        dc_path = DATA_DIR / f"{team.lower()}-deadcap.csv"
        deadcap = read_csv(dc_path)[1] if dc_path.exists() else []
    for row in deadcap:
        dead += _parse_dollar(row.get(season, ""))
    return payroll + dead, dead


def build_rows(on_date: Optional[str] = None, season: Optional[str] = None,
               teams: Optional[list[str]] = None, bios: Optional[dict] = None) -> list[dict]:
    """One row per team for `on_date`. Pure — computes, writes nothing.

    `teams` narrows it to those teams (the homepage asks for one, not 30);
    `bios` lets a caller already holding the shared parse pass it in. It is
    read and never changed here.
    """
    on_date = on_date or league_today_str()
    season = season or _current_league_year()
    bios = player_bios_shared() if bios is None else bios
    state = load_team_state()
    levels = _cap_levels_for(season)
    # The full record, not the three thresholds `_cap_levels_for` narrows to —
    # the Empty Roster Charge is priced off `min_salary_scale`.
    all_levels = _load_json(CAP_LEVELS_FILE, {})
    in_season = season_calendar.is_regular_season(on_date)

    rows = []
    for team in sorted(VALID_TEAMS if teams is None else {t.upper() for t in teams} & VALID_TEAMS):
        raw = _compute_team_salary(team, bios, season)
        raw_ex_holds = _compute_team_salary_ex_holds(team, bios, season)
        ts = get_season_state(state, team, season)
        counts = _roster_counts(team, bios, season)
        # § 2.1a: a team below 12 standard players carries a real charge that
        # "counts toward the team's real guaranteed salary — including Hard Cap
        # and apron comparisons — exactly as a real player contract would". So
        # it belongs in both figures here, which are this team's actual books on
        # this date and not a projection of anything. Until 2026-09-19 it was in
        # neither, and a short-handed team's row read low by it; rows written
        # before that date are raw and cannot be corrected after the fact, which
        # is what `empty_roster_charge` below is for — it says how much of this
        # row's salary is the charge, so an old row is recognisable by its
        # absence rather than by silently differing.
        erc_deficiency, erc_charge = _real_empty_roster_charge(
            counts["roster"], season, all_levels)
        salary = raw + erc_charge
        ex_holds = raw_ex_holds + erc_charge
        payroll, dead_cap = _payroll(team, bios, season)
        rows.append({
            "date": on_date,
            "season": season,
            "team": team,
            "salary": salary,
            "salary_ex_holds": ex_holds,
            # The holds are the difference, and they are exactly what makes the
            # two figures diverge during free agency — worth storing resolved so
            # a reader never has to know which basis a chart is on. The charge
            # is in both and so cancels; taken off the raw pair to say that.
            "holds": raw - raw_ex_holds,
            "empty_roster_charge": erc_charge,
            "empty_roster_deficiency": erc_deficiency,
            # Money, not cap: no holds and no Empty Roster Charge (`_payroll`).
            # Rows before 2026-10-24 lack both fields.
            "payroll": payroll,
            "dead_cap": dead_cap,
            "cap": levels["cap"],
            "apron1": levels["apron1"],
            "apron2": levels["apron2"],
            "apron_position": _apron_position(ex_holds, levels),
            "hard_cap": ts.get("hard_cap"),
            "mle_used": ts.get("mle_used", 0),
            "mle_type": ts.get("mle_type"),
            "bae_used": ts.get("bae_used", False),
            **counts,
            # § 2.1's ceiling is 15 during the regular season and 20 outside it,
            # so a 16-man roster is a breach on one row and a trim owed on the
            # next. Stored per row so an old row keeps the reading of its day.
            "in_season": in_season,
            "draft_rights": _draft_rights(team, bios, season),
            "two_way_games": two_way_games(team, bios, season),
        })
    return rows


def recorded_dates() -> set[str]:
    return {e["date"] for e in read_history() if "date" in e}


def read_history(team: Optional[str] = None, since: Optional[str] = None,
                 until: Optional[str] = None) -> list[dict]:
    """Every recorded row, oldest first, optionally narrowed."""
    if not HISTORY_FILE.exists():
        return []
    out = []
    with HISTORY_FILE.open() as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw:
                continue
            try:
                entry = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if team and entry.get("team") != team.upper():
                continue
            if since and entry.get("date", "") < since:
                continue
            if until and entry.get("date", "") > until:
                continue
            out.append(entry)
    return out


def snapshot(on_date: Optional[str] = None, force: bool = False) -> dict:
    """Append today's rows. A second run on the same day is a no-op unless
    forced — the timer may fire twice after a reboot, and a duplicated day would
    quietly double-count in any chart built off this."""
    on_date = on_date or league_today_str()
    if not force and on_date in recorded_dates():
        return {"date": on_date, "written": 0, "skipped": "already recorded"}
    rows = build_rows(on_date)
    with HISTORY_FILE.open("a") as fh:
        for row in rows:
            # These two are for today's compliance read, not the time series:
            # a daily copy of every name adds nothing.
            row = {k: v for k, v in row.items() if k not in ("draft_rights", "two_way_games")}
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")
    logger.info("cap-history: recorded %d teams for %s", len(rows), on_date)
    return {"date": on_date, "written": len(rows)}


@router.get("/api/cap-history")
def get_cap_history(team: Optional[str] = None,
                           since: Optional[str] = None,
                           until: Optional[str] = None,
                           limit: int = Query(5000, ge=1, le=50000)):
    if team and team.upper() not in VALID_TEAMS:
        raise HTTPException(status_code=404, detail=f"Unknown team '{team}'")
    entries = read_history(team=team, since=since, until=until)
    return {"count": len(entries), "entries": entries[-limit:]}


@router.get("/api/cap-history/current")
def get_cap_history_current(season: Optional[str] = None):
    """What today's snapshot would record, computed live. Lets a page show the
    current point on the same basis as the history without waiting for the
    timer, and makes the timer's output checkable by eye."""
    return {"entries": build_rows(season=season)}


@router.post("/api/cap-history/snapshot")
def post_cap_history_snapshot(force: bool = False,
                             _: dict = Depends(require_role("rosters"))):
    return snapshot(force=force)
