"""NBN Fair Value — a discounted-cash-flow price for every franchise.

`GET /api/fair-value` and `/api/fair-value/history`, behind the Market tab of
`/finances`. A shadow model: nothing trades on it and nothing pays out.
It runs next to NBN Wall Street so its behaviour can be watched over a season
before anyone decides whether it should replace Wall Street's pricing.

Flavor, like the ledger it is built on (`stats_build/finances.py`, whose
revenue formulas and valuation it reuses). Nothing here touches NB¥ balances,
the cap or any rule.

The model, in full:

  **Value = PV(profit for this season and the next two)
          + PV(sale price at the end of the third season)**, as of opening night

  * **Strength.** This season: the playoff odds rating, except the roster's OVR
    never counts for less than `PRIOR_FLOOR` of it, so a trade moves the
    rest-of-season projection even in March (the odds model fades the roster to
    18% by game 60, which is right for odds and wrong for a price). Later
    seasons: the OVRs of who is under contract that season, aged by
    `AGE_CURVE`, with empty rotation spots filled at `replacement OVR`, then
    pulled toward the league average by `REVERT` per season. `AGE_CURVE` is
    fit on NBN's own box scores (see its comment).
  * **Draft picks.** A pick drafted before one of the projected seasons adds
    its player to that season's top eight: OVR from the pick number
    (`rookie_ovr`, fit on the last two classes), aged like everyone else. Where
    it lands, and whose it is, come from `DRAFT_SAMPLES` simulated draft
    orders of the season before (the 3-2-1 lottery on each simulated
    season's standings and play-in, `playoff_odds.lottery_order`), each
    put through the conveyance model's draft-time resolver (`pick_odds`), so a
    top-4 protection or a swap counts by how often it actually conveys. Only
    the next two drafts land inside the horizon, so picks move a price a little.
  * **Injuries.** This season's roster strength counts the injury report
    (`injured_strength`): an Out player is missing until his expected return
    (report date + the middle of 2K's duration), a Hurt one plays at his
    injured OVR, each for the share of the remaining games he misses. A past
    day uses the report as it stood that day (`injuries_as_of`).
  * **Who is under contract.** A season with a salary and no UFA/RFA tag. A
    player whose deal ends into a UFA/RFA hold the team holds is re-signed at
    the hold amount with a chance (`resign_odds`), not a yes or no: it rises
    with his OVR (fit on the 2026 offseason's re-signings and renounces), with
    how good a price his hold is against his market price (`fa_ask`), and with
    how thin the rest of the team is, and falls the further keeping him takes
    payroll past the second apron, and with what of his hold won't fit under
    the league hard cap (§ 1.3). Never past `RESIGN_MAX_AGE`. He counts for
    that share of himself: that share of his hold, and of his OVR, the rest of
    his spot played at replacement level. The rest of him walks. (Until
    2026-12-18 it was all or nothing: kept under the second apron or as a
    bargain, else gone, so a point of OVR or a ¥1M of payroll could move a ¥33M
    contract and its team's price 30% in a day.)
  * **Free agency.** The players who walk, league-wide, are the market
    (`free_agency`), each for the share of him that walked. Best first, each
    signs with whoever offers the most:
    cap room, else the non-taxpayer MLE under the first apron, else the
    taxpayer MLE under the second; between equal offers, the better team. His
    price is what 2026's signings paid for his OVR (`fa_ask`), up to the max
    salary; he takes a bit less (`FA_TAKE_LESS`) rather than not sign, and
    never goes back to the team that let him walk. A signing stays
    on the books, at that salary, for the rest of the projection. Spots still
    empty are filled at replacement level.
  * **Wins and playoffs.** Each season is simulated with the playoff odds
    model (`playoff_odds.simulate`), on this season's schedule. Revenue takes
    the expected value over every finish.
  * **Playoff edge.** Some staffs' teams beat their regular season in the
    playoffs, and keep doing it (`playoff_edges`). Each person on a team's
    staff (owner, GM or coach, from members.json tenures) carries the series
    they were on staff for: won minus what the two teams' point differentials
    predicted, summed and shrunk by `PLAYOFF_EDGE_SHRINK`. A team's edge is
    its current staff's average, worth `PLAYOFF_EDGE_POINTS` a game in
    playoff series only, this season and every projected one.
  * **Revenue.** The ledger's formulas on expected inputs: gate from projected
    win %, stars (players in the league's top `STAR_COUNT` OVRs, soft at the
    line: `star_shares`) and the
    bandwagon from expected finishes; playoff gate at `HOME_PER_SERIES` home
    games a series; concessions on both crowds; merch, media, title bonus.
    Ticket price, base merch and local media scale with the team's market:
    the ledger's this season, then grown from each simulated finish
    (`finances.market_next`, re-centred like the ledger). Ticket price and
    base merch also scale with buzz: today's for the next ten games, then what
    the team's rating sustains (`rest_of_season_buzz`), and a later season's
    rating's.
    NBNTV is left out, as in the ledger's valuation. The tax share is in:
    every team's projected tax, paid out in equal shares to the teams that
    paid none, as the ledger does (in a later season, by each team's chance of
    staying under the tax line, `TAX_LINE_SD`, since its payroll is a guess);
    it counts as profit but not as revenue for
    the sale's revenue multiple, as in the ledger's valuation. Every figure
    grows with the cap past 26-27 (`fin.price_level`), as the ledger's does,
    so revenue keeps pace with the payroll it pays. The ticket price follows
    demand (`fin.ticket_demand`): this season's is the ledger's, set off last
    season's crowds; a later season's is set off the season before's
    projected fill, and a dearer seat fills fewer of them.
  * **Costs.** Payroll is money, not cap (`cap_history._payroll`: contracts and
    dead cap, no holds), plus re-signings and replacement salaries for empty
    roster spots in later seasons; the ledger's tax on it; arena ops and
    the ledger's flat team operating cost (`fin.TEAM_OPS`).
  * **Sale price.** The ledger's valuation, run on the three projected
    seasons and the outlook: league multiple for that season × their mean
    revenue × brand (titles in the last six seasons, expected ones counted by
    probability). The multiple stops growing at 26-27; from there revenue
    carries the growth. `fin.SALE_PROFIT_WEIGHT` of it is priced on the three
    seasons' mean profit instead, at `fin.SALE_PROFIT_MULTIPLE` times the revenue
    multiple (set so the average team sells for about the same), so payroll
    reaches the sale and not only the three seasons' profit. A loss takes
    the sale down, to at most `fin.SALE_LOSS_FLOOR` of the revenue part.
  * **Discounting** at `DISCOUNT_RATE` per season, mid-season convention, to
    opening night: this season counts whole (what is played at what the
    ledger booked, the rest projected), and the sale is three seasons out.
    Valuing as of today instead drifted every price up about 8% a season from
    discounting alone, so a price only moves now when something happens. The
    valuation date steps a season forward at the rollover, and every price
    with it, so compare across seasons with `vs_league`.
  * **Price** = value ÷ `SHARES`. That is fair value: no noise, it moves only
    when something happened.
  * **Value parts** (`value_parts`, each team's `value_parts` and the league
    mean's): the value split by line (ticket sales, merch, TV, payroll,
    luxury tax and so on), each counted in the seasons and again in the sale,
    so the parts sum to the value. The Market tab compares a team's parts with
    the league mean's to say what its value is built on. A display split only:
    nothing prices off it.
  * **Outlook.** The sale price averages the three projected seasons and one
    more, `OUTLOOK_YEARS` past the last: that roster held, everyone aged, every
    pick up to then drafted. A young core or a top pick counts for its rise
    without the far future pulling every team to .500. It reverts as the last
    projected season does, not two seasons further: with the fitted age curve
    that choice moves no team more than 0.6% against the league (2026-10-28).
  * **Market price** (`market_series`) is what it would trade at: fair value
    × exp(mood). The mood is the market chasing what is recent, all of it from
    real results: news (a fair-value move overdone by `OVERREACT`, then given
    back), recent form against what the model expected, a win or loss
    streak, and last season's finalists' glow, capped at `MOOD_CAP`. Nothing
    is random, so a day with no game and no news barely moves a price.
    Recomputed over the season's history on every write, so a rebuilt day
    carries forward. (Until 2026-10-28 the mood was seeded random walks with
    fat tails and GARCH volatility, tuned to look like real stocks; it put
    MEM 8% up on a day with no game and no news, and was replaced.)

Run hourly by `snapshot_playoff_odds.py`, after the odds, and about a minute
after a transaction, roster edit or injury report (`odds_refresh.py`). One row per team per
day is kept in `fair-value-history.jsonl` (a later run replaces the day's row),
so the page can show what moved each day and why. The simulation's seed is
fixed for the season (`season_seed`), so a day's move is what changed and not
sampling noise. Each run also records the league it priced (rosters,
contracts, ratings, picks: `record_inputs`), and any recomputed day
is priced on its own record, never on today's files. After a model change,
rebuild the season's rows so the change does not read as a move:
`venv/bin/python rebuild_fair_value.py`. A day is its game date: a box score
or injury report that arrives the next morning is recomputed into its own day by the next run
(`stale_days`), on that day's record, not counted on the day it arrived.

    venv/bin/python -m tests.test_fair_value
"""
from __future__ import annotations

import bisect
import gzip
import hashlib
import logging
import json
import math
import os
import re
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, HTTPException

from . import game_highs as gh
from . import injuries as inj
from . import playoff_odds as po
from .cap_history import _cap_levels_for, _payroll
from .constants import CAP_LEVELS_FILE, DATA_DIR, DERIVED_DIR, TRANSACTIONS_FILE, VALID_TEAMS
from .league_time import LEAGUE_TZ
from .players import load_ovr, load_player_bios
from .storage import _atomic_write, _load_json, _parse_dollar, read_csv
from stats_build import finances as fin
from season_clock import season_shift, season_starting

router = APIRouter()

MODEL = "fv12"

# ── The model's constants. Every figure is NB¥. ──────────────────────────────

DISCOUNT_RATE = 0.08
SHARES = 30_000_000             # so a ¥4.5B franchise prices at ¥150
HORIZON = 3                     # this season and the next two, then the sale

# The outlook a buyer pays for, one season past the horizon: the last projected
# roster held as it is (nobody leaves, so it doesn't drift to .500), everyone
# aged OUTLOOK_YEARS more, every pick up to then in. It is one of the seasons
# the sale price averages, so a young core or a top pick counts for its rise.
OUTLOOK_YEARS = 2

# What a pick turns into: OVR = a + b·ln(pick number), fit on the 2025 and 2026
# classes' first ratings (n = 109, ±1.8), at the class's average age.
ROOKIE_OVR = (80.74, -3.04)
ROOKIE_AGE = {1: 20.2, 2: 22.4}

DRAFT_SAMPLES = 400             # simulated draft orders each contingent pick is resolved on

# The sale price: `fin.sale_price`, the ledger's valuation, so the books and
# the market price a sale the same way. Its constants live there.

PRIOR_FLOOR = 0.5               # the roster's least weight in this season's rating
REVERT = 0.75                   # a later season keeps this much of its rating, per season out
SIMS_NOW, SIMS_LATER = 4000, 2000

# Yearly OVR change by age, fit 2026-10-28 on NBN's own box scores: the change
# in a player's game score per 36 from one season to the next (20-21 to 25-26,
# 1,700 pairs with 300+ minutes in both, weighted by minutes), at 1 OVR a point
# (OVR on game score per 36 over 25-26, slope 0.98, r 0.78). Smoothed over
# ages. ovr-history.json can't give it: its one yearly pair, May to August
# 2026, is mostly 2K's new edition taking a point off nearly everyone. The
# guess this replaced (+3 at 22, -3 past 33) swung a team's later seasons by
# several wins on age alone.
AGE_CURVE = ((22, 0.7), (24, 0.2), (27, -0.1), (31, -0.45), (34, -0.7), (99, -1.0))
RESIGN_MAX_AGE = 34
# The chance a team re-signs its own free agent (`resign_odds`), as a logit:
# (OVR − 83.8) / 4.2, fit on the 2026 offseason's 118 decisions with an OVR
# (21 Bird re-signings, 97 renounces): 14% of 76s kept, 29% of 80s, 51% of
# 84s, 73% of 88s. The rest are judgment, not fit (the backup history starts
# after that offseason, so the holds those decisions were made on are gone):
# a log unit of price (market price over hold) is worth RESIGN_VALUE, around
# RESIGN_VALUE_CENTER, the league's median hold on 2026-12-18 (about twice
# market price), so the OVR fit is the typical deal; a point of OVR the
# team's rotation is below the league's is worth RESIGN_NEED; and a cap's
# worth of payroll past the second apron costs RESIGN_APRON.
RESIGN_OVR = (83.8, 4.2)
RESIGN_VALUE = 1.0
RESIGN_VALUE_CENTER = -0.72
RESIGN_VALUE_CAP = 2.0          # the price term's most, either way
RESIGN_NEED = 0.2
RESIGN_APRON = 30.0             # so 5% of the cap past it is -1.5
# A later season's payroll is a guess, good to about a role player's salary:
# the tax share goes by each team's chance of being under the first apron at
# this spread (a share of the cap), not by which side of it the guess lands.
# Splitting it by the guess alone moved ¥66M a season on ¥1 of payroll.
TAX_LINE_SD = 0.04
# A free agent's first-year salary as a share of the cap: ln(share) = a + b·OVR,
# fit on the 2026 offseason's 50 signings above ¥4M (Bird re-signings in,
# minimums out), ±0.44 in the log. A 80 asks ~¥11M, an 84 ~¥18M, an 88 ~¥30M.
FA_PRICE = (-12.946, 0.1278)
FA_MAX_SHARE = 0.35             # § 3.11's top tier; the fit passes 25% only above ~92 OVR
FA_TAKE_LESS = 0.65             # one standard deviation of the fit under his price
FA_EXCEPTIONS = ("ntmle_amount", "tmle_amount")
STAR_COUNT = 15                 # All-NBN is 15 players a season
# Star or not is soft at the edge (`star_shares`): this many OVR points around
# the 15th-best is the logistic's scale, so the 15th and 16th are each about
# half a star and one point no longer moves a whole star's merch and crowd.
# Judgment, not fit: All-NBN voting is that loose around the line.
STAR_SOFT = 1.5
ROSTER_FILL = 14                # later seasons fill the standard roster to this
HOME_PER_SERIES = 2.6           # measured: 467 playoff games over 90 series, 21 to 26
CAP_GROWTH = fin.CAP_GROWTH     # aprons for seasons not on file yet, per season

# The playoff edge. Fit on the 90 series 20-21 to 25-26, each scored only on
# the series before it. A person's record is shrunk by n/(n + 8): the fit can't
# tell 3 from 8 (log-likelihood +1.93 against +1.66 over differential alone),
# and 8 keeps one title run from counting as much as five seasons of them. At
# 8, a unit of staff edge moves the series logit 3.96 ± 2.26; it rests mostly
# on PHX, so half is used. The sim's series logit moves 0.194 a point a game,
# so that is 10.2 points a unit: PHX's +0.22 is about +2.2 a game. These are
# points on the court, so `playoff_odds.PLAYOFF_CARRY` doesn't shrink them.
PLAYOFF_EDGE_SHRINK = 8
SERIES_LOGIT_PER_DIFF = 0.0575  # what a point of season differential is worth in a series
PLAYOFF_EDGE_POINTS = 10.2
STANDINGS_CSV = DERIVED_DIR / "standings" / "standings-history.csv"
BRACKETS_CSV = DERIVED_DIR / "standings" / "playoff-brackets.csv"

HOLD_TAGS = {"UFA", "RFA"}

CURRENT_FILE = DATA_DIR / "fair-value.json"
HISTORY_FILE = DATA_DIR / "fair-value-history.jsonl"
FINANCES_CSV = DERIVED_DIR / fin.FINANCES_FILE


# ── Seasons ──────────────────────────────────────────────────────────────────

def season_after(season: str, n: int = 1) -> str:
    return season_shift(season, n)


def season_index(season: str) -> int:
    """20-21 is 0: the ledger's valuation multiple is indexed this way."""
    return int(season[:2]) - 20


def age_in(dob: Optional[str], season: str) -> Optional[float]:
    """Age on Feb 1 of the season."""
    try:
        born = date.fromisoformat(dob)
    except (TypeError, ValueError):
        return None
    mid = date(2000 + int(season[3:5]), 2, 1)
    return (mid - born).days / 365.25


def aged_ovr(ovr: float, age: Optional[float], years: int) -> float:
    if age is None:
        return ovr
    for k in range(years):
        a = age + k
        ovr += next(d for limit, d in AGE_CURVE if a < limit + 1)
    return max(40.0, min(99.0, ovr))


def _strength(ovrs: list[float]) -> Optional[float]:
    """The odds model's roster strength: minutes-weighted mean of the top eight."""
    top = sorted(ovrs, reverse=True)[:len(po.MINUTES)]
    if not top:
        return None
    w = po.MINUTES[:len(top)]
    return sum(v * x for v, x in zip(top, w)) / sum(w)


# ── Injuries: who misses how much of what is left ────────────────────────────

INJURY_DAYS_SHORT = 2           # "Day-to-Day"
_DUR = re.compile(r"^(\d+(?:\.\d+)?)(?:\s*[-–]\s*(\d+(?:\.\d+)?))?\s*(day|week|month)s?\b", re.I)


def injury_days(duration: Optional[str]) -> Optional[float]:
    """The middle of a 2K duration in days: "6-8 weeks" → 49, "Day-To-Day" → 2,
    "Career" → inf. None when it can't be read, and such an injury is left out."""
    d = (duration or "").strip()
    if inj._OPEN_ENDED.search(d):
        return float("inf")
    if inj._SHORT.search(d):
        return INJURY_DAYS_SHORT
    m = _DUR.match(d)
    if not m:
        return None
    lo = float(m.group(1))
    hi = float(m.group(2) or lo)
    return (lo + hi) / 2 * inj._UNIT_DAYS[m.group(3).lower()]


def injuries_as_of(day: str, history: Optional[list[dict]] = None) -> dict[str, dict]:
    """The injury list at the end of `day`, folded from the change log:
    slug → {status, duration, ovr_delta, date (of the report that last changed it)}."""
    events = inj.load_history() if history is None else history
    out: dict[str, dict] = {}
    for e in sorted((e for e in events if (e.get("date") or "") <= day), key=lambda e: e["date"]):
        if e.get("kind") == "healed":
            out.pop(e["slug"], None)
        elif e.get("after"):
            out[e["slug"]] = {**e["after"], "date": e["date"]}
    return out


def injury_signature(injuries: dict[str, dict]) -> str:
    """A short fingerprint of an injury list, kept on the history row priced with
    it so `stale_days` can tell when a later report changed that day's list."""
    return hashlib.sha256(json.dumps(injuries, sort_keys=True).encode()).hexdigest()[:12]


def unplayed_games(schedule: list[dict], results: list[dict]) -> list[dict]:
    """The schedule's games with no result yet, matched on date and the two teams."""
    done: dict = {}
    for g in results:
        k = (g["date"], frozenset((g["home"], g["away"])))
        done[k] = done.get(k, 0) + 1
    left = []
    for g in schedule:
        k = (g.get("date"), frozenset((g["home_team"], g["away_team"])))
        if done.get(k):
            done[k] -= 1
        else:
            left.append(g)
    return left


def injured_strength(team: str, ovrs: dict[str, float], injuries: dict[str, dict],
                     left: list[dict]) -> tuple[Optional[float], list[dict]]:
    """A team's strength over the rest of the season, with its injuries in.

    An Out player misses the team's games until his expected return (report
    date + the middle of 2K's duration); a Hurt one plays them at his injured
    OVR. Each costs the strength drop without him, times the share of what is
    left that he misses. Returns (strength, [{slug, status, games, of}])."""
    full = _strength(list(ovrs.values()))
    games = sorted(g.get("date") or "" for g in left if team in (g["home_team"], g["away_team"]))
    if full is None or not games:
        return full, []
    cost, hurt = 0.0, []
    for slug, i in injuries.items():
        if slug not in ovrs:
            continue
        days = injury_days(i.get("duration"))
        if days is None:
            continue
        back = "9999-12-31" if days == float("inf") else \
            (date.fromisoformat(i["date"]) + timedelta(days=round(days))).isoformat()
        missed = sum(d < back for d in games)
        if not missed:
            continue
        rest = dict(ovrs)
        if (i.get("status") or "").lower() == "out":
            del rest[slug]
        else:
            rest[slug] = ovrs[slug] + min(0, i.get("ovr_delta") or 0)
        without = _strength(list(rest.values()))
        if without is None or without >= full:
            continue
        cost += (full - without) * missed / len(games)
        hurt.append({"slug": slug, "status": i.get("status"), "games": missed, "of": len(games),
                     "cost": round((full - without) * missed / len(games), 2)})
    return full - cost, sorted(hurt, key=lambda h: -h["cost"])


# ── Draft picks ──────────────────────────────────────────────────────────────

def rookie_ovr(pick: float) -> float:
    a, b = ROOKIE_OVR
    return a + b * math.log(max(1.0, pick))


def draft_after(year: int) -> str:
    """The season a draft follows: the 2027 draft comes after 26-27."""
    return season_starting(year - 1)


def load_pick_store() -> Optional[dict]:
    """The conveyance store: every pick and the terms it conveys on."""
    try:
        from picks_conveyance.store import load_store
        return load_store()
    except Exception:
        # Fair value carries on without picks; the journal should say why.
        logging.getLogger(__name__).warning("conveyance store unreadable; fair value runs without picks", exc_info=True)
        return None


def pick_odds(store: Optional[dict], first_year: int,
              orders: list[list[list[str]]]) -> list[dict[str, dict[tuple, dict[int, float]]]]:
    """For each draft from `first_year` on: team -> pick -> {slot: probability}.

    `orders[d]` is draft d's sampled orders, fewest wins first (the 3-2-1
    lottery is not modelled yet). Sample i of every draft is put through the conveyance model's
    own draft-time resolver together, so a protection, a swap or a ladder that
    runs across drafts lands where the rules send it in that sample. A pick
    the resolver can't place is nobody's in that sample.
    """
    out: list[dict] = [{} for _ in orders]
    if not store or not orders:
        return out
    from picks_conveyance.resolver import ResolutionError, resolve_all
    n = min(len(o) for o in orders)
    for i in range(n):
        pos: dict[tuple, int] = {}
        for d, sample in enumerate(orders):
            order = sample[i]
            for j, t in enumerate(order):
                pos[(first_year + d, 1, t)] = j + 1
                pos[(first_year + d, 2, t)] = len(order) + j + 1
        try:
            owners = resolve_all(store, pos)
        except ResolutionError:
            continue
        for pk, slot in pos.items():
            team = owners.get(pk)
            if not team:
                continue
            dist = out[pk[0] - first_year].setdefault(team, {}).setdefault(pk, {})
            dist[slot] = dist.get(slot, 0.0) + 1 / n
    return out


# ── Who is on the books, season by season ────────────────────────────────────

def _roster(team: str) -> list[str]:
    path = DATA_DIR / f"{team.lower()}-roster.csv"
    if not path.exists():
        return []
    _, rows = read_csv(path)
    return [(r.get("SLUG") or "").strip() for r in rows if (r.get("SLUG") or "").strip()]


def contract_year(bio: dict, season: str, since: Optional[str] = None) -> Optional[str]:
    """'contract', 'resigned' or None for one player in one season.

    Re-signed: his deal ends into a UFA/RFA hold after `since` (the season the
    projection starts from) and on or before `season`, so the team holds his
    rights and is assumed to use them. A hold in `since` itself is a free agent
    nobody has signed, and an older one belongs to a deal already settled.
    """
    if bio.get("type") in ("draft-rights", "dead"):
        return None
    sal, holds = bio.get("salaries") or {}, bio.get("cap_holds") or {}
    if sal.get(season) and holds.get(season) not in HOLD_TAGS:
        return "contract"
    if since and _resign_hold(bio, season, since):
        return "resigned"
    return None


def _resign_hold(bio: dict, season: str, since: str) -> Optional[str]:
    sal, holds = bio.get("salaries") or {}, bio.get("cap_holds") or {}
    for s in sorted(holds, reverse=True):
        if holds[s] in HOLD_TAGS and since < s <= season:
            last = season_after(s, -1)
            if sal.get(last) and holds.get(last) not in HOLD_TAGS:
                return s
    return None


def hold_amount(bio: dict, season: str, since: str) -> int:
    """What a re-signed player is paid: the hold his deal ended into."""
    s = _resign_hold(bio, season, since)
    return _parse_dollar((bio.get("salaries") or {}).get(s, "")) if s else 0


def resign_odds(ovr: Optional[float], hold: float, cap: Optional[float], need: float = 0.0,
                over: float = 0.0, floor_pay: float = 0.0, room: Optional[float] = None) -> float:
    """The chance a team re-signs its own free agent at his hold (see RESIGN_OVR).

    `need` is how many OVR points the team's rotation is below the league's,
    `over` how far past the second apron keeping him would take payroll, and
    `room` what is left under the league hard cap (§ 1.3), which no one can
    pass: the chance shrinks by the share of his hold that doesn't fit.
    """
    if ovr is None:
        return 0.0
    fits = 1.0 if room is None or hold <= 0 else max(0.0, min(1.0, room / hold))
    if fits <= 0:
        return 0.0
    c, scale = RESIGN_OVR
    x = (ovr - c) / scale + RESIGN_NEED * need
    if cap:
        value = math.log(fa_ask(ovr, cap) / max(hold, floor_pay, 1.0)) - RESIGN_VALUE_CENTER
        x += RESIGN_VALUE * max(-RESIGN_VALUE_CAP, min(RESIGN_VALUE_CAP, value))
        x -= RESIGN_APRON * max(0.0, over) / cap
    return fits / (1 + math.exp(-x))


def star_shares(pool: list[tuple[float, str, float]], teams: list[str]) -> dict[str, float]:
    """Team -> how many of the league's STAR_COUNT stars it has, from
    (OVR, team, share of him the team has). Each player is a star by a
    logistic on his OVR around the STAR_COUNT-th best's (scale STAR_SOFT),
    scaled so the league still has STAR_COUNT. A team counts its share."""
    out = dict.fromkeys(teams, 0.0)
    pool = sorted(pool, key=lambda x: (-x[0], x[1]))
    if not pool:
        return out
    line, seen = pool[-1][0], 0.0
    for o, _, w in pool:
        seen += w
        if seen >= STAR_COUNT:
            line = o
            break
    star = [(t, w / (1 + math.exp(-(o - line) / STAR_SOFT))) for o, t, w in pool]
    total = sum(v for _, v in star)
    for t, v in star:
        out[t] += v * STAR_COUNT / total if total else 0.0
    return out


def clean_chance(payroll: float, tax: float, apron1: Optional[float], cap: Optional[float]) -> float:
    """The chance a team pays no tax, for its share of the tax paid out. With
    no `cap` (this season, whose payroll is known) it is yes or no; a later
    season's payroll is a guess, good to TAX_LINE_SD of the cap."""
    if not cap or not apron1:
        return 1.0 if tax <= 0 else 0.0
    z = (apron1 - payroll) / (TAX_LINE_SD * cap)
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def blend(ovr: Optional[float], w: float, rep_ovr: float) -> Optional[float]:
    """A spot he holds `w` of the time, a replacement the rest."""
    return None if ovr is None else w * ovr + (1 - w) * rep_ovr


def books(team: str, season: str, years_out: int, bios: dict, ovr_now: dict,
          contracted: float, ceiling: Optional[float], kept: dict,
          gone: frozenset = frozenset(), cap: Optional[float] = None, *, roster: list[str],
          need: float = 0.0, rep_ovr: float = 75.0, floor_pay: float = 0.0,
          hard_cap: Optional[float] = None) -> dict:
    """Players on the books for `season`: OVRs (aged), re-signing money, standard count.

    Each free agent the team holds is re-signed with a chance (`resign_odds`),
    best OVR first, each one's expected hold counted in the payroll the next
    is weighed against. He is on the books for that share (`w`): that share
    of his hold, his OVR blended with `rep_ovr`, that share of a roster spot.
    The rest of him (`w` 1 − his chance) walks, returned as `walked`, the free
    agency pool. `kept` (slug -> chance) is who was decided in an earlier
    projected season: that share stays, committed. Anyone in `gone` (and not
    in `kept`) signed elsewhere in an earlier projected season. `roster` is
    the team's slugs on the day being priced; `need` is how far the team's
    rotation is below the league's (`contract_strength`); `hard_cap` the
    league hard cap that season.
    """
    since = season_after(season, -years_out)
    players, candidates = [], []
    resign_money = 0.0
    for slug in roster:
        if slug in gone and slug not in kept:
            continue
        bio = bios.get(slug) or {}
        kind = contract_year(bio, season, since)
        if kind is None:
            continue
        base = ovr_now.get(slug)
        p = {"slug": slug, "kind": kind, "two_way": bio.get("type") == "two-way", "w": 1.0,
             "ovr": None if base is None else aged_ovr(base, age_in(bio.get("dob"), since), years_out)}
        if kind == "resigned":
            hold = hold_amount(bio, season, since)
            if slug in kept:
                w = kept[slug]
                resign_money += w * hold
                players.append({**p, "w": w, "raw": p["ovr"], "ovr": blend(p["ovr"], w, rep_ovr)})
                continue
            age = age_in(bio.get("dob"), season)
            if age is not None and age > RESIGN_MAX_AGE:
                continue
            p["money"] = hold
            candidates.append(p)
        else:
            players.append(p)
    walked = []
    candidates.sort(key=lambda p: (-(p["ovr"] or 0), p["slug"]))
    for p in candidates:
        over = contracted + resign_money + p["money"] - ceiling if ceiling is not None else 0.0
        room = hard_cap - contracted - resign_money if hard_cap else None
        w = resign_odds(p["ovr"], p["money"], cap, need, over, floor_pay, room)
        resign_money += w * p["money"]
        players.append({**p, "w": w, "raw": p["ovr"], "ovr": blend(p["ovr"], w, rep_ovr)})
        if w < 1:
            walked.append({**p, "w": 1 - w, "from": team})
    return {"players": players, "resign_money": resign_money, "walked": walked,
            "resigned": {p["slug"]: p["w"] for p in players if p["kind"] == "resigned"},
            "standard": sum(p["w"] for p in players if not p["two_way"])}


def contract_strength(team: str, season: str, years_out: int, bios: dict, ovr_now: dict,
                      roster: list[str], rep_ovr: float, extra: list[float] = ()) -> Optional[float]:
    """The team's rotation strength from who is under contract in `season`
    (aged) plus `extra` (OVRs already signed), filled at `rep_ovr`: what a
    team weighs a free agent of its own against."""
    since = season_after(season, -years_out)
    ovrs = list(extra)
    for slug in roster:
        bio = bios.get(slug) or {}
        if contract_year(bio, season) == "contract" and slug in ovr_now and bio.get("type") != "two-way":
            ovrs.append(aged_ovr(ovr_now[slug], age_in(bio.get("dob"), since), years_out))
    return _strength(ovrs + [rep_ovr] * max(0, len(po.MINUTES) - len(ovrs)))


def replacement(teams: list[str], bios: dict, ovr_now: dict, season: str,
                rosters: dict[str, list[str]]) -> tuple[float, int]:
    """(OVR, salary) of a bench player: the league's 6th to 8th men this season.

    The salary is the mean of the middle half of theirs. Until fv12 it was the
    median, which sat at a gap in the salaries: the 2026-12-27 UTA/BOS trade
    moved it from ¥8M to ¥9M, and CLE, TOR and PHX fell 8% on a deal they
    weren't in, since every later season's empty spots are filled at it."""
    ovrs, pays = [], []
    for t in teams:
        rows = []
        for slug in rosters[t]:
            bio = bios.get(slug) or {}
            if contract_year(bio, season) == "contract" and slug in ovr_now and bio.get("type") != "two-way":
                rows.append((ovr_now[slug], _parse_dollar((bio.get("salaries") or {}).get(season, ""))))
        rows.sort(reverse=True)
        for o, p in rows[5:8]:
            ovrs.append(o)
            pays.append(p)
    if not ovrs:
        return 75.0, 5_000_000
    pays.sort()
    middle = pays[len(pays) // 4:len(pays) - len(pays) // 4]
    return sum(ovrs) / len(ovrs), round(sum(middle) / len(middle))


def aprons(season: str, base_season: str, levels: dict) -> tuple[Optional[float], Optional[float]]:
    """`levels` is the cap-levels record (`cap-levels.json`) the day is priced on."""
    lv = _cap_levels_for(season, levels)
    if lv["apron1"] and lv["apron2"]:
        return lv["apron1"], lv["apron2"]
    base = _cap_levels_for(base_season, levels)
    if not (base["apron1"] and base["apron2"]):
        return None, None
    g = (1 + CAP_GROWTH) ** (season_index(season) - season_index(base_season))
    return base["apron1"] * g, base["apron2"] * g


def cap_level(season: str, base_season: str, levels: dict) -> Optional[float]:
    """The cap, grown like `aprons` when the season isn't on file. The tax's
    brackets are a share of it."""
    cap = _cap_levels_for(season, levels)["cap"]
    if cap:
        return cap
    base = _cap_levels_for(base_season, levels)["cap"]
    if not base:
        return None
    return base * (1 + CAP_GROWTH) ** (season_index(season) - season_index(base_season))


def hard_cap_level(season: str, base_season: str, levels: dict) -> Optional[float]:
    """The league hard cap (§ 1.3), grown like `aprons` when the season isn't on file."""
    on_file = (levels.get(season) or {}).get("hard_cap")
    if on_file:
        return float(on_file)
    base = (levels.get(base_season) or {}).get("hard_cap")
    if not base:
        return None
    return float(base) * (1 + CAP_GROWTH) ** (season_index(season) - season_index(base_season))


def exceptions(season: str, base_season: str, levels: dict) -> dict[str, float]:
    """The two MLEs, grown like `aprons` when the season isn't on file."""
    on_file = levels.get(season) or {}
    base = levels.get(base_season) or {}
    g = (1 + CAP_GROWTH) ** (season_index(season) - season_index(base_season))
    return {k: float(on_file.get(k) or (base.get(k) or 0) * g) for k in FA_EXCEPTIONS}


# ── Free agency: who signs the players who walk ──────────────────────────────

def fa_ask(ovr: float, cap: float) -> float:
    a, b = FA_PRICE
    return cap * min(FA_MAX_SHARE, math.exp(a + b * ovr))


def fa_budget(payroll: float, cap: Optional[float], apron1: Optional[float],
              apron2: Optional[float], exc: dict[str, float]) -> float:
    """The most a team can pay one free agent: its cap room, else the MLE its
    payroll allows, else nothing."""
    if cap and payroll < cap:
        return max(cap - payroll, exc["ntmle_amount"] if apron1 and payroll < apron1 else 0.0)
    if apron1 and payroll < apron1:
        return exc["ntmle_amount"]
    if apron2 and payroll < apron2:
        return exc["tmle_amount"]
    return 0.0


def free_agency(pool: list[dict], budgets: dict[str, float], open_spots: dict[str, int],
                cap: float, floor_ovr: float, floor_pay: float,
                standing: Optional[dict[str, float]] = None) -> dict[str, list[dict]]:
    """Team -> the free agents it signs, each with what he is paid.

    Best OVR first. Each goes to the team with a roster spot that offers the
    most, at least FA_TAKE_LESS of his price: his price or that team's whole
    budget, whichever is less. Between equal offers he picks the better team
    (`standing`, last season's rating), never the alphabet. Room and an MLE are
    both spent down, so an MLE can be split, as § 3 allows. Nobody above replacement goes back to the team that
    let him walk, and nobody at or below it is worth modelling: the roster fill
    already covers him. A player in the pool for a share of him (`w`, the
    chance he walked) is signed for that share: it takes that much of a
    roster spot and of the budget, and `money` is what he is paid times it.
    """
    budgets, open_spots = dict(budgets), dict(open_spots)
    out: dict[str, list[dict]] = {t: [] for t in budgets}
    for p in sorted(pool, key=lambda p: (-(p["ovr"] or 0), p["slug"])):
        if p["ovr"] is None or p["ovr"] <= floor_ovr:
            break
        ask = fa_ask(p["ovr"], cap)
        need = max(floor_pay, FA_TAKE_LESS * ask)
        bidders = [t for t in budgets if t != p["from"] and open_spots[t] > 0 and budgets[t] >= need]
        if not bidders:
            continue
        t = max(bidders, key=lambda t: (min(ask, budgets[t]), (standing or {}).get(t, 0.0), t))
        pay = min(ask, budgets[t])
        w = p.get("w", 1.0)
        out[t].append({**p, "kind": "fa", "salary": round(pay), "money": round(w * pay)})
        budgets[t] = budgets[t] - w * pay if budgets[t] > w * pay else 0.0
        open_spots[t] -= w
    return out


# ── Playoff edge: staffs whose teams beat their season in the playoffs ───────

def playoff_day(season: str) -> str:
    """The day a season's playoff staff is read on: May 1 of its second year."""
    return f"20{int(season[3:5]):02d}-05-01"


def staff_on(members: dict, team: str, day: str) -> list[str]:
    """Everyone on a team's staff on `day`: owner, GM or coach, all equal."""
    return sorted(name for name, m in members.items() for t in (m.get("tenures") or [])
                  if (t.get("team") or "").upper() == team and (t.get("start") or "9999") <= day
                  <= (t.get("end") or "9999"))


def playoff_records(members: dict, brackets: list[dict], standings: list[dict],
                    before: str) -> dict[str, list[float]]:
    """Person -> each series before `before` he was on staff for: 1 for a win,
    0 for a loss, less the chance the two point differentials gave his team."""
    diff = {(r["SEASON"], r["TEAM"]): _num(r.get("DIFF")) for r in standings}
    out: dict[str, list[float]] = {}
    for b in brackets:
        s = b.get("SEASON") or ""
        if s >= before or (s, b["T1"]) not in diff or (s, b["T2"]) not in diff:
            continue
        p1 = 1 / (1 + math.exp(-SERIES_LOGIT_PER_DIFF * (diff[(s, b["T1"])] - diff[(s, b["T2"])])))
        day = playoff_day(s)
        for team, won, p in ((b["T1"], b["WINNER"] == b["T1"], p1), (b["T2"], b["WINNER"] == b["T2"], 1 - p1)):
            for name in staff_on(members, team, day):
                out.setdefault(name, []).append(float(won) - p)
    return out


def person_edge(record: list[float]) -> float:
    return sum(record) / (len(record) + PLAYOFF_EDGE_SHRINK)


def playoff_edges(season: str, today: str, teams: list[str], members: Optional[dict] = None,
                  brackets: Optional[list[dict]] = None, standings: Optional[list[dict]] = None) -> dict:
    """Team -> {points, edge, staff}: its current staff's average edge, and the
    points a playoff game that is worth. Someone with no playoff series is 0."""
    if members is None:
        from .auth import load_members
        members = load_members()
    if brackets is None:
        brackets = read_csv(BRACKETS_CSV)[1] if BRACKETS_CSV.exists() else []
    if standings is None:
        standings = read_csv(STANDINGS_CSV)[1] if STANDINGS_CSV.exists() else []
    records = playoff_records(members, brackets, standings, season)
    out = {}
    for t in teams:
        staff = [{"name": n, "series": len(records.get(n, [])), "edge": round(person_edge(records.get(n, [])), 4)}
                 for n in staff_on(members, t, today)]
        edge = sum(x["edge"] for x in staff) / len(staff) if staff else 0.0
        out[t] = {"edge": round(edge, 4), "points": round(PLAYOFF_EDGE_POINTS * edge, 2), "staff": staff}
    return out


# ── Revenue on expected inputs ───────────────────────────────────────────────

def finish_probs(row: dict) -> dict[str, float]:
    """A simulated row's chance of each finish the bandwagon pays for."""
    return {
        "Champion": row["title"],
        "Runner-Up": max(0.0, row["finals"] - row["title"]),
        "Conf Finals": max(0.0, row["conf_finals"] - row["finals"]),
        "Second Round": max(0.0, row["second_round"] - row["conf_finals"]),
    }


def expected_bandwagon(finishes: list[dict[str, float]]) -> float:
    """Bandwagon lift from the last three seasons' finishes, most recent first,
    each a {finish: probability} (an actual result is probability 1)."""
    return sum(weight * sum(fin.BANDWAGON.get(f, 0.0) * p for f, p in finish.items())
               for weight, finish in zip(fin.BANDWAGON_FADE, finishes))


def all_finishes(row: dict) -> dict[str, float]:
    """A simulated row's chance of every finish, missing the playoffs included."""
    return {**finish_probs(row),
            "First Round": max(0.0, row["playoffs"] - row["second_round"]),
            "Missed": max(0.0, 1 - row["playoffs"])}


def game_fill(win_pct: float, stars: int, away_stars: float, bandwagon: float, demand: float = 1.0) -> float:
    """A home game's expected fill, at the ticket price `demand` sets (fin.priced_fill)."""
    fill = (fin.FILL_BASE + fin.FILL_FORM * win_pct + fin.FILL_HOME_STAR * min(fin.STAR_CAP, stars)
            + fin.FILL_AWAY_STAR * away_stars + bandwagon)
    return fin.priced_fill(fill, demand)


def gate_per_game(win_pct: float, stars: int, away_stars: float, bandwagon: float, market: float = 1.0,
                  demand: float = 1.0) -> float:
    return (fin.SEATS * fin.TICKET * demand * market
            * game_fill(win_pct, stars, away_stars, bandwagon, demand))


def playoff_gate(row: dict, market: float = 1.0) -> float:
    reach = {1: row["playoffs"], 2: row["second_round"], 3: row["conf_finals"], 4: row["finals"]}
    return sum(p * HOME_PER_SERIES * fin.SEATS * fin.TICKET * market * fin.PLAYOFF_MULT[r] for r, p in reach.items())


def season_revenue(gate: float, row: dict, stars: int, market: float = 1.0, buzz: float = 0.0,
                   season: str = fin.PRICE_BASE, demand: float = 1.0) -> dict:
    merch = fin.MERCH_BASE * market * (1 + buzz) + fin.MERCH_STAR * stars + fin.MERCH_TITLE * row["title"]
    title = fin.TITLE_BONUS * row["title"]
    pog = playoff_gate(row, market)
    conc = concessions(gate, row, demand * market * (1 + buzz))
    media = fin.media_revenue(season, market)
    return {"gate": gate, "playoff_gate": pog, "concessions": conc, "merch": merch,
            "media": media, "title_bonus": title,
            "revenue": gate + pog + conc + merch + media + title}


def playoff_crowd(row: dict) -> float:
    reach = (row["playoffs"], row["second_round"], row["conf_finals"], row["finals"])
    return sum(p * HOME_PER_SERIES * fin.SEATS for p in reach)


def concessions(gate: float, row: dict, price: float = 1.0) -> float:
    """Spend per head, on the regular-season crowd the gate implies plus a
    sold-out playoff crowd, as the ledger counts it. `price` is the ticket's
    multiplier (demand × market × buzz), to turn the gate back into a crowd."""
    return fin.CONCESSIONS_PER_FAN * (gate / (fin.TICKET * price) + playoff_crowd(row))


def rating_buzz(rating: float) -> float:
    """The buzz a team settles at when it plays to its rating: the ledger's
    buzz is BUZZ_PER_POINT × its average opponent-adjusted margin, and the
    rating is the expected margin against an average team."""
    return min(fin.BUZZ_MAX, max(fin.BUZZ_MIN, fin.BUZZ_PER_POINT * rating))


def rest_of_season_buzz(now: float, rating: float, left: int) -> float:
    """Average buzz over the games left: today's for the next BUZZ_WINDOW,
    then whatever the rating sustains."""
    if left <= 0:
        return now
    near = min(fin.BUZZ_WINDOW, left)
    return (near * now + (left - near) * rating_buzz(rating)) / left


def discount(t: float) -> float:
    return (1 + DISCOUNT_RATE) ** -t


# ── The ledger's own history, for what has already happened ──────────────────

# The lines `value_parts` splits fair value into: every revenue and cost line
# of the seasons, then the title brand's premium on the sale.
SEASON_PARTS = ("gate", "playoff_gate", "concessions", "merch", "media", "title_bonus",
                "tax_share", "payroll", "tax", "ops")
COST_PARTS = {"payroll", "tax", "ops"}
SALE_REVENUE_PARTS = ("gate", "playoff_gate", "concessions", "merch", "media", "title_bonus")


def value_parts(years: list[dict], outlook_revenue: float, multiple: float, brand: float) -> dict[str, float]:
    """Fair value by line: what each revenue and cost line is worth to it
    (costs negative), in the seasons and again in the sale, plus
    `loss_floor` and `titles`, the brand premium. The parts sum to the value.

    The sale (`fin.sale_price`) is linear in mean revenue and mean profit, so
    each line gets its own share of it. The outlook season has only a
    revenue total, so its revenue is split by the seasons' mix. A loss past
    `fin.SALE_LOSS_FLOOR` stops counting in the sale: every line still counts
    in full, and `loss_floor` gives back what the floor ignores."""
    n, d = len(years), discount(HORIZON)
    sign = {k: -1 if k in COST_PARTS else 1 for k in SEASON_PARTS}
    parts = {k: sum(sign[k] * y[k] * discount(i + 0.5) for i, y in enumerate(years)) for k in SEASON_PARTS}
    mean = {k: sign[k] * sum(y[k] for y in years) / n for k in SEASON_PARTS}

    revenue = sum(mean[k] for k in SALE_REVENUE_PARTS)
    trailing = (n * revenue + outlook_revenue) / (n + 1)
    rev_part = (1 - fin.SALE_PROFIT_WEIGHT) * trailing
    for k in SALE_REVENUE_PARTS:
        parts[k] += multiple * (1 - fin.SALE_PROFIT_WEIGHT) * (mean[k] / revenue * trailing if revenue else 0) * d

    per_profit = fin.SALE_PROFIT_WEIGHT * fin.SALE_PROFIT_MULTIPLE
    floor = (fin.SALE_LOSS_FLOOR - 1) * rev_part
    earns = max(floor, per_profit * sum(mean.values()))
    for k in SEASON_PARTS:
        parts[k] += multiple * per_profit * mean[k] * d
    parts["loss_floor"] = multiple * (earns - per_profit * sum(mean.values())) * d
    parts["titles"] = multiple * (brand - 1) * (rev_part + earns) * d
    return parts


def load_ledger() -> list[dict]:
    if not FINANCES_CSV.exists():
        return []
    _, rows = read_csv(FINANCES_CSV)
    return rows


def _num(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


# ── What a day is priced on ──────────────────────────────────────────────────
#
# A past day's price has to come from that day's league: who was on which
# roster, on what contract, at what rating, owning which picks. The hourly run
# records exactly what it priced on (`record_inputs`, from `save_run`), and a
# rebuild reads only that (`recorded_inputs`), never today's files. Until
# 2026-11-28 the rebuild read today's files for every day, so the fv7 rebuild
# put Brunson on WAS and Harden on SAS from opening night, gave October the
# November ratings, and erased both trades from the chart.
#
# Not recorded, because they are already dated: game results (a day counts the
# games played by its end, by game date), injury reports (by report date, so a
# report filed after midnight counts on its own day, as a late box score does),
# staff tenures (the playoff edge, from members.json by date) and the ledger's
# this-season lines, recounted from those games in `rebuild_history`, so a
# change to the ledger's formulas still reaches a rebuilt day. A part added to
# INPUT_PARTS later has to be backfilled for every recorded day before a
# rebuild will run.
#
# A record is the league as it stood; a correction made later counts back to
# the start of the season (`RebuildContext`): see "Corrections" below.

INPUTS_DIR = DATA_DIR / "fair-value-inputs"
INPUT_PARTS = ("rosters", "deadcap", "bios", "ovr", "picks", "cap_levels", "schedule")
BIO_FIELDS = ("name", "type", "dob", "cap_holds", "salaries")
SCHEDULE_FIELDS = ("date", "home_team", "away_team")


class MissingInputs(LookupError):
    """A day with no recorded inputs: it can't be priced as it stood."""


def _deadcap_rows(team: str) -> list[dict]:
    path = DATA_DIR / f"{team.lower()}-deadcap.csv"
    return read_csv(path)[1] if path.exists() else []


def ovr_refs(history: dict) -> dict[str, list]:
    """slug -> [index, date, OVR] of his last entry on file, the form a record
    keeps a rating in: the entry it came from is how a later fix to that entry
    reaches the day (`resolve_ovr`). Not cut by date: the 2K sync dates an
    entry by the server's (UTC) day, so an evening update carries tomorrow's
    league date and is current from the moment it lands."""
    return {s: [len(h) - 1, h[-1].get("date"), float(h[-1]["ovr"])]
            for s, h in history.items() if h and h[-1].get("ovr") is not None}


def gather_inputs(rosters: dict, deadcap: dict, bios: dict, ovr: dict[str, list],
                  picks: Optional[dict], cap_levels: dict, schedule: list[dict]) -> dict:
    """The parts `compute` reads, cut to what it uses, in the form they are
    recorded in (a JSON round trip, so a rebuilt day sees exactly what the
    live run saw). `ovr` is `ovr_refs`'s form. Pure."""
    slugs = sorted({s for r in rosters.values() for s in r})
    parts = {
        "rosters": rosters, "deadcap": deadcap,
        "bios": {s: {k: bios[s][k] for k in BIO_FIELDS if k in bios[s]} for s in slugs if s in bios},
        "ovr": {s: ovr[s] for s in slugs if s in ovr},
        "picks": picks, "cap_levels": cap_levels,
        "schedule": [{k: g.get(k) for k in SCHEDULE_FIELDS} for g in schedule],
    }
    return json.loads(json.dumps(parts))


def live_inputs(season: str, today: str) -> dict:
    """Today's league, from the data dir: what the hourly run prices and records,
    plus today's injury list and staff edges, which are dated and not recorded."""
    teams = sorted(VALID_TEAMS)
    parts = gather_inputs({t: _roster(t) for t in teams}, {t: _deadcap_rows(t) for t in teams},
                          load_player_bios(), ovr_refs(load_ovr()), load_pick_store(), _load_json(CAP_LEVELS_FILE, {}),
                          po.load_schedule(season))
    return {**parts, "injuries": injuries_as_of(today), "edges": playoff_edges(season, today, teams)}


def _manifest_path(season: str):
    return INPUTS_DIR / f"{season}.json"


def _object_path(key: str):
    return INPUTS_DIR / "objects" / f"{key}.json.gz"


def _put_object(obj) -> str:
    """Store one part under the hash of its content; an unchanged part costs nothing."""
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()
    key = hashlib.sha256(raw).hexdigest()[:24]
    path = _object_path(key)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
        tmp.write_bytes(gzip.compress(raw, mtime=0))
        os.replace(tmp, path)
    return key


def record_inputs(season: str, day: str, inputs: dict) -> None:
    """Make `inputs` the day's record. The hourly run rewrites it each hour, so
    a day ends recorded as it stood at its last run."""
    entry = {k: _put_object(inputs[k]) for k in INPUT_PARTS}  # injuries and edges are dated, not recorded
    manifest = _load_json(_manifest_path(season), {})
    if manifest.get(day) != entry:
        manifest[day] = entry
        _atomic_write(_manifest_path(season), json.dumps(manifest, indent=1, sort_keys=True))


def recorded_days(season: str) -> set[str]:
    return {d for d, e in _load_json(_manifest_path(season), {}).items() if set(INPUT_PARTS) <= set(e)}


def recorded_inputs(season: str, day: str) -> dict:
    """The league `day` was priced on, as recorded. Raises MissingInputs if it wasn't."""
    entry = _load_json(_manifest_path(season), {}).get(day) or {}
    if not set(INPUT_PARTS) <= set(entry):
        raise MissingInputs(f"{season} {day}: no recorded inputs")
    out = {k: json.loads(gzip.decompress(_object_path(entry[k]).read_bytes())) for k in INPUT_PARTS}
    out["recorded"] = True
    return out


def price_level_of(season: str, levels: dict) -> float:
    """The ledger's money level for `season` (`fin.price_level`), on `levels`."""
    return fin.price_level(season, cap_level(season, season, levels), _cap_levels_for(fin.PRICE_BASE, levels)["cap"])


ATTENDANCE_CSV = DERIVED_DIR / fin.ATTENDANCE_FILE


def ticket_multipliers(ledger: list[dict], season: str) -> dict[str, float]:
    """team -> its ticket price over fin.TICKET in `season`, before buzz: its
    market times the demand last season's crowds set (fin.ticket_demand)."""
    prev = season_after(season, -1)
    fills = {r["TEAM"]: _num(r.get("AVG_ATTENDANCE")) / fin.SEATS for r in ledger
             if r["SEASON"] == prev and _num(r.get("AVG_ATTENDANCE"))}
    lf = sum(fills.values()) / len(fills) if fills else None
    return {r["TEAM"]: (_num(r.get("MARKET")) or 1.0) * fin.ticket_demand(fills.get(r["TEAM"]), lf)
            for r in ledger if r["SEASON"] == season}


def gate_as_of(season: str, day: str, market: dict[str, float], buzz_before: dict, level: float,
               attendance: Optional[list[dict]] = None) -> dict[str, float]:
    """team -> GATE as the ledger books it at the end of `day`.

    The ledger's own sum, cut to the games played by then: each home game's
    crowd (the ledger's attendance file) at the ticket price, the team's market
    and its buzz going into the game, projected to a full season and put in
    `level`'s money. Without this a rebuilt day took the gate per game of every
    game played up to now.
    """
    if attendance is None:
        attendance = read_csv(ATTENDANCE_CSV)[1] if ATTENDANCE_CSV.exists() else []
    gate: dict[str, float] = {}
    home: dict[str, float] = {}
    for r in attendance:
        if r["SEASON"] != season or r["gametype"] != "REG" or r["DATE"] > day:
            continue
        h, a = r["HOME"], r["AWAY"]
        g = _num(r["ATTENDANCE"]) * fin.TICKET * market.get(h, 1.0) * (1 + buzz_before.get((season, r["DATE"], h), 0.0))
        for t, share in ([(h, 1.0)] if r["HOME_KNOWN"] == "TRUE" else [(h, 0.5), (a, 0.5)]):
            gate[t] = gate.get(t, 0.0) + share * g
            home[t] = home.get(t, 0.0) + share
    league = sum(gate.values()) / max(1.0, sum(home.values()))
    out = {}
    for t in market:
        per_game = gate[t] / home[t] if home.get(t) else league
        out[t] = level * per_game * fin.REG_HOME_GAMES
    return out


# ── Corrections count back to the start ──────────────────────────────────────
#
# A record is the league as it stood that day. When something on it turns out
# to have been wrong and is fixed later (a contract repriced under a ruling, a
# hold tag fixed, a pick's protection corrected, a staff tenure added), a
# rebuild applies the fix to every earlier day where the fixed field still held
# the value the fix replaced. A real move (a trade, a signing, a release, an
# option, anything a timer does) keeps its date.
#
# Which is which comes from the edit log (`edits.jsonl`, routers/audit.py),
# by how the write was made (`is_correction`), and a fix-shaped write that the
# transaction ledger records as a new transaction is a move all the same (the
# office exercising an option an owner missed, 2026-11-04, ran as a CLI script
# and was applied back to opening night until this rule). In doubt it is a move: applying
# a move back to the start is the bug this module's records exist to prevent.
# Staff tenures aren't in the edit log and need no rule: they carry their own
# dates, so the playoff edge is read from members.json by date. A rating fixed
# in place (`--replace-last-ovr`) reaches the days that used the entry
# (`resolve_ovr`); a new rating is a move. A cap level filled in where there was
# none counts back too (`is_blank_level`): the 27-28 to 30-31 estimates, entered
# 2026-12-25, moved CLE, TOR and PHX 10% in a day on nothing new. Changing a
# level that was already on file is news.

EDITS_FILE = DATA_DIR / "edits.jsonl"
LEDGER_MATCH_SECONDS = 5          # an edit this close to a new ledger transaction is that transaction
PICK_FILES = ("draft-picks.csv", "draft-conveyance-registry.json", "draft-conveyance.json")


def is_correction(e: dict) -> bool:
    """A write that fixes data rather than records a move: a script or the
    office's CLI, a direct bio edit (`PUT /api/players/{slug}`), or the
    pick-structure tool. A transaction, the FA, PDC and TRC paths, waivers,
    a direct roster or pick edit and every timer are moves."""
    m, path = e.get("method"), e.get("path") or ""
    return (m in ("SCRIPT", "CLI") or (m == "PUT" and re.fullmatch(r"/api/players/[^/]+", path) is not None)
            or path.startswith("/api/picks/structure/"))


def league_day_of(ts: str) -> str:
    return datetime.fromisoformat(ts).astimezone(LEAGUE_TZ).date().isoformat()


def classify(edits: list[dict], ledger_created: list[str]) -> list[dict]:
    """Mark each edit, in place, with its league `day` and whether it is a
    `correction`: fix-shaped (`is_correction`) and not written with a new
    ledger transaction (one created within LEDGER_MATCH_SECONDS)."""
    created = sorted(datetime.fromisoformat(c.replace("Z", "+00:00")) for c in ledger_created if c)
    for e in edits:
        e["day"] = league_day_of(e["ts"])
        at = datetime.fromisoformat(e["ts"])
        i = bisect.bisect_left(created, at)
        with_txn = any(abs((created[j] - at).total_seconds()) <= LEDGER_MATCH_SECONDS
                       for j in (i - 1, i) if 0 <= j < len(created))
        e["correction"] = is_correction(e) and not with_txn
    return edits


def load_edits() -> list[dict]:
    """The edit log, classified against the transaction ledger."""
    if not EDITS_FILE.exists():
        return []
    edits = [json.loads(line) for line in EDITS_FILE.read_text().splitlines() if line.strip()]
    ledger = _load_json(TRANSACTIONS_FILE, [])
    rows = ledger if isinstance(ledger, list) else ledger.get("transactions", [])
    return classify(edits, [r.get("created_at") for r in rows])


def _team_of(file: str) -> Optional[str]:
    for suffix in ("-roster.csv", "-deadcap.csv"):
        if file.endswith(suffix):
            return file[:-len(suffix)].upper()
    return None


def _parsed(v):
    if isinstance(v, str) and v[:1] in ("{", "["):
        return json.loads(v)
    return v


def is_blank_level(v) -> bool:
    """A cap level nobody has entered: missing, or the 0 the file starts with."""
    return v in (None, "", 0, "0")


def fill_cap_levels(levels: dict, diff: list[dict]) -> list[str]:
    """Fill in, in place, each level `diff` entered where the log and `levels`
    both had none. Returns the keys filled."""
    filled = []
    for d in diff:
        season, _, field = d["key"].partition(".")
        if "to" not in d or not is_blank_level(d.get("from")):
            continue
        new = {field: _parsed(d["to"])} if field else _parsed(d["to"])
        if not isinstance(new, dict):
            continue
        for k, v in new.items():
            if not is_blank_level(v) and is_blank_level((levels.get(season) or {}).get(k)):
                levels.setdefault(season, {})[k] = v
                filled.append(f"{season}.{k}")
    return filled


def apply_field_corrections(record: dict, day: str, edits: list[dict]) -> list[str]:
    """Apply, in place, every cap level filled in since `day`, and every
    correction to a roster, dead cap or contract field made on or after `day`, where the record still holds the value it
    replaced. A record written after the fix already has it and is left alone.
    Returns what changed."""
    applied = []
    for e in edits:
        if e["day"] >= day and e.get("file") == "cap-levels.json":
            applied += [f'{e["ts"][:16]} {e.get("path")}: cap-levels.json {k}'
                        for k in fill_cap_levels(record["cap_levels"], e.get("diff") or [])]
            continue
        if e["day"] < day or not e["correction"]:
            continue
        f, team = e.get("file") or "", _team_of(e.get("file") or "")
        for d in e.get("diff") or []:
            key, has_from, has_to = d["key"], "from" in d, "to" in d
            if f.endswith("-roster.csv") and team in record["rosters"]:
                roster = record["rosters"][team]
                if has_to and not has_from and key not in roster:
                    roster.append(key)
                elif has_from and not has_to and key in roster:
                    roster.remove(key)
                else:
                    continue
            elif f.endswith("-deadcap.csv") and team in record["deadcap"]:
                rows = record["deadcap"][team]
                slug, _, col = key.partition(".")
                mine = [r for r in rows if r.get("SLUG") == slug]
                if not col and has_to and not has_from and not mine:
                    rows.append(_parsed(d["to"]))
                elif not col and has_from and not has_to and len(mine) == 1 and mine[0] == _parsed(d["from"]):
                    rows.remove(mine[0])
                elif col and len(mine) == 1 and (mine[0].get(col) or "") == (d.get("from") or ""):
                    mine[0][col] = d.get("to") or ""
                else:
                    continue
            elif f == "player-bios.json":
                slug, _, rest = key.partition(".")
                field, _, sub = rest.partition(".")
                bio = record["bios"].get(slug)
                if bio is None or field not in BIO_FIELDS or field == "name":
                    continue
                if sub:
                    part = bio.get(field) or {}
                    if part.get(sub) != d.get("from"):
                        continue
                    if has_to and d["to"] is not None:
                        part[sub] = d["to"]
                    else:
                        part.pop(sub, None)
                    bio[field] = part
                else:
                    if bio.get(field) != _parsed(d.get("from")):
                        continue
                    if has_to:
                        bio[field] = _parsed(d["to"])
                    else:
                        bio.pop(field, None)
            else:
                continue
            applied.append(f"{e['ts'][:16]} {e.get('path') or e.get('method')}: {f} {key}")
    return applied


def _store_entries(store: Optional[dict]) -> dict:
    """The pick store as entries a correction can replace one at a time."""
    if not store:
        return {}
    out = {("pick", p["year"], p["round"], p["orig"]): p for p in store.get("picks") or []}
    for part in ("swap_groups", "binary_swaps", "chains"):
        out.update({(part, k): v for k, v in (store.get(part) or {}).items()})
    out.update({("ladder", x.get("id")): x for x in store.get("ladders") or []})
    return out


def _store_from(entries: dict, template: dict) -> dict:
    """A pick store from entries, in the template's order, new ones after."""
    picks = [entries[k] for k in (("pick", p["year"], p["round"], p["orig"]) for p in template.get("picks") or [])
             if k in entries]
    seen = {("pick", p["year"], p["round"], p["orig"]) for p in picks}
    picks += [v for k, v in sorted(entries.items(), key=lambda kv: str(kv[0])) if k[0] == "pick" and k not in seen]
    ladders = [entries[("ladder", x.get("id"))] for x in template.get("ladders") or [] if ("ladder", x.get("id")) in entries]
    seen = {("ladder", x.get("id")) for x in ladders}
    ladders += [v for k, v in sorted(entries.items(), key=lambda kv: str(kv[0])) if k[0] == "ladder" and k not in seen]
    out = {**template, "picks": picks, "ladders": ladders}
    for part in ("swap_groups", "binary_swaps", "chains"):
        out[part] = {k[1]: v for k, v in entries.items() if k[0] == part}
    return out


def pick_corrections(season: str, edits: list[dict], days: list[str], record_of) -> tuple[list[dict], list[str]]:
    """Each pick-structure correction as the entries it changed: (day, before,
    after), read off the records of the day before it and the day it was made.
    A day that also had a real pick move can't be told apart and is skipped,
    with a note; so is a correction with no record either side of it."""
    fixed = sorted({e["day"] for e in edits if e["correction"] and e.get("file") in PICK_FILES})
    moved = {e["day"] for e in edits if not e["correction"] and e.get("file") in PICK_FILES}
    out, notes = [], []
    for D in fixed:
        if not days or D <= days[0] or D > days[-1]:
            continue          # every record already has it, or none is old enough to need it
        before_days = [d for d in days if d < D]
        if D not in days:
            notes.append(f"pick correction on {D}: no record that day, not applied back")
            continue
        P = before_days[-1]
        if any(P < m <= D for m in moved):
            notes.append(f"pick correction on {D}: a real pick move the same day, not applied back")
            continue
        a, b = _store_entries(record_of(P)["picks"]), _store_entries(record_of(D)["picks"])
        changed = {k for k in set(a) | set(b) if a.get(k) != b.get(k)}
        out.append({"day": D, "before": {k: a.get(k) for k in changed}, "after": {k: b.get(k) for k in changed}})
    return out, notes


def apply_pick_corrections(record: dict, day: str, fixes: list[dict]) -> list[str]:
    """Apply, in place, every later pick correction whose entries the record
    still holds as they were before it."""
    applied = []
    if not record.get("picks"):
        return applied
    entries = _store_entries(record["picks"])
    for fx in fixes:
        if fx["day"] <= day:
            continue
        for k, was in fx["before"].items():
            if entries.get(k) != was:
                continue
            if fx["after"][k] is None:
                entries.pop(k, None)
            else:
                entries[k] = fx["after"][k]
            applied.append(f"pick correction {fx['day']}: {'/'.join(map(str, k))}")
    if applied:
        record["picks"] = _store_from(entries, record["picks"])
    return applied


def resolve_ovr(record: dict, history: dict) -> list[str]:
    """Set each recorded rating, in place, to its entry as the OVR log holds it
    now, so an entry fixed in place reaches every day that used it. The entry
    is found by its index and date; one replaced in place (same index, a date
    no older) is the fix. A rating appended since is a later update and is left
    out. Returns what changed."""
    applied = []
    for s, ref in record["ovr"].items():
        i, label, value = ref
        h = history.get(s) or []
        if i is None or i >= len(h) or h[i].get("ovr") is None:
            continue
        if h[i].get("date") == label or (h[i].get("date") or "") >= (label or ""):
            new = float(h[i]["ovr"])
            if new != value:
                applied.append(f"rating {s}: {value} -> {new} (entry {i} fixed)")
                ref[2] = new
    return applied


class RebuildContext:
    """What a rebuild reads once: the edit log's corrections, the OVR and
    injury logs, members.json. `inputs(day)` is the day's record with every
    later correction applied, plus its injuries and staff edges."""

    def __init__(self, season: str):
        from .auth import load_members
        self.season = season
        self.edits = load_edits()
        self.ovr_log = load_ovr()
        self.injury_log = inj.load_history()
        self.members = load_members()
        self.teams = sorted(VALID_TEAMS)
        self.days = sorted(recorded_days(season))
        self.picks, self.notes = pick_corrections(season, self.edits, self.days,
                                                  lambda d: recorded_inputs(season, d))

    def inputs(self, day: str) -> tuple[dict, list[str]]:
        record = recorded_inputs(self.season, day)
        applied = apply_field_corrections(record, day, self.edits)
        applied += apply_pick_corrections(record, day, self.picks)
        applied += resolve_ovr(record, self.ovr_log)
        record["injuries"] = injuries_as_of(day, self.injury_log)
        record["edges"] = playoff_edges(self.season, day, self.teams, members=self.members)
        return record, applied


# ── The run ──────────────────────────────────────────────────────────────────

def _rating_inputs(results: list[dict]) -> tuple[dict, dict]:
    margin, played = {}, {}
    for g in results:
        d = g["home_pts"] - g["away_pts"]
        margin[g["home"]] = margin.get(g["home"], 0) + d
        margin[g["away"]] = margin.get(g["away"], 0) - d
        played[g["home"]] = played.get(g["home"], 0) + 1
        played[g["away"]] = played.get(g["away"], 0) + 1
    return margin, played


def floored_priors(priors: dict, margin: dict, played: dict) -> dict:
    """Priors that make `simulate` rate each team as
    a·prior + (1−a)·margin per game, with a = max(PRIOR_FLOOR, its own fade).

    `simulate` computes (prior·K + margin) / (K + games); this solves that for
    the prior that lands on the floored rating, so the simulator is unchanged.
    """
    K = po.PRIOR_GAMES
    out = {}
    for t, p in priors.items():
        g, m = played.get(t, 0), margin.get(t, 0)
        if not g:
            out[t] = p
            continue
        a = max(PRIOR_FLOOR, K / (K + g))
        target = a * p + (1 - a) * m / g
        out[t] = (target * (K + g) - m) / K
    return out


def season_seed(season: str) -> int:
    """One seed for the whole season, so a day's move is only what changed.

    The simulation's error is ±0.2% of a price on average (up to 0.6%), a third
    of a win's effect. A new seed each day put that error into every daily
    move; with the same seed it is the same error each day and cancels out.
    """
    return 1000 * (season_index(season) + 1)


def compute(season: str, today: str, inputs: Optional[dict] = None) -> dict:
    """Every team's fair value on `today`. Pure; writes nothing.

    `inputs` is the league it is priced on: `live_inputs` (what the hourly run
    passes, and what None means) or a rebuilt day's (`RebuildContext.inputs`:
    its record with later corrections applied, plus its injuries and staff). A recorded day must also carry `results`, the games
    played by its end, and `ledger`, with this season's lines recounted to them
    (`rebuild_history`); without them it raises rather than read today's.
    """
    inputs = live_inputs(season, today) if inputs is None else inputs
    missing = [k for k in INPUT_PARTS + ("injuries", "edges") if k not in inputs]
    if inputs.get("recorded"):
        missing += [k for k in ("results", "ledger") if k not in inputs]
    if missing:
        raise MissingInputs(f"{season} {today}: compute needs {', '.join(missing)}")
    bios, rosters, deadcap = inputs["bios"], inputs["rosters"], inputs["deadcap"]
    ovr_now = {s: float(r[2]) for s, r in inputs["ovr"].items()}
    levels, schedule, store, injuries, edges = (inputs["cap_levels"], inputs["schedule"], inputs["picks"],
                                                inputs["injuries"], inputs["edges"])
    if "results" in inputs:
        results = inputs["results"]
    else:
        index, _ = gh.get_index()
        results = po.season_results(index, season)
    ledger = inputs["ledger"] if "ledger" in inputs else load_ledger()
    teams = sorted(VALID_TEAMS)
    seed = season_seed(season)
    bonus = {t: e["points"] for t, e in edges.items()}

    def payroll_of(t: str, s: str) -> tuple[int, int]:
        return _payroll(t, bios, s, rosters[t], deadcap[t])

    def aprons_in(s: str) -> tuple[Optional[float], Optional[float]]:
        return aprons(s, season, levels)

    def cap_in(s: str) -> Optional[float]:
        return cap_level(s, season, levels)

    total = HORIZON
    seasons = [season_after(season, k) for k in range(total)]
    first_draft = 2000 + int(season[3:5])

    # This season: the odds model with the roster floored in.
    rostered = {t: {s: ovr_now[s] for s in rosters[t] if s in ovr_now
                    and (bios.get(s) or {}).get("type") not in ("draft-rights", "dead")} for t in teams}
    strength0 = {t: _strength(list(rostered[t].values())) for t in teams}
    # This season's rating is the rest of it, so it counts who is hurt for how much of that.
    left = unplayed_games(schedule, results)
    healthy_or_not = {t: injured_strength(t, rostered[t], injuries, left) for t in teams}
    priors0 = po.roster_priors({t: v[0] for t, v in healthy_or_not.items()})
    margin, played = _rating_inputs(results)
    sims = [po.simulate(results, schedule, floored_priors(priors0, margin, played), sims=SIMS_NOW, seed=seed,
                        playoff_bonus=bonus, draft_samples=DRAFT_SAMPLES)]

    # Later seasons: who is on the books, aged, filled and pulled to the middle.
    rep_ovr, rep_pay = replacement(teams, bios, ovr_now, season, rosters)
    cap_now = cap_in(season)

    def rep_pay_in(s: str) -> float:
        """Replacement salary, grown with the cap like every other salary."""
        cap_s = cap_in(s)
        return rep_pay * (cap_s / cap_now) if cap_s and cap_now else rep_pay

    # Every NB¥ the ledger's formulas give is PRICE_BASE money (fin.price_level).
    base_cap = _cap_levels_for(fin.PRICE_BASE, levels)["cap"]

    def level(s: str) -> float:
        return fin.price_level(s, cap_in(s), base_cap)
    later_books, strengths = {}, [strength0]
    kept: dict[str, dict[str, float]] = {t: {} for t in teams}
    signed: dict[str, list[dict]] = {t: [] for t in teams}   # free agents signed so far, with their base OVR
    gone: set[str] = set()
    went: dict[tuple[str, str], str] = {}                    # (season, slug) -> the team that signed him
    drafted: dict[str, list[dict]] = {t: [] for t in teams}

    def filled(ovrs: list[float]) -> Optional[float]:
        return _strength(ovrs + [rep_ovr] * max(0, len(po.MINUTES) - len(ovrs)))

    def draft_orders(drafts: int) -> list[list[list[str]]]:
        """The sampled orders of the first `drafts` drafts. A draft after the
        last simulated season reuses it, shifted a sample per year, so two
        drafts aren't the same order."""
        out = []
        for d in range(drafts):
            o = sims[min(d, len(sims) - 1)]["draft_orders"]
            shift = max(0, d - (len(sims) - 1))
            out.append(o[shift:] + o[:shift])
        return out

    def pick_gain(odds: list[dict], t: str, k: int, ovrs: list[float], base: Optional[float]) -> float:
        """What the picks of every draft before season k add to it: each slot a
        pick can land at, by its chance, the strength its player adds to the
        top eight. A pick below replacement level is cut for one: never a loss."""
        if base is None:
            return 0.0
        gain = 0.0
        for kd, draft in enumerate(odds):
            if kd >= k:
                break
            for (_, rnd, _), dist in (draft.get(t) or {}).items():
                for slot, p in dist.items():
                    with_him = filled(ovrs + [aged_ovr(rookie_ovr(slot), ROOKIE_AGE[rnd], k - kd - 1)])
                    gain += p * max(0.0, with_him - base)
        return gain

    for k in range(1, total):
        # Every draft before season k, resolved on the simulated seasons before it.
        odds = pick_odds(store, first_draft, draft_orders(k))
        s = seasons[k]
        a1, a2 = aprons_in(s)
        cap_s = cap_in(s)
        carried = {t: sum(p["money"] for p in signed[t]) for t in teams}
        # Free agents signed in an earlier projected season stay, a year older.
        carry = {t: [{**p, "raw": aged_ovr(p["base"], age_in((bios.get(p["slug"]) or {}).get("dob"), season), k)}
                     for p in signed[t]] for t in teams}
        for t in teams:
            for p in carry[t]:
                p["ovr"] = blend(p["raw"], p["w"], rep_ovr)
        core = {t: contract_strength(t, s, k, bios, ovr_now, rosters[t], rep_ovr,
                                     [p["ovr"] for p in carry[t] if p["ovr"] is not None]) for t in teams}
        known = [v for v in core.values() if v is not None]
        core_mean = sum(known) / len(known) if known else 0.0
        bk = {t: books(t, s, k, bios, ovr_now, payroll_of(t, s)[0] + carried[t], a2, kept[t],
                       frozenset(gone), cap_s, roster=rosters[t],
                       need=0.0 if core[t] is None else core_mean - core[t],
                       rep_ovr=rep_ovr, floor_pay=rep_pay_in(s),
                       hard_cap=hard_cap_level(s, season, levels)) for t in teams}
        kept = {t: bk[t]["resigned"] for t in teams}
        for t in teams:
            bk[t]["players"] += carry[t]
            bk[t]["standard"] += sum(p["w"] for p in signed[t])
            bk[t]["fa_money"] = carried[t]
            bk[t]["fa_signed"] = []
        if cap_s:
            exc = exceptions(s, season, levels)
            pay_now = {t: payroll_of(t, s)[0] + bk[t]["resign_money"] + carried[t] for t in teams}
            budgets = {t: fa_budget(pay_now[t], cap_s, a1, a2, exc) for t in teams}
            spots = {t: max(0, ROSTER_FILL - bk[t]["standard"]) for t in teams}
            pool = [p for t in teams for p in bk[t]["walked"] if p["slug"] not in gone]
            standing = {x["team"]: x["rating"] for x in sims[k - 1]["teams"]}
            for t, got in free_agency(pool, budgets, spots, cap_s, rep_ovr, rep_pay_in(s), standing).items():
                for p in got:
                    base = ovr_now.get(p["slug"])
                    signed[t].append({"slug": p["slug"], "kind": "fa", "two_way": False, "base": base,
                                      "money": p["money"], "from": p["from"], "w": p["w"]})
                    bk[t]["players"].append({**p, "raw": p["ovr"], "ovr": blend(p["ovr"], p["w"], rep_ovr)})
                    bk[t]["standard"] += p["w"]
                    bk[t]["fa_money"] += p["money"]
                    bk[t]["fa_signed"].append({"slug": p["slug"], "ovr": round(p["ovr"], 1),
                                               "salary": p["salary"], "chance": round(p["w"], 3),
                                               "from": p["from"]})
                    gone.add(p["slug"])
                    went[(s, p["slug"])] = t
        later_books[s] = bk
        st = {}
        for t in teams:
            ovrs = [p["ovr"] for p in bk[t]["players"] if p["ovr"] is not None and not p["two_way"]]
            base = filled(ovrs)
            # The draft just before this season, as the page lists it: each
            # pick's chance of being this team's, and where it lands when it is.
            for pk, dist in sorted((odds[k - 1].get(t) or {}).items()):
                share = sum(dist.values())
                slot = sum(sl * p for sl, p in dist.items()) / share
                drafted[t].append({"year": pk[0], "round": pk[1], "orig": pk[2], "share": round(share, 3),
                                   "slot": round(slot), "ovr": round(rookie_ovr(slot), 1)})
            st[t] = None if base is None else base + pick_gain(odds, t, k, ovrs, base)
        strengths.append(st)
        pri = {t: v * REVERT ** k for t, v in po.roster_priors(st).items()}
        sims.append(po.simulate([], schedule, pri, sims=SIMS_LATER, seed=seed + k, playoff_bonus=bonus,
                                draft_samples=DRAFT_SAMPLES))
    # The outlook season (see OUTLOOK_YEARS).
    k_out = total - 1 + OUTLOOK_YEARS
    odds_out = pick_odds(store, first_draft, draft_orders(k_out))
    outlook_strength = {}
    for t in teams:
        if total > 1:
            held_players = later_books[seasons[-1]][t]["players"]
            ovrs = [blend(aged_ovr(p.get("raw", p["ovr"]), age_in((bios.get(p["slug"]) or {}).get("dob"), seasons[-1]),
                                   OUTLOOK_YEARS), p.get("w", 1.0), rep_ovr)
                    for p in held_players if p["ovr"] is not None and not p["two_way"]]
        else:
            ovrs = list(rostered[t].values())
        base = filled(ovrs)
        outlook_strength[t] = None if base is None else base + pick_gain(odds_out, t, k_out, ovrs, base)
    pri = {t: v * REVERT ** (total - 1) for t, v in po.roster_priors(outlook_strength).items()}
    outlook_sim = po.simulate([], schedule, pri, sims=SIMS_LATER, seed=seed + k_out, playoff_bonus=bonus)
    outlook_rows = {r["team"]: r for r in outlook_sim["teams"]}
    rows = [{r["team"]: r for r in run["teams"]} for run in sims]

    # Stars: the league's top STAR_COUNT OVRs on the books that season, softened (`star_shares`).
    def star_counts(k: int) -> dict[str, float]:
        pool = []
        for t in teams:
            if k == 0:
                pool += [(ovr_now[s], t, 1.0) for s in rosters[t] if s in ovr_now
                         and contract_year(bios.get(s) or {}, season) == "contract"]
            else:
                pool += [(p.get("raw", p["ovr"]), t, p.get("w", 1.0))
                         for p in later_books[seasons[k]][t]["players"] if p["ovr"] is not None]
        return star_shares(pool, teams)
    stars = [star_counts(k) for k in range(total)]
    away = [sum(min(fin.STAR_CAP, v) for v in st.values()) / len(teams) for st in stars]

    # What has already happened, from the ledger.
    led = {(r["SEASON"], r["TEAM"]): r for r in ledger}
    league0_rows = [r for r in ledger if r["SEASON"] == "20-21"]
    league0 = (sum(_num(r["REVENUE"]) for r in league0_rows) / len(league0_rows)) if league0_rows else None
    played_home = {t: 0 for t in teams}
    for g in results:
        played_home[g["home"]] += 1
    sched_home = {t: 0 for t in teams}
    for g in schedule:
        if g["home_team"] in sched_home:
            sched_home[g["home_team"]] += 1

    # Market: this season's is the ledger's; each later one grows from the
    # season before's simulated finish and win %, re-centred as the ledger does.
    # Buzz: this season's runs from today's (the ledger's) toward what the
    # rating sustains; a later season's is its rating's. Each season's average
    # feeds the next one's market, as in the ledger.
    buzz_now = {t: _num((led.get((season, t)) or {}).get("BUZZ")) for t in teams}
    buzz_avg_so_far = {t: _num((led.get((season, t)) or {}).get("BUZZ_AVG")) for t in teams}
    buzz = [{} for _ in range(total)]
    for t in teams:
        r0 = rows[0][t]
        games0 = r0["games"] or 82
        played = r0["w"] + r0["l"]
        rest = rest_of_season_buzz(buzz_now[t], r0["rating"], games0 - played)
        buzz[0][t] = {"rest": rest, "season": (played * buzz_avg_so_far[t] + (games0 - played) * rest) / games0}
        for k in range(1, total):
            b = rating_buzz(rows[k][t]["rating"])
            buzz[k][t] = {"rest": b, "season": b}
    mkt = [{t: _num((led.get((season, t)) or {}).get("MARKET")) or 1.0 for t in teams}]
    for k in range(1, total):
        mkt.append(fin.recentre({t: fin.market_next(mkt[k - 1][t], all_finishes(rows[k - 1][t]),
                                                    rows[k - 1][t]["proj_w"] / (rows[k - 1][t]["games"] or 82),
                                                    buzz[k - 1][t]["season"])
                                 for t in teams}))

    mkt_out = fin.recentre({t: fin.market_next(mkt[-1][t], all_finishes(rows[-1][t]),
                                               rows[-1][t]["proj_w"] / (rows[-1][t]["games"] or 82),
                                               buzz[-1][t]["season"]) for t in teams})

    # Payroll and tax for every team first: the tax is paid out in equal
    # shares to every team that paid none, as the ledger's TAX_SHARE is.
    pay = [{} for _ in range(total)]
    tax_share = [{} for _ in range(total)]
    for k, s in enumerate(seasons):
        for t in teams:
            contracted, dead = payroll_of(t, s)
            payroll = float(contracted)
            if k:
                bk = later_books[s][t]
                payroll += bk["resign_money"] + bk["fa_money"] + max(0, ROSTER_FILL - bk["standard"]) * rep_pay_in(s)
            pay[k][t] = (payroll, dead, fin.luxury_tax(payroll, aprons_in(s)[0], cap_in(s)))
        pool = sum(v[2] for v in pay[k].values())
        clean = {t: clean_chance(pay[k][t][0], pay[k][t][2], aprons_in(s)[0], cap_in(s) if k else None)
                 for t in teams}
        n_clean = sum(clean.values())
        tax_share[k] = {t: (pool * clean[t] / n_clean if n_clean else 0.0) for t in teams}

    # Bandwagon finishes: actual results before this season, simulated after.
    past_of = {t: [{(led.get((season_after(season, -b), t)) or {}).get("PLAYOFF_RESULT", ""): 1.0}
                   for b in (1, 2, 3)] for t in teams}
    finish_of = {t: [finish_probs(rows[k][t]) for k in range(total)] for t in teams}
    bws = [{t: expected_bandwagon((finish_of[t][:k][::-1] + past_of[t])[:3]) for t in teams} for k in range(total)]

    # Ticket prices (fin.ticket_demand): this season's off last season's
    # crowds in the ledger, as the ledger set them; a later season's off the
    # season before's projected fill. The outlook's off the last projected one.
    def wp(row: dict) -> float:
        return row["proj_w"] / (row["games"] or 82)
    fills = {}
    for t in teams:
        att = _num((led.get((season_after(season, -1), t)) or {}).get("AVG_ATTENDANCE"))
        if att:
            fills[t] = att / fin.SEATS
    demand = []
    for k in range(total + 1):
        lf = sum(fills.values()) / len(fills) if fills else None
        demand.append({t: fin.ticket_demand(fills.get(t), lf) for t in teams})
        if k < total:
            fills = {t: game_fill(wp(rows[k][t]), stars[k][t], away[k], bws[k][t], demand[k][t]) for t in teams}
    demand_out = demand.pop()

    out_teams = []
    for t in teams:
        r0 = rows[0][t]
        games = r0["games"] or 82
        left = games - r0["w"] - r0["l"]
        f = left / games if games else 1.0
        past, expected_finish = past_of[t], finish_of[t]

        years = []
        for k, s in enumerate(seasons):
            r = rows[k][t]
            p = level(s)
            bw = bws[k][t]
            dm = demand[k][t]
            if k == 0:
                rest_wp = (r["proj_w"] - r["w"]) / left if left else 0.5
                ledger_row = led.get((s, t)) or {}
                # The ledger's gate is in this season's money; the formulas below aren't.
                gate_so_far = (_num(ledger_row.get("GATE")) * _num(ledger_row.get("HOME_GAMES")) / fin.REG_HOME_GAMES / p
                               if ledger_row else 0.0)
                home_left = max(0, sched_home[t] - played_home[t])
                gate_left = home_left * gate_per_game(rest_wp, stars[0][t], away[0], bw,
                                                      mkt[0][t] * (1 + buzz[0][t]["rest"]), dm)
                gate = gate_so_far + gate_left
            else:
                gate = fin.REG_HOME_GAMES * gate_per_game(wp(r), stars[k][t], away[k], bw,
                                                          mkt[k][t] * (1 + buzz[k][t]["rest"]), dm)
            rev = {key: v * p for key, v in season_revenue(gate, r, stars[k][t], mkt[k][t],
                                                            buzz[k][t]["season"], s, dm).items()}
            # The tax share is profit, not revenue the sale's multiple prices (the ledger's valuation).
            share = tax_share[k][t]

            payroll, dead, tax = pay[k][t]
            ops = p * (fin.ARENA_OPS_PER_GAME * fin.REG_HOME_GAMES + fin.TEAM_OPS)
            costs = payroll + tax + ops

            # Valued as of opening night (the docstring's Discounting): this season counts
            # whole, the part already played at what the ledger booked.
            cash_rev, cash_cost = rev["revenue"] + share, costs
            when = k + 0.5
            years.append({
                "season": s, "strength": None if strengths[k][t] is None else round(strengths[k][t], 2),
                "rating": r["rating"] if k == 0 else round(r["prior"], 2),
                "proj_w": r["proj_w"], "games": r["games"],
                **{key: r[key] for key in ("playoffs", "second_round", "conf_finals", "finals", "title")},
                "stars": round(stars[k][t], 2), "bandwagon": round(bw, 4), "market": round(mkt[k][t], 3),
                "ticket_demand": round(dm, 4),
                "buzz": round(buzz[k][t]["season"], 4),
                **{key: round(v) for key, v in rev.items()},
                "tax_share": round(share),
                "payroll": round(payroll), "dead_money": dead, "tax": round(tax), "ops": round(ops),
                "costs": round(costs), "profit": round(rev["revenue"] + share - costs),
                "cash_in": round(cash_rev), "cash_out": round(cash_cost),
                "pv_in": round(cash_rev * discount(when)), "pv_out": round(cash_cost * discount(when)),
                "players": (round(sum(p.get("w", 1.0) for p in later_books[s][t]["players"]), 1) if k else None),
                "fa_signed": ([{**p, "name": (bios.get(p["slug"]) or {}).get("name")}
                               for p in later_books[s][t]["fa_signed"]] if k else None),
                "walked": ([{"slug": p["slug"], "name": (bios.get(p["slug"]) or {}).get("name"),
                             "ovr": None if p["ovr"] is None else round(p["ovr"], 1), "chance": round(p["w"], 3),
                             "to": went.get((s, p["slug"]))}
                            for p in later_books[s][t]["walked"]] if k else None),
            })

        # The sale: the ledger's valuation on the three projected seasons plus
        # the outlook season. Pricing it on the seasons after the horizon, each
        # projected like the others, was tried (2026-10-27) and rejected: the
        # far projection pulls every team to .500, which cut the spread from
        # 2.3x to 1.7-2.0x. The outlook holds the roster instead.
        held = years
        end = seasons[HORIZON - 1]
        titles_before = sum((led.get((season_after(season, -b), t)) or {}).get("PLAYOFF_RESULT") == "Champion"
                            for b in range(1, fin.BRAND_WINDOW - HORIZON + 1))
        exp_titles = titles_before + sum(y["title"] for y in held)
        ro = outlook_rows[t]
        b_out = rating_buzz(ro["rating"])
        bw_out = expected_bandwagon((expected_finish[::-1] + past)[:3])
        gate_out = fin.REG_HOME_GAMES * gate_per_game(wp(ro), stars[-1][t], away[-1],
                                                      bw_out, mkt_out[t] * (1 + b_out), demand_out[t])
        rev_out = level(season_after(season, k_out)) * season_revenue(gate_out, ro, stars[-1][t], mkt_out[t],
                                                                      b_out, season_after(season, k_out),
                                                                      demand_out[t])["revenue"]
        trailing = (sum(y["revenue"] for y in held) + rev_out) / (len(held) + 1)
        multiple = fin.value_multiple(end, league0) if league0 else 0.0
        book = _num((led.get((season, t)) or {}).get("VALUE")) or None
        out_teams.append({
            "team": t, "pv_in": sum(y["pv_in"] for y in held), "pv_out": sum(y["pv_out"] for y in held),
            "_multiple": multiple, "_brand": 1 + fin.BRAND_PER_TITLE * exp_titles,
            "trailing_revenue": round(trailing), "trailing_profit": round(sum(y["profit"] for y in held) / len(held)),
            "expected_titles": round(exp_titles, 3), "book_value": book,
            "strength_injured": None if healthy_or_not[t][0] is None else round(healthy_or_not[t][0], 2),
            "buzz": round(buzz_now[t], 4),
            "injuries": [{**i, "name": (bios.get(i["slug"]) or {}).get("name")} for i in healthy_or_not[t][1]],
            "w": r0["w"], "l": r0["l"], "season_left": round(f, 4), "years": years,
            "picks": drafted[t],
            "playoff_edge": edges.get(t),
            "outlook": {"season": season_after(season, k_out),
                        "strength": None if outlook_strength[t] is None else round(outlook_strength[t], 2),
                        "proj_w": ro["proj_w"], "revenue": round(rev_out)},
        })

    # The sale (`fin.sale_price`): part revenue multiple, part profit
    # multiple. A loss sells for less, down to a floor.
    lg_rev = sum(x["trailing_revenue"] for x in out_teams) / len(out_teams)
    lg_profit = sum(x["trailing_profit"] for x in out_teams) / len(out_teams)
    w = fin.SALE_PROFIT_WEIGHT
    for x in out_teams:
        multiple, brand = x.pop("_multiple"), x.pop("_brand")
        sale = fin.sale_price(multiple, brand, x["trailing_revenue"], x["trailing_profit"])
        pv_sale = sale * discount(HORIZON)
        value = x["pv_in"] - x["pv_out"] + pv_sale
        parts = value_parts(x["years"], x["outlook"]["revenue"], multiple, brand)
        x.update({"price": round(value / SHARES, 4), "value": round(value),
                  "pv_sale": round(pv_sale), "sale": round(sale),
                  "value_parts": {k: round(v) for k, v in parts.items()}})
    mean_price = sum(x["price"] for x in out_teams) / len(out_teams)
    mean_parts = {k: round(sum(x["value_parts"][k] for x in out_teams) / len(out_teams))
                  for k in out_teams[0]["value_parts"]} if out_teams else {}
    for x in out_teams:
        x["vs_league"] = round(x["price"] / mean_price - 1, 5)
    return {
        "model": MODEL, "season": season, "date": today,
        "computed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "league": {"mean_price": round(mean_price, 4), "replacement_ovr": round(rep_ovr, 1),
                   "replacement_salary": rep_pay, "discount_rate": DISCOUNT_RATE, "shares": SHARES,
                   "sale_profit_weight": w, "sale_profit_multiple": fin.SALE_PROFIT_MULTIPLE,
                   "trailing_revenue": round(lg_rev), "trailing_profit": round(lg_profit),
                   "value_parts": mean_parts},
        "teams": out_teams,
    }


# ── The market price ─────────────────────────────────────────────────────────
#
# Fair value is what a franchise is worth; the market price is what it would
# trade at. The difference is the mood: the market paying more than it should
# for what is recent and exciting. Every part of it comes from something that
# happened, so a day with no game and no news leaves a price where it was
# (apart from old news fading). Nothing is drawn at random.

NEWS_KEEP = 0.97                # a fair-value move's overreaction keeps this much a day (half-life ~3 weeks)
OVERREACT = 0.6                 # a fair-value move is overdone by this much, then fades
FORM_GAMES = 10                 # recent form: the last this many games
FORM_PER_WIN = 0.01             # per win above what the model expected going into them
FORM_CAP = 0.06
STREAK_FROM = 3                 # a streak counts past this many games
STREAK_PER_GAME = 0.0075
STREAK_CAP = 0.03
GLOW = {"Champion": 0.05, "Runner-Up": 0.02}   # last season's finalists
GLOW_GAMES = 41                 # the glow is gone by this many games played
MOOD_CAP = 0.10                 # the whole mood, either way
SEASON_GAMES = 82


def title_glow(season: str, brackets: Optional[list[dict]] = None) -> dict[str, float]:
    """Last season's finalists: team -> the glow it starts this season with."""
    if brackets is None:
        brackets = read_csv(BRACKETS_CSV)[1] if BRACKETS_CSV.exists() else []
    last = season_after(season, -1)
    for b in brackets:
        if b.get("SEASON") == last and str(b.get("ROUND")) == "4" and b.get("WINNER"):
            loser = b["T2"] if b["WINNER"] == b["T1"] else b["T1"]
            return {b["WINNER"]: GLOW["Champion"], loser: GLOW["Runner-Up"]}
    return {}


def _cap(x: float, cap: float) -> float:
    return max(-cap, min(cap, x))


def market_series(rows: list[dict], glow: Optional[dict[str, float]] = None) -> list[dict]:
    """Set every row's `market` price per team, oldest first, in place.

    One season's rows, a day apart. A team's games are read off its record
    from one row to the next. The mood is the sum of, capped at MOOD_CAP:

      news    OVERREACT of each day's fair-value move, fading by NEWS_KEEP a day
      form    FORM_PER_WIN per win in the last FORM_GAMES above what the model
              expected going into them (its projected win % on the day before
              the first of them), up to FORM_CAP
      streak  STREAK_PER_GAME per game of a win or loss streak past STREAK_FROM,
              up to STREAK_CAP
      glow    last season's finalists (`title_glow`), fading to nothing by
              GLOW_GAMES games played
    """
    glow = glow or {}
    news: dict[str, float] = {}
    last: dict[str, float] = {}
    record: dict[str, tuple[int, int]] = {}
    games: dict[str, list[tuple[bool, float]]] = {}   # (won, expected win % going in)
    expect: dict[str, float] = {}
    for row in rows:
        for t, x in row["teams"].items():
            fv_now = x["price"]
            move = math.log(fv_now / last[t]) if last.get(t) else 0.0
            news[t] = NEWS_KEEP * news.get(t, 0.0) + OVERREACT * move
            last[t] = fv_now

            w0, l0 = record.get(t, (0, 0))
            w, l = x.get("w", w0), x.get("l", l0)
            p_in = expect.get(t, 0.5)
            log = games.setdefault(t, [])
            log += [(True, p_in)] * max(0, w - w0) + [(False, p_in)] * max(0, l - l0)
            record[t] = (w, l)
            if x.get("proj_w") is not None:
                expect[t] = min(1.0, max(0.0, x["proj_w"] / SEASON_GAMES))

            recent = log[-FORM_GAMES:]
            form = _cap(FORM_PER_WIN * (sum(won for won, _ in recent) - sum(p for _, p in recent)), FORM_CAP)
            run = 0
            for won, _ in reversed(log):
                if run and (won != (run > 0)):
                    break
                run += 1 if won else -1
            streak = math.copysign(min(STREAK_CAP, STREAK_PER_GAME * max(0, abs(run) - STREAK_FROM)), run) if run else 0.0
            shine = glow.get(t, 0.0) * max(0.0, 1 - (w + l) / GLOW_GAMES)
            mood = _cap(news[t] + form + streak + shine, MOOD_CAP)
            x["market"] = round(fv_now * math.exp(mood), 4)
            x["mood"] = round(mood, 5)
            x["mood_parts"] = {"news": round(news[t], 5), "form": round(form, 5),
                               "streak": round(streak, 5), "glow": round(shine, 5)}
    return rows


def write_history(rows: list[dict]) -> None:
    """Save the history, every season's market price recomputed first."""
    rows.sort(key=lambda r: (r["season"], r["date"]))
    for season in {r["season"] for r in rows}:
        market_series([r for r in rows if r["season"] == season], title_glow(season))
    _atomic_write(HISTORY_FILE, "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows))


# ── Runs and history ─────────────────────────────────────────────────────────

HISTORY_KEYS = ("price", "vs_league", "pv_in", "pv_out", "pv_sale", "w", "l")


def _history_row(run: dict) -> dict:
    return {"date": run["date"], "season": run["season"], "model": run["model"],
            "teams": {x["team"]: {**{k: x[k] for k in HISTORY_KEYS},
                                  "strength": x["years"][0]["strength"],
                                  "strength_injured": x["strength_injured"],
                                  "proj_w": x["years"][0]["proj_w"],
                                  "title": x["years"][0]["title"],
                                  "payroll": x["years"][0]["payroll"]}
                      for x in run["teams"]}}


def read_history(season: Optional[str] = None) -> list[dict]:
    if not HISTORY_FILE.exists():
        return []
    out = []
    for line in HISTORY_FILE.read_text().splitlines():
        if line.strip():
            row = json.loads(line)
            if season is None or row.get("season") == season:
                out.append(row)
    return out


def save_run(run: dict, inputs: dict) -> None:
    """Write the current run and make it the day's row in the history (one row
    per date), with `inputs`, what it was priced on, as the day's record."""
    record_inputs(run["season"], run["date"], inputs)
    rows = [r for r in read_history() if not (r["date"] == run["date"] and r["season"] == run["season"])]
    rows.append({**_history_row(run), "injuries": injury_signature(inputs["injuries"])})
    write_history(rows)
    _attach_market(run, rows)
    _atomic_write(CURRENT_FILE, json.dumps(run, indent=1))


def _attach_market(run: dict, rows: list[dict]) -> None:
    """Copy the run's day's market price and mood from the history onto the run."""
    day = next((r for r in rows if r["season"] == run["season"] and r["date"] == run["date"]), None)
    if day:
        for x in run["teams"]:
            m = day["teams"].get(x["team"]) or {}
            x["market"], x["mood"], x["mood_parts"] = m.get("market"), m.get("mood"), m.get("mood_parts")


def _refresh_current_market() -> None:
    run = _load_json(CURRENT_FILE, None)
    if run:
        _attach_market(run, read_history(run["season"]))
        _atomic_write(CURRENT_FILE, json.dumps(run, indent=1))


def rebuild_history(season: str, days: list[str], results: Optional[list[dict]] = None,
                    write: bool = True, report: Optional[dict] = None) -> list[dict]:
    """Recompute the history rows for `days` with the current model and save them.

    Each day is priced on its own recorded inputs (`recorded_inputs`): the
    rosters, contracts, ratings and picks as they stood at its end, never
    today's, with every correction made since applied back
    (`RebuildContext`); injuries by report date and staff by tenure dates.
    `report`, when given, is filled with day -> the corrections applied to it. If any day has none, MissingInputs is raised before anything
    is computed or written. A day's row holds the games played by the end of
    that day (game date, not when the box score was committed), with buzz,
    home games and the gate so far recounted from them as the ledger counts
    them. A day with no row yet is marked `backfill`; a day that already had
    one keeps its mark. `write=False` returns the rows and saves nothing.
    The record check comes first, so a missing day stops it before anything.
    """
    have = recorded_days(season)
    missing = [d for d in days if d not in have]
    if missing:
        raise MissingInputs(f"{season}: no recorded inputs for {', '.join(missing)}")
    if results is None:
        index, _ = gh.get_index()
        results = po.season_results(index, season)
    ledger = load_ledger()
    attendance = read_csv(ATTENDANCE_CSV)[1] if ATTENDANCE_CSV.exists() else []
    # The ticket's multiplier on TICKET for each home team: market × demand.
    market = ticket_multipliers(ledger, season)
    ctx = RebuildContext(season)
    old = {r["date"]: r for r in read_history(season)}
    new = {}
    for d in days:
        inputs, applied = ctx.inputs(d)
        if report is not None:
            report[d] = applied
        played = [g for g in results if g["date"] <= d]
        home = {}
        for g in played:
            home[g["home"]] = home.get(g["home"], 0) + 1
        # Buzz as it stood that day, from the same games, as the ledger counts it.
        b_before, b_avg, b_last = fin.buzz_series(sorted(
            ({"season": season, "date": g["date"], "home": g["home"], "away": g["away"],
              "pts": {g["home"]: g["home_pts"], g["away"]: g["away_pts"]}, "wl": {}} for g in played),
            key=lambda g: (g["date"], g["home"], g["away"])))
        gates = gate_as_of(season, d, market, b_before, price_level_of(season, inputs["cap_levels"]), attendance)
        led = [dict(r, GATE=gates.get(r["TEAM"], 0.0), HOME_GAMES=str(home.get(r["TEAM"], 0)),
                    BUZZ=b_last.get((season, r["TEAM"]), 0.0), BUZZ_AVG=b_avg.get((season, r["TEAM"]), 0.0))
               if r["SEASON"] == season else r for r in ledger]
        row = _history_row(compute(season, d, {**inputs, "results": played, "ledger": led}))
        row["injuries"] = injury_signature(inputs["injuries"])
        if old.get(d, {"backfill": True}).get("backfill"):
            row["backfill"] = True
        new[d] = row
    if write:
        rows = [r for r in read_history() if not (r["season"] == season and r["date"] in new)] + list(new.values())
        write_history(rows)
        _refresh_current_market()
    return list(new.values())


def stale_days(season: str, today: str, results: list[dict]) -> list[str]:
    """Earlier days whose row is missing, no longer counts every game played
    that day, or was priced on a different injury list from the one the reports
    now give for it. A box score or injury report committed after its date
    changes its own day, not the day it arrived. The rows' wins add up to the
    games they counted; `injuries` is the list's signature. A row from before
    signatures were kept (2026-12-24) has none, and is not called stale for it."""
    rows = {r["date"]: r for r in read_history(season)}
    if not rows:
        return []
    log = inj.load_history()
    out, d = [], date.fromisoformat(min(rows))
    while d.isoformat() < today:
        day = d.isoformat()
        r = rows.get(day)
        if (r is None or sum(t["w"] for t in r["teams"].values()) != sum(g["date"] <= day for g in results)
                or r.get("injuries") not in (None, injury_signature(injuries_as_of(day, log)))):
            out.append(day)
        d += timedelta(days=1)
    return out


@router.get("/api/fair-value")
def get_fair_value():
    """The latest run, plus each team's price on the last earlier day."""
    run = _load_json(CURRENT_FILE, None)
    if not run:
        raise HTTPException(status_code=404, detail="No fair value has been computed yet")
    earlier = [r for r in read_history(run["season"]) if r["date"] < run["date"]]
    prev = earlier[-1] if earlier else None
    return {**run, "prev_date": prev["date"] if prev else None,
            "prev": {t: v["price"] for t, v in prev["teams"].items()} if prev else {},
            "prev_market": {t: v.get("market") for t, v in prev["teams"].items()} if prev else {}}


@router.get("/api/fair-value/history")
def get_fair_value_history(season: Optional[str] = None, since: Optional[str] = None):
    """One row per day: every team's price and the PV pieces behind it.

    `since` (YYYY-MM-DD) keeps only days on or after it, so a caller that wants
    the last week (the homepage's Market Movers) doesn't pull the whole season.
    """
    if season is None:
        run = _load_json(CURRENT_FILE, None)
        season = run["season"] if run else None
    days = read_history(season)
    if since:
        days = [d for d in days if d["date"] >= since]
    return {"season": season, "days": days}


@router.get("/api/fair-value/series")
def get_fair_value_series():
    """Every recorded day's market share price per team (fair value plus the
    mood, what the Market tab's Mkt cap is priced on), every season, and
    nothing else: what /stats/team-records ranks its franchise value records
    on. A few KB where `/history` is a few hundred, since it carries no PV
    pieces. `days[i]` is the day `teams[T][i]` was priced on; a team missing
    from a day reads null there. Market cap = price × `shares`. A day with no
    market price yet falls back to its fair value."""
    rows = read_history()
    teams = sorted({t for r in rows for t in r["teams"]})

    def price(x: dict) -> float:
        return round(x.get("market") or x["price"], 4)

    return {
        "shares": SHARES,
        "days": [{"date": r["date"], "season": r["season"]} for r in rows],
        "teams": {t: [price(r["teams"][t]) if t in r["teams"] else None for r in rows]
                  for t in teams},
    }
