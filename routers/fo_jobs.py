"""The front office notifications nothing triggers: reminders and daily digests.

`tick()` runs every minute on the notifier's thread. Once a day, from 9:30am ET,
it runs every job in `DAILY`, each on its own so one failure doesn't stop the
rest. A job does its work only when some team has its option on.

Three ways of not repeating:

- **Reminders** (`_remind`) go out once per mark. Only the tightest mark that
  applies is used, so a team that opts in late gets one reminder, not three.
- **Changes** (`_changes`) compare today's data with yesterday's. The first look
  only takes a baseline, so turning an option on never posts a backlog.
- **Roster limits** repeat weekly, or as soon as the problem changes.
- **Under the roster minimum** goes out when a team drops below 14, when the
  count changes, two days before each § 2.1 strike date, and once that date
  passes (naming the next one). After the last strike date it repeats weekly.
  It also goes out when a pending offer pauses the clock, and when it restarts.

`fo-notify-seen.json` holds the baselines. Only this thread touches it.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Callable, Optional

from . import fo_channels, fo_messages as m, fo_notify
from .constants import DATA_DIR, FA_OFFERS_FILE, ROSTER_MAX, ROSTER_MIN, ROSTER_OFFSEASON_MAX, TRANSACTIONS_FILE, TWO_WAY_GAME_LIMIT, TWO_WAY_MAX, logger
from .league_time import LEAGUE_TZ, league_now
from .storage import _current_league_year, _load_json, _load_json_shared, _save_json, _season_start, read_csv

SEEN_FILE = DATA_DIR / "fo-notify-seen.json"
RUN_AT = 9 * 60 + 30
YOUNG_MAX, VET_MIN = 24, 29      # same cut-offs as trade/index.html's wantsMatch
ROSTER_WARN_DAYS = 14
TWO_WAY_WARN_GAMES = 40          # same mark as the gold badge in teams/team.js
RATINGS_DAYS = 14
STRIKE_DAYS = (7, 14, 21)        # § 2.1: strikes 1, 2 and 3 weeks after a team drops under the minimum
STRIKE_WARN_DAYS = 2
SNAPSHOT_AT = "T23:40:00Z"       # nbn-cap-history.timer
# Clocks the league office moved: (team, day it dropped under) -> day the clock
# starts. Keyed by both, so a later shortfall isn't touched.
CLOCK_STARTS = {
    ("NOP", "2026-12-20"): "2026-12-26",   # signed Doug McDermott on the 26th; voided, he had retired
}
# The ledger types that can take a player off a roster.
_REMOVES = {"release", "trade", "void_player", "option", "renounce", "offer_sheet_decision"}


def _today() -> date:
    return league_now().date()


def _bios() -> dict:
    return _load_json_shared(DATA_DIR / "player-bios.json", {})


def _name(slug: str, bios: dict) -> str:
    from .discord_notify import _player_name
    return _player_name(slug, bios)


def _team_map() -> dict:
    from .players import _build_team_map
    return _build_team_map()


def _next_season(season: str) -> str:
    y = _season_start(season) + 1
    return f"{y % 100:02d}-{(y + 1) % 100:02d}"


# ── Reminders ─────────────────────────────────────────────────────────────────

def _mark(days: int, marks: tuple) -> Optional[int]:
    return next((x for x in sorted(marks) if 0 <= days <= x), None)


def _once(key: str, send: Callable[[], bool]) -> None:
    """Run `send` unless it already went out under this key."""
    if fo_notify.with_state(lambda s: key in (s.get("done") or {})):
        return
    if send():
        cutoff = (_today() - timedelta(days=60)).isoformat()

        def write(s):
            s["done"] = {k: v for k, v in (s.get("done") or {}).items() if v >= cutoff}
            s["done"][key] = _today().isoformat()
        fo_notify.with_state(write)


def _remind(event: str, what: str, days: int, marks: tuple, build: Callable[[str], Optional[dict]]) -> None:
    mark = _mark(days, marks)
    if mark is None:
        return
    for team in fo_notify.teams_wanting(event):
        message = build(team)
        if message:
            _once(f"{event}|{what}|{mark}|{team}", lambda: fo_notify.emit(team, event, message))


def trade_deadline() -> None:
    from .season_calendar import trade_deadline as deadline_for
    deadline = deadline_for(_current_league_year())
    if deadline:
        days = (date.fromisoformat(deadline) - _today()).days
        _remind("trade_deadline", deadline, days, (3, 1), lambda t: m.trade_deadline(days, deadline))


def qualifying_offers() -> None:
    from .txn.rules import _qo_status
    cur = _current_league_year()
    season = _next_season(cur)
    last_day = date(2000 + _season_start(season) % 100, 6, 30)
    days = (last_day - _today()).days
    if _mark(days, (7, 1)) is None:
        return
    bios, names = _bios(), {}
    for slug, team in _team_map().items():
        if _qo_status(bios.get(slug) or {}, season, cur) == "pending":
            names.setdefault(team, []).append(_name(slug, bios))
    _remind("qualifying_offers", season, days, (7, 1),
            lambda t: m.qualifying_offers_due(t, days, sorted(names[t])) if t in names else None)


def fa_holds() -> None:
    from .season_calendar import opening_night
    from .transactions import _lapsed_fa_holds
    season = _current_league_year()
    opening = opening_night(season)
    if not opening:
        return
    days = (date.fromisoformat(opening) - _today()).days
    if days < 1 or _mark(days, (7, 1)) is None:
        return
    bios, names = _bios(), {}
    for h in _lapsed_fa_holds(bios, season):
        names.setdefault(h["team"], []).append(_name(h["slug"], bios))
    _remind("fa_holds", season, days, (7, 1),
            lambda t: m.fa_holds_due(t, days, names[t]) if t in names else None)


def offer_sheets() -> None:
    from .transactions import _open_offer_sheets
    bios = _bios()
    for o in _open_offer_sheets():
        team = o.get("retaining_team")
        if not team or not o.get("deadline"):
            continue
        if 0 <= (date.fromisoformat(o["deadline"]) - _today()).days <= 1:
            message = m.offer_sheet_last_call(o["offering_team"], _name(o["player"], bios), o["deadline"])
            _once(f"offer_sheet|{o['id']}|{team}", lambda: fo_notify.emit(team, "offer_sheet", message))


def roster_problems(counts: dict, *, in_season: bool, days_to_opening: Optional[int]) -> list[str]:
    n, two_way = counts["roster"], counts["two_way"]
    signed = n - counts.get("fa_holds", 0)     # holds come off by themselves on opening night
    out = []
    if in_season and n > ROSTER_MAX:
        out.append(f"{n} players on the roster. The most allowed in season is {ROSTER_MAX}.")
    elif not in_season and n > ROSTER_OFFSEASON_MAX:
        out.append(f"{n} players on the roster. The most allowed in the offseason is {ROSTER_OFFSEASON_MAX}.")
    elif not in_season and signed > ROSTER_MAX and days_to_opening is not None \
            and 0 < days_to_opening <= ROSTER_WARN_DAYS:
        out.append(f"{signed} players signed. You have to be at {ROSTER_MAX} by opening night, "
                   f"in {days_to_opening} day{'s' if days_to_opening != 1 else ''}.")
    if two_way > TWO_WAY_MAX:
        out.append(f"{two_way} two-way players. The most allowed is {TWO_WAY_MAX}.")
    return out


def two_way_problems(players: list[dict]) -> list[tuple[str, str]]:
    """§ 2.2's game limit, as (key, sentence). The key names the player and the
    stage but not the count, so a team hears once per stage, not per game."""
    out = []
    convert = "Convert to a standard contract before playing them again."
    for p in players:
        n, name = p["games"], p["name"]
        if n > TWO_WAY_GAME_LIMIT:
            out.append((f"{p['slug']}:over", f"{name} has played {n} games on a two-way. "
                                             f"The most allowed is {TWO_WAY_GAME_LIMIT}. {convert}"))
        elif n == TWO_WAY_GAME_LIMIT:
            out.append((f"{p['slug']}:used", f"{name} has used all {TWO_WAY_GAME_LIMIT} two-way games. {convert}"))
        elif n >= TWO_WAY_WARN_GAMES:
            out.append((f"{p['slug']}:near", f"{name} has played {n} of the {TWO_WAY_GAME_LIMIT} games "
                                             "a two-way player gets."))
    return out


def short_since(team: str, rows: list[dict], ledger: list[dict], today: date) -> date:
    """The day a team now under the minimum dropped below it. `rows` is its cap
    history, oldest first. A snapshot files an evening move under the next day,
    so the ledger entry between the last full snapshot and the first short one
    gives the real date."""
    full = max((i for i, r in enumerate(rows) if r["roster"] >= ROSTER_MIN), default=None)
    if full is None:
        return date.fromisoformat(rows[0]["date"]) if rows else today
    first = rows[full + 1]["date"] if full + 1 < len(rows) else None
    after, until = rows[full]["date"] + SNAPSHOT_AT, first + SNAPSHOT_AT if first else "9"
    moves = [e["created_at"] for e in ledger
             if e.get("type") in _REMOVES and after < (e.get("created_at") or "") <= until
             and f'"{team}"' in json.dumps(e.get("details"))]
    if moves:
        return datetime.fromisoformat(max(moves).replace("Z", "+00:00")).astimezone(LEAGUE_TZ).date()
    return date.fromisoformat(first) if first else today


def _league_day(ts: str) -> date:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(LEAGUE_TZ).date()


def pending_spans(team: str, offers: list[dict], ledger: list[dict]) -> list[tuple[date, Optional[date]]]:
    """When the team had a standard-contract signing pending, as (first day, day
    it ended), None while it still is: FA offers, waiver claims and offer sheets."""
    spans = []
    for o in offers:
        if o["team"] != team or ((o.get("offer") or {}).get("contract") or {}).get("type") == "two-way":
            continue
        start = None
        for h in o.get("history") or []:
            if h["to"] == "submitted":
                start = start or h["ts"]
            elif start:                     # returned or voided
                spans.append((_league_day(start), _league_day(h["ts"])))
                start = None
        if start:                           # a decided offer still reads "submitted"; finalize archives it
            end = o.get("archived_at")
            spans.append((_league_day(start), _league_day(end) if end else None))

    ended, two_way = {}, set()              # claim, release or offer sheet id -> the day it was settled
    for e in ledger:
        d = e.get("details") or {}
        if e["type"] == "waiver_claim_withdraw":
            ended[d.get("claim_txn_id")] = _league_day(e["created_at"])
        elif e["type"] == "waiver_clear":
            ended[d.get("released_txn_id")] = _league_day(e["created_at"])
        elif e["type"] == "offer_sheet_decision":
            ended[d.get("offer_id")] = date.fromisoformat(e["date"])
        elif e["type"] == "release" and (d.get("_snapshot") or {}).get("type") == "two-way":
            two_way.add(e["id"])
    for e in ledger:
        d = e.get("details") or {}
        if e["type"] == "waiver_claim" and d.get("team") == team and d.get("released_txn_id") not in two_way:
            ends = [x for x in (ended.get(e["id"]), ended.get(d.get("released_txn_id"))) if x]
            spans.append((_league_day(e["created_at"]), min(ends, default=None)))
        elif (e["type"] == "offer_sheet" and d.get("offering_team") == team and not d.get("outcome")
              and (d.get("contract") or {}).get("type") != "two-way"):
            spans.append((date.fromisoformat(e["date"]), ended.get(e["id"])))
    return spans


def strike_clock(since: date, today: date, spans: list[tuple[date, Optional[date]]] = ()) -> tuple[Optional[int], int, bool]:
    """(days left to the next § 2.1 strike, days paused so far, paused now). The
    clock counts only the days with nothing pending. None once all three passed."""
    days = [since + timedelta(days=i) for i in range((today - since).days)]
    paused = sum(any(a <= d and (b is None or d < b) for a, b in spans) for d in days)
    ran = len(days) - paused
    left = next((n - ran for n in STRIKE_DAYS if n > ran), None)
    return left, paused, left is not None and any(a <= today and b is None for a, b in spans)


def roster_minimum() -> None:
    from .cap_history import _roster_counts, read_history
    teams = fo_notify.teams_wanting("roster_minimum")
    today, bios = _today(), _bios()
    told = fo_notify.with_state(lambda s: dict(s.get("roster_min") or {}))
    ledger = offers = None
    for team in teams:
        n = _roster_counts(team, bios)["roster"]
        if n >= ROSTER_MIN:
            told.pop(team, None)
            continue
        if ledger is None:
            ledger = _load_json(TRANSACTIONS_FILE, [])     # not the shared cache: that would keep it in memory
            offers = _load_json(FA_OFFERS_FILE, [])
        since = short_since(team, read_history(team), ledger, today)
        since = date.fromisoformat(CLOCK_STARTS.get((team, since.isoformat()), since.isoformat()))
        left, days_paused, paused = strike_clock(since, today, pending_spans(team, offers, ledger))
        strike = None if left is None else today + timedelta(days=left)
        soon = left is not None and left <= STRIKE_WARN_DAYS
        sig, last = f"{n}|paused|{left}" if paused else f"{n}|{strike}|{soon}", told.get(team)
        if not last or last["sig"] != sig or (today - date.fromisoformat(last["date"])).days >= 7:
            message = m.roster_minimum(team, n, ROSTER_MIN, since.isoformat(), strike and strike.isoformat(),
                                       days_paused, left if paused else None)
            if fo_notify.emit(team, "roster_minimum", message):
                told[team] = {"sig": sig, "date": today.isoformat()}

    def write(s):
        s["roster_min"] = told
    fo_notify.with_state(write)


def roster_limits() -> None:
    from .cap_history import _roster_counts, two_way_games
    from .season_calendar import is_regular_season, opening_night
    teams = fo_notify.teams_wanting("roster_limit")
    if not teams:
        return
    season, today, bios = _current_league_year(), _today(), _bios()
    opening = opening_night(season)
    days = (date.fromisoformat(opening) - today).days if opening else None
    told = fo_notify.with_state(lambda s: dict(s.get("roster") or {}))
    for team in teams:
        problems = roster_problems(_roster_counts(team, bios, season),
                                   in_season=is_regular_season(today.isoformat()), days_to_opening=days)
        last = told.get(team)
        # The countdown changes daily, so compare without the last clause.
        two_way = two_way_problems(two_way_games(team, bios, season))
        sig = "|".join([p.split(".")[0] for p in problems] + [key for key, _ in two_way])
        problems += [text for _, text in two_way]
        if not problems:
            told.pop(team, None)
        elif not last or last["sig"] != sig or (today - date.fromisoformat(last["date"])).days >= 7:
            if fo_notify.emit(team, "roster_limit", m.roster_limit(team, problems)):
                told[team] = {"sig": sig, "date": today.isoformat()}

    def write(s):
        s["roster"] = told
    fo_notify.with_state(write)


# ── Today's game ──────────────────────────────────────────────────────────────

def _todays_games() -> dict:
    """team -> today's fixture."""
    from .schedule import _load
    today, out = _today().isoformat(), {}
    for g in _load(_current_league_year()).get("games") or []:
        if g.get("date") == today:
            out.setdefault(g["home_team"], g)
            out.setdefault(g["away_team"], g)
    return out


def games_today() -> None:
    teams = fo_notify.teams_wanting("game_today")
    games = _todays_games() if teams else {}
    for team in teams:
        if team in games:
            fo_notify.emit(team, "game_today", m.game_today(team, games[team]))


def lineup_problems(settings: Optional[dict], roster: set, injuries: dict, name: Callable[[str], str]) -> list[str]:
    playing = [(row["slug"], int(row.get("minutes") or 0))
               for row in ((settings or {}).get("minutes") or {}).values()
               if row.get("slug") and int(row.get("minutes") or 0) > 0]
    if not playing:
        return ["You haven't set player minutes, so the streamer has nothing to enter."]
    out = []
    for slug, minutes in playing:
        hurt = injuries.get(slug) or {}
        if slug not in roster:
            out.append(f"{name(slug)} is set for {minutes} minutes but isn't on your roster.")
        elif hurt.get("status") == "Out":
            out.append(f"{name(slug)} is set for {minutes} minutes but is out ({hurt.get('injury')}, {hurt.get('duration')}).")
    return out


def lineups() -> None:
    from .coaching_settings import _roster_slugs, load_coaching_settings
    from .injuries import load_injuries
    teams = fo_notify.teams_wanting("lineup")
    games = _todays_games() if teams else {}
    teams = [t for t in teams if t in games]
    if not teams:
        return
    settings, injuries, bios = load_coaching_settings(), load_injuries().get("players") or {}, _bios()
    for team in teams:
        problems = lineup_problems(settings.get(team), set(_roster_slugs(team)), injuries, lambda s: _name(s, bios))
        if problems:
            fo_notify.emit(team, "lineup", m.lineup_problems(team, games[team], problems))


# ── What changed since the last look ──────────────────────────────────────────

def _ratings_now() -> dict:
    from .players import all_ratings_changes
    today = _today()
    since = (today - timedelta(days=RATINGS_DAYS)).isoformat()
    # Today's entry can still grow, so a change is reported the morning after.
    return {f"{e['slug']}|{e['date']}": 1 for e in all_ratings_changes()
            if since <= e["date"] < today.isoformat() and not e.get("ovr_stub")}


def _ratings_tell(old: dict, now: dict) -> None:
    from .players import all_ratings_changes
    fresh = set(now) - set(old)
    if not fresh:
        return
    bios, teams = _bios(), _team_map()
    entries = [{**e, "name": _name(e["slug"], bios)} for e in all_ratings_changes()
               if f"{e['slug']}|{e['date']}" in fresh]
    for team in fo_notify.teams_wanting("ratings"):
        mine = [e for e in entries if teams.get(e["slug"]) == team]
        if mine:
            fo_notify.emit(team, "ratings", m.ratings_changed(mine))
    for team in fo_notify.teams_wanting("watchlist"):
        watched = set(fo_notify.watchlist(team))
        mine = [e for e in entries if e["slug"] in watched and teams.get(e["slug"]) != team]
        if mine:
            fo_notify.emit(team, "watchlist",
                           m.watchlist([f"2K ratings: {x}" for x in m.rating_lines(mine)]))


def _awards_now() -> dict:
    from .player_of_week import all_seasons, due_posts
    return {pid: 1 for pid, *_ in due_posts(all_seasons(), {})}


def _awards_tell(old: dict, now: dict) -> None:
    from .player_of_week import all_seasons, due_posts, player_name
    if not set(now) - set(old):
        return
    lines: dict[str, list] = {}
    for pid, _season, kind, p in due_posts(all_seasons(), old):
        what = f"Player of the Week, week {p['week']}" if kind == "week" else f"Player of the Month, {p['label']}"
        for conf in ("east", "west"):
            if p[conf]:
                r = p[conf][0]
                lines.setdefault(r["team"], []).append(
                    f"**{player_name(r['player'])}**, {conf.title()} {what}: "
                    f"{r['pts']} pts, {r['reb']} reb, {r['ast']} ast, {r['w']}-{r['l']}")
    for team in fo_notify.teams_wanting("awards"):
        if team in lines:
            fo_notify.emit(team, "awards", m.player_award(lines[team]))


def _achievement_rows() -> dict:
    path = DATA_DIR / "derived" / "players" / "player-achievements.csv"
    if not path.exists():
        return {}
    season = _current_league_year()
    # DETAIL is left out of the key: some of them count upward every night.
    return {f"{r['SLUG']}|{r['KEY']}|{r['TYPE']}|{r['DATE']}": r
            for r in read_csv(path)[1] if r["SEASON"] == season}


def _achievements_now() -> dict:
    return {k: 1 for k in _achievement_rows()}


def _achievements_tell(old: dict, now: dict) -> None:
    fresh = set(now) - set(old)
    if not fresh:
        return
    defs_path = DATA_DIR / "derived" / "players" / "player-achievement-defs.csv"
    defs = {r["KEY"]: r["NAME"] for r in read_csv(defs_path)[1]} if defs_path.exists() else {}
    bios, teams, lines = _bios(), _team_map(), {}
    for key, r in _achievement_rows().items():
        if key in fresh:
            team = teams.get(r["SLUG"]) or r["TEAM"]
            lines.setdefault(team, []).append(
                f"**{_name(r['SLUG'], bios)}**, {defs.get(r['KEY'], r['KEY'])}" + (f": {r['DETAIL']}" if r["DETAIL"] else ""))
    for team in fo_notify.teams_wanting("achievements"):
        if team in lines:
            fo_notify.emit(team, "achievements", m.achievement(lines[team]))


def _pick_label(year, rnd, orig) -> str:
    return f"{year} {rnd} ({orig})"


def _picks_now() -> dict:
    from .roster_picks import _all_picks_flat
    out = {}
    for p in _all_picks_flat():
        leaves = sorted([x["team"], x.get("description") or ""] for x in p.get("leaves") or [])
        out[f"{p['year']}|{p['round']}|{p['orig']}"] = [p.get("owner") or "?", leaves]
    return out


def _picks_tell(old: dict, now: dict) -> None:
    lines: dict[str, list] = {}
    for key, (owner, leaves) in now.items():
        if key not in old or old[key] == [owner, leaves]:
            continue
        was, was_leaves = old[key]
        label = _pick_label(*key.split("|"))
        if was != owner:
            text = f"**{label}**: {was.replace('|', ' or ')} → {owner.replace('|', ' or ')}"
        else:
            text = f"**{label}**: new terms. " + "; ".join(f"{t} {d}".strip() for t, d in leaves)
        for team in {t for t, _ in [*leaves, *was_leaves]} | set(owner.split("|")) | set(was.split("|")):
            lines.setdefault(team, []).append(text)
    for team in fo_notify.teams_wanting("picks"):
        if team in lines:
            fo_notify.emit(team, "picks", m.picks_changed(team, lines[team]))


def _listings() -> dict:
    """key -> (team, kind, entry) for everything on the trade block."""
    from .roster_picks import load_trading_block
    out = {}
    for team, block in load_trading_block().items():
        for e in block.get("players") or []:
            out[f"{team}|player|{e['player']}"] = (team, "player", e)
        for e in block.get("picks") or []:
            out[f"{team}|pick|{e.get('year')}|{e.get('round')}|{e.get('team')}"] = (team, "pick", e)
    return out


def _block_now() -> dict:
    return {k: 1 for k in _listings()}


def _name_key(name: str) -> str:
    return " ".join("".join(c for c in name.lower() if c not in "'’.").split())


def fits(motive: Optional[dict], kind: str, facts: dict) -> bool:
    """The trade page's own "Fits what you want" test (`wantsMatch`)."""
    positions = (motive or {}).get("wants_positions") or []
    assets = (motive or {}).get("wants_assets") or []
    if kind == "pick":
        return "picks" in assets
    test = {"young": facts.get("age") is not None and facts["age"] <= YOUNG_MAX,
            "vets": facts.get("age") is not None and facts["age"] >= VET_MIN,
            "expiring": facts.get("years_left") == 1}
    kinds = [a for a in assets if a in test]
    if not positions and not kinds:
        return False
    if positions and not set(facts.get("pos") or []) & set(positions):
        return False
    return not kinds or any(test[a] for a in kinds)


def _facts(slug: Optional[str], bios: dict) -> dict:
    bio = bios.get(slug) or {}
    season, holds, today = _current_league_year(), bio.get("cap_holds") or {}, _today()
    years = [y for y, amount in (bio.get("salaries") or {}).items()
             if amount and holds.get(y) not in ("UFA", "RFA") and _season_start(y) >= _season_start(season)]
    try:
        born = date.fromisoformat(bio.get("dob") or "")
        age = today.year - born.year - ((today.month, today.day) < (born.month, born.day))
    except ValueError:
        age = None
    return {"slug": slug, "pos": bio.get("pos") or [], "age": age, "years_left": len(years)}


def _block_tell(old: dict, now: dict) -> None:
    from .roster_picks import load_trading_block
    fresh = {k: v for k, v in _listings().items() if k in now and k not in old}
    if not fresh:
        return
    bios = _bios()
    by_name = {_name_key(_name(s, bios)): s for s in _team_map()}
    items = []
    for team, kind, e in fresh.values():
        if kind == "pick":
            items.append((team, kind, {}, f"**{_pick_label(e['year'], e['round'], e['team'])}**, listed by {team}"))
            continue
        facts = _facts(by_name.get(_name_key(e["player"])), bios)
        bits = ["/".join(facts["pos"]), f"{facts['age']} years old" if facts["age"] else "",
                "shopping" if e.get("stance") == "shopping" else "listening to offers"]
        items.append((team, kind, facts, f"**{e['player']}** ({team}), " + ", ".join(b for b in bits if b)))
    block = load_trading_block()
    for team in fo_notify.teams_wanting("block_matches"):
        motive = (block.get(team) or {}).get("motive")
        lines = [text for t, kind, facts, text in items if t != team and fits(motive, kind, facts)]
        if lines:
            fo_notify.emit(team, "block_matches", m.block_matches(lines))
    for team in fo_notify.teams_wanting("watchlist"):
        watched = set(fo_notify.watchlist(team))
        lines = [f"On the trade block: {text}" for t, _, facts, text in items if t != team and facts.get("slug") in watched]
        if lines:
            fo_notify.emit(team, "watchlist", m.watchlist(lines))


# job -> (the options that need it, today's keys, what to say about the new ones)
CHANGES = {
    "ratings": (("ratings", "watchlist"), _ratings_now, _ratings_tell),
    "awards": (("awards",), _awards_now, _awards_tell),
    "achievements": (("achievements",), _achievements_now, _achievements_tell),
    "picks": (("picks",), _picks_now, _picks_tell),
    "block": (("block_matches", "watchlist"), _block_now, _block_tell),
}


def _wanted(events: tuple) -> bool:
    return any(fo_notify.teams_wanting(e) for e in events)


def _changes(job: str) -> None:
    events, snapshot, tell = CHANGES[job]
    seen = _load_json(SEEN_FILE, {})
    if not _wanted(events):
        if seen.pop(job, None) is not None:
            _save_json(SEEN_FILE, seen)
        return
    old, now = seen.get(job), snapshot()
    # Saved before telling: a failure part way loses a line, it doesn't repeat one.
    _save_json(SEEN_FILE, {**seen, job: now})
    if old is not None:
        tell(old, now)


def baseline_new() -> None:
    """Take a first look for any option somebody has just turned on."""
    seen = _load_json(SEEN_FILE, {})
    for job, (events, snapshot, _) in CHANGES.items():
        if job not in seen and _wanted(events):
            _guard(f"baseline {job}", lambda: _save_json(
                SEEN_FILE, {**_load_json(SEEN_FILE, {}), job: snapshot()}))


def block_reminders() -> None:
    """Also sends the inbox nudge: the timer that was meant to run this daily
    was never installed on the server. A second run the same week does nothing."""
    if fo_channels.TRIAL:       # it reaches every team's inbox, so it waits for launch
        return
    from .tradeblock_nudge import sweep_tradeblock_nudges
    sweep_tradeblock_nudges()


DAILY: dict[str, Callable[[], None]] = {
    "trade_deadline": trade_deadline,
    "qualifying_offers": qualifying_offers,
    "fa_holds": fa_holds,
    "offer_sheets": offer_sheets,
    "roster_minimum": roster_minimum,
    "roster_limits": roster_limits,
    "games_today": games_today,
    "lineups": lineups,
    **{job: (lambda j=job: _changes(j)) for job in CHANGES},
    "block_reminders": block_reminders,
}


def _guard(what: str, fn: Callable[[], None]) -> None:
    try:
        fn()
    except Exception as exc:
        logger.warning("fo_jobs: %s failed: %s", what, exc)


def tick() -> None:
    now = league_now()
    today = now.date().isoformat()
    if now.hour * 60 + now.minute >= RUN_AT:
        for name, job in DAILY.items():
            def claim(s, name=name):
                ran = s.setdefault("daily", {})
                if ran.get(name) == today:
                    return False
                ran[name] = today
                return True
            if fo_notify.with_state(claim):
                _guard(name, job)
    _guard("baselines", baseline_new)
