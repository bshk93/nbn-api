"""Card game engine: two lineups of five trading cards play one game.

Give it two lists of five cards and a seed, and it plays a full game one
possession at a time and returns the box score. `POST /api/cards/game` plays
one for the test page (`/cards/game/`): public, read-only, no storage.

**A card's player is his season.** Each card is (season, team, slug, tier),
and the player plays like his real stat line for that team that season:
how often he ends a possession, his shot mix, his 2P/3P/FT percentages, how
often he draws a shooting foul or turns it over, and his per-minute rebounds,
assists, steals, blocks and fouls. Shooting percentages are shrunk toward the
season's league average (SHRINK), so a 5-for-8 three-point season doesn't make
a sharpshooter.

**One possession.** The offence picks who ends it, weighted by each player's
usage. That player turns it over, draws a two-shot foul, or shoots, in his real
proportions. A miss is rebounded by either side, weighted by the five
offensive-rebound rates against the five defensive-rebound rates, so an
offensive board keeps the possession alive. TEAM_REB of them go to nobody,
as team rebounds do in a real box score.

**Defence** is each card's DBPM from `player-value.csv`: points per 100
possessions he saves against an average player. A five's DBPMs add up to what
the five saves as a unit, so the offence's shooting is scaled down by that
share of a league-average offence's points. DBPM is shrunk toward 0 for a
short season (DBPM_SHRINK minutes). Steals and blocks decide who is credited
with a turnover or a miss, not how many there are, because DBPM already
counts them. Defensive rebounding still holds the offence to one shot.

**Fit matters.** Five players who all need the ball can't all have it. The
engine adds up each player's natural usage share. Past 100%, the stars share
the ball and get a small efficiency lift (fewer, better shots). Under 100%, role
players are forced to create, and everyone's shooting drops (USAGE_*). A
lineup's passing also helps: more assists per minute than an average five
means better shots, and fewer means worse (PASS_EFFECT).

**Rarity** is a flat boost to a card's efficiency: shooting percentages and
its rebound, assist, steal and block rates go up, and its turnover rate goes
down, by TIER_BOOST. His DBPM goes up by TIER_DBPM times the same share. Big enough to matter, small enough that a good Base
card beats a bad Gold.

**Length.** Possessions per team come from league pace. Each player is
measured against his own season's league, and the game is played at the pace
and scoring of the season most of the ten cards are from. Each side plays five men for 48
minutes: there is no bench, and nobody fouls out. A tie goes to five-minute
overtimes.
"""
from __future__ import annotations

import csv
import math
import random
import threading
from collections import Counter
from dataclasses import dataclass, field
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from . import cards
from .constants import DERIVED_DIR

router = APIRouter()

PLAYER_SEASONS_CSV = DERIVED_DIR / "players" / "player_seasons.csv"
PLAYER_VALUE_CSV = DERIVED_DIR / "players" / "player-value.csv"

TIERS = ("base", "silver", "gold", "moment")
TIER_BOOST = {"base": 0.0, "silver": 0.03, "gold": 0.06, "moment": 0.08}

# Made-up attempts at league average added to each player's real ones.
SHRINK = {"p2": 100, "p3": 150, "ft": 50, "three_rate": 50}

USAGE_PENALTY = 0.12   # shooting lost per unit of ln(natural usage / 100%) under 100%
USAGE_BONUS = 0.04     # shooting gained per unit over 100%
USAGE_CAP = 0.06       # most either way can move shooting
PASS_EFFECT = 0.025    # shooting gained per unit of ln(team assists / average five)
DBPM_SHRINK = 500      # made-up minutes at DBPM 0 added to each player's real ones
TIER_DBPM = 10         # DBPM added per unit of TIER_BOOST (Gold: +0.6)
TEAM_REB = 0.10       # share of rebounds that go to the team, not a player, as in a
                       # real box score (out of bounds, a deflection, the last second)
AND_ONE = 0.06         # share of made twos and threes that come with a free throw


def _num(v) -> float:
    try:
        return float(v or 0)
    except ValueError:
        return 0.0


@dataclass
class League:
    """One season's league averages, per player-minute where it's a rate."""
    season: str
    p2: float
    p3: float
    ft: float
    three_rate: float
    ortg: float      # points per 100 possessions
    usage: float     # possessions ended per minute
    oreb: float
    dreb: float
    ast: float
    stl: float
    blk: float
    pace: float      # possessions per team per 48 minutes
    ast_per_fgm: float
    stl_per_tov: float
    blk_per_2pa: float


@dataclass
class Player:
    slug: str
    name: str
    team: str
    season: str
    tier: str
    usage: float
    three_rate: float
    foul_rate: float   # share of possessions ended that are a two-shot trip
    tov_rate: float    # share of possessions ended that are a turnover
    p2: float
    p3: float
    ft: float
    oreb: float
    dreb: float
    ast: float
    stl: float
    blk: float
    pf: float
    dbpm: float
    box: dict = field(default_factory=dict)


def _shrunk(made, att, avg, k) -> float:
    return (made + avg * k) / (att + k)


def league(rows: list[dict], season: str) -> League:
    """League averages from every player row of one season."""
    t = {k: 0.0 for k in ("MIN", "PTS", "FGM", "FGA", "3PM", "3PA", "FTM", "FTA", "TOV",
                           "OREB", "REB", "AST", "STL", "BLK")}
    for r in rows:
        if r["SEASON"] == season:
            for k in t:
                t[k] += _num(r[k])
    if not t["MIN"]:
        raise ValueError(f"no stats for {season}")
    used = t["FGA"] + 0.44 * t["FTA"] + t["TOV"]
    team_minutes = t["MIN"] / 5
    fg2a, fg2m = t["FGA"] - t["3PA"], t["FGM"] - t["3PM"]
    return League(
        season=season,
        p2=fg2m / fg2a,
        p3=t["3PM"] / t["3PA"],
        ft=t["FTM"] / t["FTA"],
        three_rate=t["3PA"] / t["FGA"],
        ortg=100 * t["PTS"] / (used - t["OREB"]),
        usage=used / t["MIN"],
        oreb=t["OREB"] / t["MIN"],
        dreb=(t["REB"] - t["OREB"]) / t["MIN"],
        ast=t["AST"] / t["MIN"],
        stl=t["STL"] / t["MIN"],
        blk=t["BLK"] / t["MIN"],
        pace=(used - t["OREB"]) / team_minutes * 48,
        ast_per_fgm=t["AST"] / t["FGM"],
        stl_per_tov=t["STL"] / t["TOV"],
        blk_per_2pa=t["BLK"] / fg2a,
    )


def player(row: dict, lg: League, tier: str = "base", dbpm: float = 0.0) -> Player:
    """One card's player, from his real season row for that team."""
    if tier not in TIERS:
        raise ValueError(f"unknown tier {tier!r}")
    b = TIER_BOOST[tier]
    m = max(_num(row["MIN"]), 1.0)
    fga, fta, tov = _num(row["FGA"]), _num(row["FTA"]), _num(row["TOV"])
    tpa, tpm = _num(row["3PA"]), _num(row["3PM"])
    used = fga + 0.44 * fta + tov
    if used <= 0:
        used, fga = 1.0, 1.0
    fg2a, fg2m = fga - tpa, _num(row["FGM"]) - tpm
    p2 = _shrunk(fg2m, fg2a, lg.p2, SHRINK["p2"])
    p3 = _shrunk(tpm, tpa, lg.p3, SHRINK["p3"])
    ft = _shrunk(_num(row["FTM"]), fta, lg.ft, SHRINK["ft"])
    return Player(
        slug=row["SLUG"], name=row["PLAYER"], team=row["TEAM"], season=row["SEASON"], tier=tier,
        usage=used / m,
        three_rate=_shrunk(tpa, fga, lg.three_rate, SHRINK["three_rate"]),
        foul_rate=0.44 * fta / used,
        tov_rate=tov / used * (1 - b),
        p2=min(p2 * (1 + b), 0.75),
        p3=min(p3 * (1 + b), 0.55),
        ft=min(ft * (1 + b), 0.97),
        oreb=_num(row["OREB"]) / m * (1 + b),
        dreb=(_num(row["REB"]) - _num(row["OREB"])) / m * (1 + b),
        ast=_num(row["AST"]) / m * (1 + b),
        stl=_num(row["STL"]) / m * (1 + b),
        blk=_num(row["BLK"]) / m * (1 + b),
        pf=_num(row["PF"]) / m,
        dbpm=dbpm * m / (m + DBPM_SHRINK) + TIER_DBPM * b,
    )


class Seasons:
    """The season rows and league averages, read once. Small: one row per
    player per team per season."""

    def __init__(self, path=PLAYER_SEASONS_CSV, value_path=PLAYER_VALUE_CSV):
        keep = ("PLAYER", "SLUG", "SEASON", "TEAM", "G", "MIN", "PTS", *BOX_KEYS[1:])
        with open(path, newline="") as f:
            self.rows = [{k: r[k] for k in keep} for r in csv.DictReader(f) if r.get("SLUG")]
        self.dbpm: dict[tuple, float] = {}
        try:
            with open(value_path, newline="") as f:
                for r in csv.DictReader(f):
                    if r.get("TYPE", "REG") == "REG":
                        self.dbpm[(r["SEASON"], r["TEAM"], r["SLUG"])] = _num(r["DBPM"])
        except FileNotFoundError:
            pass
        self._leagues: dict[str, League] = {}
        self._index = {(r["SEASON"], r["TEAM"], r["SLUG"]): r for r in self.rows}

    def league(self, season: str) -> League:
        if season not in self._leagues:
            self._leagues[season] = league(self.rows, season)
        return self._leagues[season]

    def card(self, season: str, team: str, slug: str, tier: str = "base") -> Player:
        row = self._index.get((season, team, slug))
        if row is None and tier == "moment":   # a moment's team can be a playoff stint
            row = next((r for r in self.rows if r["SEASON"] == season and r["SLUG"] == slug), None)
        if row is None:
            raise KeyError(f"no {season} {team} row for {slug}")
        return player(row, self.league(season), tier, self.dbpm.get((season, team, slug), 0.0))


BOX_KEYS = ("PTS", "FGM", "FGA", "3PM", "3PA", "FTM", "FTA", "OREB", "REB",
            "AST", "STL", "BLK", "TOV", "PF")


class _Side:
    def __init__(self, players: list[Player], lg: League):
        if len(players) != 5:
            raise ValueError("a lineup is five cards")
        if len({p.slug for p in players}) != 5:
            raise ValueError("the same player twice")
        self.players = players
        for p in players:
            p.box = {k: 0 for k in BOX_KEYS}
        natural = sum(p.usage for p in players) / (5 * lg.usage)
        x = math.log(natural)
        fit = USAGE_BONUS * x if x > 0 else USAGE_PENALTY * x
        passing = math.log(max(sum(p.ast for p in players), 1e-6) / (5 * lg.ast))
        self.fit = max(-USAGE_CAP, min(USAGE_CAP, fit))
        self.pass_mod = PASS_EFFECT * passing
        self.shooting = 1 + self.fit + self.pass_mod
        self.natural_usage = natural
        self.stl = sum(p.stl for p in players)
        self.blk = sum(p.blk for p in players)
        self.dbpm = sum(p.dbpm for p in players)
        self.oreb = sum(p.oreb for p in players)
        self.dreb = sum(p.dreb for p in players)
        self.score = 0


def _pick(rng: random.Random, players, weight, exclude=None):
    pool = [p for p in players if p is not exclude]
    return rng.choices(pool, weights=[max(weight(p), 1e-9) for p in pool])[0]


def _free_throws(rng, shooter, n, side) -> tuple[int, bool]:
    """Shoot n; returns how many went in and whether the last one did."""
    shots = [rng.random() < shooter.ft for _ in range(n)]
    made = sum(shots)
    shooter.box["FTA"] += n
    shooter.box["FTM"] += made
    shooter.box["PTS"] += made
    side.score += made
    return made, shots[-1]


def _possession(rng: random.Random, off: _Side, de: _Side, lg: League, log: Optional[list]) -> None:
    shooting = off.shooting * (1 - de.dbpm / lg.ortg)
    while True:
        p = _pick(rng, off.players, lambda q: q.usage)
        r = rng.random()
        tov = p.tov_rate
        if r < tov:
            p.box["TOV"] += 1
            if rng.random() < lg.stl_per_tov:
                s = _pick(rng, de.players, lambda q: q.stl)
                s.box["STL"] += 1
                if log is not None:
                    log.append(f"{s.name} steals it from {p.name}")
            elif log is not None:
                log.append(f"{p.name} turns it over")
            return
        if r < tov + p.foul_rate:
            _pick(rng, de.players, lambda q: q.pf).box["PF"] += 1
            made, last = _free_throws(rng, p, 2, off)
            if log is not None:
                log.append(f"{p.name} fouled, {made} of 2 at the line")
            if last:
                return
        else:
            three = rng.random() < p.three_rate
            pct = (p.p3 if three else p.p2) * shooting
            p.box["FGA"] += 1
            p.box["3PA"] += three
            if rng.random() < pct:
                pts = 3 if three else 2
                p.box["FGM"] += 1
                p.box["3PM"] += three
                p.box["PTS"] += pts
                off.score += pts
                assist = None
                if rng.random() < lg.ast_per_fgm:
                    assist = _pick(rng, off.players, lambda q: q.ast, exclude=p)
                    assist.box["AST"] += 1
                if rng.random() < AND_ONE:
                    _pick(rng, de.players, lambda q: q.pf).box["PF"] += 1
                    _free_throws(rng, p, 1, off)
                if log is not None:
                    log.append(f"{p.name} hits a {pts}" + (f" ({assist.name})" if assist else ""))
                return
            if not three and rng.random() < lg.blk_per_2pa / (1 - lg.p2):
                _pick(rng, de.players, lambda q: q.blk).box["BLK"] += 1
        # a miss: whoever rebounds it
        credited = rng.random() >= TEAM_REB
        if rng.random() < off.oreb / (off.oreb + de.dreb):
            reb = _pick(rng, off.players, lambda q: q.oreb)
            if credited:
                reb.box["OREB"] += 1
                reb.box["REB"] += 1
            if log is not None:
                log.append(f"{p.name} misses, {reb.name} offensive board")
            continue
        if credited:
            _pick(rng, de.players, lambda q: q.dreb).box["REB"] += 1
        if log is not None:
            log.append(f"{p.name} misses")
        return


def play(home: list[Player], away: list[Player], lg: League, seed=None, log: bool = False) -> dict:
    """Play one game. Returns the score by quarter, both box scores, the
    lineup modifiers and the winner ("home" or "away")."""
    rng = random.Random(seed)
    h, a = _Side(home, lg), _Side(away, lg)
    events: Optional[list] = [] if log else None
    per_q = lg.pace / 4
    quarters = []
    q = 0
    while q < 4 or h.score == a.score:
        n = per_q if q < 4 else lg.pace * 5 / 48
        n = max(1, round(n + rng.gauss(0, math.sqrt(n) / 2)))
        before = (h.score, a.score)
        first, second = (h, a) if q % 2 == 0 else (a, h)
        for _ in range(n):
            _possession(rng, first, second, lg, events)
            _possession(rng, second, first, lg, events)
        quarters.append([h.score - before[0], a.score - before[1]])
        q += 1

    def side(s: _Side) -> dict:
        return {
            "score": s.score,
            "fit": round(s.fit, 3),
            "passing": round(s.pass_mod, 3),
            "dbpm": round(s.dbpm, 1),
            "natural_usage": round(s.natural_usage, 3),
            "players": [{"slug": p.slug, "name": p.name, "team": p.team, "season": p.season,
                         "tier": p.tier, **p.box} for p in s.players],
        }
    return {
        "home": side(h), "away": side(a), "quarters": quarters,
        "overtimes": max(0, len(quarters) - 4),
        "winner": "home" if h.score > a.score else "away",
        **({"log": events} if log else {}),
    }


# ── Endpoint ─────────────────────────────────────────────────────────────────

MAX_GAMES = 100
_seasons: Optional[Seasons] = None
_seasons_at: tuple = ()
_seasons_lock = threading.Lock()


def _loaded() -> Seasons:
    """The season rows, read again only when either file changes. One copy."""
    global _seasons, _seasons_at
    at = tuple(p.stat().st_mtime if p.exists() else 0 for p in (PLAYER_SEASONS_CSV, PLAYER_VALUE_CSV))
    with _seasons_lock:
        if _seasons is None or at != _seasons_at:
            _seasons, _seasons_at = None, ()
            _seasons, _seasons_at = Seasons(), at
        return _seasons


class CardIn(BaseModel):
    season: str = Field(max_length=8)
    card: str = Field(max_length=80)   # "MIL:antetokounmpo-giannis", or a moment's id
    tier: Literal["base", "silver", "gold", "moment"] = "base"


class GameIn(BaseModel):
    home: list[CardIn] = Field(min_length=5, max_length=5)
    away: list[CardIn] = Field(min_length=5, max_length=5)
    seed: Optional[int] = None
    games: int = Field(1, ge=1, le=MAX_GAMES)


def _resolve(c: CardIn) -> tuple[str, str]:
    """(team, slug) for a card that exists in that season's set."""
    if c.tier == "moment":
        m = next((m for m in cards._moments().get(c.season, []) if m["id"] == c.card), None)
        if not m:
            raise HTTPException(404, f"No moment {c.card} in {c.season}")
        return m["team"], m["slug"]
    with cards._cards_lock:
        listed = cards._sets().get(c.season, [])
    if not any(cards._key(x) == c.card for x in listed):
        raise HTTPException(404, f"No card {c.card} in {c.season}")
    team, slug = c.card.split(":", 1)
    return team, slug


@router.post("/api/cards/game")
def post_game(body: GameIn):
    """Play two fives. `games` > 1 plays that many and adds a tally; the box
    score returned is the first game's."""
    S = _loaded()
    picks = [(c, *_resolve(c)) for c in body.home + body.away]
    era = Counter(c.season for c, _, _ in picks).most_common(1)[0][0]
    try:
        lg = S.league(era)

        def lineups():
            made = [S.card(c.season, team, slug, c.tier) for c, team, slug in picks]
            return made[:5], made[5:]
        seed = body.seed if body.seed is not None else random.randrange(2**31)
        first = play(*lineups(), lg, seed=seed, log=True)
        if body.games > 1:
            rest = [play(*lineups(), lg, seed=seed + i) for i in range(1, body.games)]
            every = [first, *rest]
            first["tally"] = {
                "games": body.games,
                "home_wins": sum(g["winner"] == "home" for g in every),
                "home_avg": round(sum(g["home"]["score"] for g in every) / body.games, 1),
                "away_avg": round(sum(g["away"]["score"] for g in every) / body.games, 1),
            }
    except (KeyError, ValueError) as e:
        raise HTTPException(422, str(e).strip("'\""))
    return {**first, "seed": seed, "era": era}
