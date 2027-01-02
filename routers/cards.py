"""Trading cards: a free pack a day, and a binder that fills up over years.

**Which cards exist.** One per player, per team, per finished season, if he
played MIN_GAMES for that team. A player who only reaches MIN_GAMES across
several teams gets one card, with the team he played most for. His **main
card** is the team he ended the season with, and carries his awards; if that
team has no card, it is the latest team that does. **Traded** is stamped on
every card of a team he did not end the season with, however he left: a trade,
or waived and signed elsewhere. So a main card can be Traded too. A season's
packs open when it has a champion, and its list is frozen to `sets.json` right
then: a later stat correction must not add or remove a card people are
collecting.

**Packs.** One a day (Eastern), claimed by hand while signed in. A missed day
is gone. The season is chosen at the claim, and a claimed pack keeps until it
is opened. PACK_SIZE different cards, drawn evenly from the whole season, with
no help for duplicates: it is meant to be a grind. The last card may be a
Silver (1 in 4 packs) or a Gold (1 in 40).

**Moments.** A card for one big game: a player's line, the score, and a
still from the VOD. Each season has a short hand-picked list in
`moments.json`, and a moment only comes in its own season's packs. Each pack
rolls for one on its own (MOMENT_ODDS), apart from the Silver and Gold, and a
moment is an extra card after the rest. Each is numbered out of MOMENT_RUN and
runs out like a Silver or Gold. A moment doesn't count toward the season's
cards or a team's.

**Buying.** Once today's free pack is taken, a member can buy up to
BUY_LIMIT more a day (Eastern) at PACK_PRICE NB¥ each, from any season. A
bought pack is the same pack as a free one: same odds, sealed until opened.
The NB¥ is spent, not paid to anyone (kind `card_pack`), and the debit and the
sealed pack are saved as one step through `wallet.commit`.

**Gifts.** An admin can give every member one extra sealed pack, with a
guaranteed Silver or Gold if they like (`POST /api/cards/gift`). Each gift has a
name, and nobody gets the same one twice. It doesn't touch the daily claim.

**Selling.** Members sell each other cards for NB¥: `card_market.py`.

**Showcase.** A member can pin up to SHOWCASE cards they own to the top of
their binder: one copy each, a Base, a numbered Silver, Gold or moment. A pin
on a copy they no longer have is left out when the binder is read.

**Collected** means having any version: a Silver or Gold fills a card's place as
well as a Base does, for the counts and for finishing a team.

**Stock.** Each Silver and Gold is one numbered copy, and a pull uses it up for
good. When a card's copies are gone, that hit lands on another card in the
season that still has some. Base is unlimited.

**The roll happens here, at opening,** never in the browser.

Files, all under `cards/`:

  sets.json             season -> [[team, slug, traded, main], ...] in card order
  moments.json          season -> [{id, slug, team, opp, date, ...}], by hand.
                        Add to it; never take one away once it has been pulled
  hits-{season}.json    every Silver, Gold and moment pulled, one record each, with its
                        owner. One record per copy so copies can change hands.
  members/{name}.json   a member's claim date, sealed packs, Base counts, the
                        last pack opened, the team sets finished, and their
                        showcase
  packs.jsonl           append-only log of every pack opened

Opening writes the hit, then the member. If it dies between the two, the pack
is still sealed and the hit is already on record under the pack's id, so the
next try finds that hit instead of rolling a second one.

The run sizes and pack size are also printed on the pack by the site's
`cards/cards.js`; `tests/test_cards.py` checks the two agree.
"""
from __future__ import annotations

import csv
import json
import random
import re
import secrets
import threading
from collections import Counter
from datetime import datetime, timezone
from typing import Literal, Optional
from urllib.parse import quote, unquote

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

from . import inbox, wallet
from .auth import _resolve_token, get_token_info, load_members, require_admin
from .constants import DATA_DIR, DERIVED_DIR, TRANSACTIONS_FILE, logger
from .game_highs import iter_raw_files
from .league_time import league_today_str
from .storage import _atomic_write, _load_json, _load_json_shared, log_write
from stats_build.pipeline import PLAYER_FIXES, player_slug

router = APIRouter()

CARDS_DIR = DATA_DIR / "cards"
PLAYER_SEASONS_CSV = DERIVED_DIR / "players" / "player_seasons.csv"
STANDINGS_CSV = DERIVED_DIR / "standings" / "standings-history.csv"

MIN_GAMES = 20
PACK_SIZE = 8
ODDS = {"gold": 1 / 40, "silver": 1 / 4}
RUN = {"silver": 99, "gold": 10}
MOMENT_ODDS = 1 / 250
MOMENT_RUN = 10
PACK_PRICE = 500
BUY_LIMIT = 2
SHOWCASE = 5

_cards_lock = threading.Lock()
_rng = random.SystemRandom()


class ClaimIn(BaseModel):
    season: str


class GiftIn(BaseModel):
    gift: str = Field(min_length=1, max_length=60)   # its name: one per member, ever
    season: str
    sure: Optional[Literal["silver", "gold"]] = None
    message: str = Field(min_length=1, max_length=500)


class PinIn(BaseModel):
    season: str
    card: str
    tier: Literal["base", "silver", "gold", "moment"]
    serial: Optional[int] = None


class ShowcaseIn(BaseModel):
    cards: list[PinIn] = Field(max_length=SHOWCASE)


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _save(path, data):
    # Compact: a full binder is thousands of counts, rewritten on every pack.
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(path, json.dumps(data, separators=(",", ":"), ensure_ascii=False))


# ── Sets ─────────────────────────────────────────────────────────────────────

def finished_seasons() -> list[str]:
    """Seasons with a champion on record, oldest first."""
    if not STANDINGS_CSV.exists():
        return []
    with STANDINGS_CSV.open(newline="") as f:
        return sorted({r["SEASON"] for r in csv.DictReader(f) if r.get("PLAYOFF_RESULT") == "Champion"})


def stints(season: str) -> tuple[dict, str]:
    """When each player played for each team, {(team, slug): [first, last]},
    playoffs included, and the last day of the regular season."""
    spans, end = {}, ""
    for s, playoffs, path in iter_raw_files(DATA_DIR):
        if s != season:
            continue
        with path.open(newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                day = r["DATE"].strip()
                span = spans.setdefault((r["TEAM"].strip(), player_slug(PLAYER_FIXES.get(r["PLAYER"], r["PLAYER"]))), [day, day])
                span[0], span[1] = min(span[0], day), max(span[1], day)
                if not playoffs:
                    end = max(end, day)
    return spans, end


def ended_with(spans: dict, end: str) -> dict[str, str]:
    """{slug: team} at the end of the season: the last team he played for, or
    the one that traded for him after that, if he never got into a game there."""
    last: dict[str, tuple[str, str]] = {}
    for (team, slug), (_, day) in spans.items():
        last[slug] = max(last.get(slug, ("", "")), (day, team))
    for t in sorted(_load_json(TRANSACTIONS_FILE, []), key=lambda t: t["date"]):
        if t.get("type") != "trade" or t["date"] > end:
            continue
        for move in t["details"].get("transfers") or []:
            for a in move.get("assets") or []:
                day, team = last.get(a.get("slug"), ("", ""))
                if a.get("type") == "player" and team == move.get("from_team") and t["date"] >= day:
                    last[a["slug"]] = (t["date"], move["to_team"])
    return {slug: team for slug, (_, team) in last.items()}


def flag(cards, season: str) -> list[list]:
    """(team, slug) pairs as [team, slug, traded, main], in the order given."""
    spans, end = stints(season)
    final = ended_with(spans, end)
    main: dict[str, str] = {}
    for team, slug in cards:
        day = spans.get((team, slug), ("", ""))[1]
        if slug not in main or day > spans.get((main[slug], slug), ("", ""))[1]:
            main[slug] = team
    return [[team, slug, final.get(slug, team) != team, main[slug] == team] for team, slug in cards]


def checklist(rows, season: str) -> list[list]:
    """One season's cards as [team, slug, traded, main], by team, then by points."""
    by_player: dict[str, list[dict]] = {}
    for r in rows:
        if r["SEASON"] == season and r["SLUG"] and re.fullmatch(r"[A-Z]{3}", r["TEAM"]) and _num(r["G"]) > 0:
            by_player.setdefault(r["SLUG"], []).append(r)
    cards = []
    for teams in by_player.values():
        teams.sort(key=lambda r: (-_num(r["G"]), -_num(r["MIN"])))
        total = sum(_num(r["G"]) for r in teams)
        for i, r in enumerate(teams):
            if _num(r["G"]) >= MIN_GAMES or (i == 0 and total >= MIN_GAMES):
                cards.append((r["TEAM"], -_num(r["PTS"]), r["SLUG"]))
    return flag([(team, slug) for team, _, slug in sorted(cards)], season)


def _sets() -> dict[str, list[list]]:
    """Every open season's frozen list. Freezes any season that has finished
    since. Call it with the lock held. Don't change what it returns."""
    path = CARDS_DIR / "sets.json"
    sets = _load_json_shared(path, {})
    new = [s for s in finished_seasons() if s not in sets]
    if not new or not PLAYER_SEASONS_CSV.exists():
        return sets
    sets = dict(sets)
    for season in new:
        with PLAYER_SEASONS_CSV.open(newline="") as f:
            cards = checklist(csv.DictReader(f), season)
        if len(cards) >= PACK_SIZE:
            sets[season] = cards
            logger.info("cards: froze the %s set at %d cards", season, len(cards))
    sets = dict(sorted(sets.items()))
    _save(path, sets)
    return sets


def _moments() -> dict[str, list[dict]]:
    return _load_json_shared(CARDS_DIR / "moments.json", {})


def _key(card) -> str:
    return f"{card[0]}:{card[1]}"


def _hits_path(season: str):
    return CARDS_DIR / f"hits-{season}.json"


def _pulled(hits: list[dict], tier: str) -> Counter:
    return Counter(h["card"] for h in hits if h["tier"] == tier)


# ── Members ──────────────────────────────────────────────────────────────────

def _member_path(name: str):
    return CARDS_DIR / "members" / f"{quote(name, safe='')}.json"


def _member(name: str) -> dict:
    return {"claimed": None, "packs": [], "base": {}, "last": None, "teams": {},
            "opened": 0, "gifts": [], **_load_json(_member_path(name), {})}


def _bought_today(m: dict) -> int:
    b = m.get("bought") or {}
    return b.get("n", 0) if b.get("date") == league_today_str() else 0


def _status(name: str) -> dict:
    m = _member(name)
    return {"name": name, "can_claim": m["claimed"] != league_today_str(),
            "can_buy": BUY_LIMIT - _bought_today(m), "nbyen": wallet.balance(name),
            "packs": m["packs"], "opened": m["opened"]}


def _everyone():
    """(name, binder) for each current member who has claimed a pack."""
    members = load_members()
    for path in sorted((CARDS_DIR / "members").glob("*.json")):
        name = unquote(path.stem)
        if name in members:
            yield name, _member(name)


def _owns(name: str, m: dict, pin: dict, hits: list[dict]) -> bool:
    """Whether a member has the copy a showcase pin names. `hits` is the pin's season's."""
    if pin["tier"] == "base":
        return m["base"].get(pin["season"], {}).get(pin["card"], 0) > 0
    return any(h["owner"] == name and h["card"] == pin["card"] and h["tier"] == pin["tier"]
               and h["serial"] == pin["serial"] for h in hits)


def _showcase(name: str, m: dict) -> list[dict]:
    """A member's showcase, less any copy they no longer have."""
    hits: dict[str, list] = {}
    return [p for p in m.get("showcase", [])
            if _owns(name, m, p, hits.setdefault(p["season"], _load_json_shared(_hits_path(p["season"]), [])))]


# ── Packs ────────────────────────────────────────────────────────────────────

def roll(cards: list[list], hits: list[dict], rng=_rng, sure: Optional[str] = None) -> tuple[list, Optional[dict]]:
    """PACK_SIZE different cards, and the hit the last one is, if any. `sure` is
    the tier a gift pack guarantees."""
    pack = rng.sample(cards, PACK_SIZE)
    r = rng.random()
    tier = sure or ("gold" if r < ODDS["gold"] else "silver" if r < ODDS["gold"] + ODDS["silver"] else None)
    if not tier:
        return pack, None
    pulled = _pulled(hits, tier)
    if pulled[_key(pack[-1])] >= RUN[tier]:
        left = [c for c in cards if c not in pack[:-1] and pulled[_key(c)] < RUN[tier]]
        if not left:
            return pack, None
        pack[-1] = rng.choice(left)
    card = _key(pack[-1])
    taken = {h["serial"] for h in hits if h["card"] == card and h["tier"] == tier}
    serial = rng.choice([n for n in range(1, RUN[tier] + 1) if n not in taken])
    return pack, {"card": card, "tier": tier, "serial": serial}


def roll_moment(moments: list[dict], hits: list[dict], rng=_rng) -> Optional[dict]:
    """The moment a pack gets, if any: MOMENT_ODDS, then any of the season's
    moments with a copy left."""
    if not moments or rng.random() >= MOMENT_ODDS:
        return None
    pulled = _pulled(hits, "moment")
    left = [m["id"] for m in moments if pulled[m["id"]] < MOMENT_RUN]
    if not left:
        return None
    card = rng.choice(left)
    taken = {h["serial"] for h in hits if h["card"] == card and h["tier"] == "moment"}
    return {"card": card, "tier": "moment", "serial": rng.choice([n for n in range(1, MOMENT_RUN + 1) if n not in taken])}


def finish_teams(m: dict, season: str, cards: list[list], owned: set, teams, now: str) -> list[str]:
    """Record which of `teams` a member has just completed, and return them."""
    done = [t for t in sorted(teams) if f"{season}:{t}" not in m["teams"]
            and all(_key(c) in owned for c in cards if c[0] == t)]
    for t in done:
        m["teams"][f"{season}:{t}"] = now
    return done


def _open(name: str, pack_id: str) -> dict:
    """Open one of a member's packs. Lock held by the caller."""
    m = _member(name)
    if m["last"] and m["last"]["id"] == pack_id:
        return m["last"]   # a retry, or a second tap: the same cards again
    sealed = next((p for p in m["packs"] if p["id"] == pack_id), None)
    if not sealed:
        raise HTTPException(404, "You don't have that pack")
    season = sealed["season"]
    cards = _sets()[season]
    hits = _load_json(_hits_path(season), [])
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    saved = [h for h in hits if h["pack"] == pack_id]
    if saved:
        # The last try saved its hits and died. Keep them; the Base never counted.
        hit = next((h for h in saved if h["tier"] in RUN), None)
        moment = next((h for h in saved if h["tier"] == "moment"), None)
        found = next((c for c in cards if hit and _key(c) == hit["card"]), None)
        pack = _rng.sample([c for c in cards if c != found], PACK_SIZE - (found is not None)) + ([found] if found else [])
    else:
        pack, hit = roll(cards, hits, _rng, sealed.get("sure"))
        moment = roll_moment(_moments().get(season, []), hits, _rng)
        stamp = {"pack": pack_id, "by": name, "owner": name, "at": now}
        hit = hit and {**hit, **stamp}
        moment = moment and {**moment, **stamp}
        if hit or moment:
            hits.extend(h for h in (hit, moment) if h)
            _save(_hits_path(season), hits)

    base = m["base"].setdefault(season, {})
    owned = set(base) | {h["card"] for h in hits if h["owner"] == name and h["pack"] != pack_id}
    # owned holds moment ids too. They never look like "TEAM:slug", so no
    # team's count sees them.
    out = []
    for i, c in enumerate(pack):
        key = _key(c)
        if hit and i == len(pack) - 1:
            out.append({"card": key, "tier": hit["tier"], "serial": hit["serial"], "new": key not in owned})
        else:
            out.append({"card": key, "tier": "base", "new": key not in owned})
            base[key] = base.get(key, 0) + 1
    owned |= {c["card"] for c in out}
    if moment:
        out.append({"card": moment["card"], "tier": "moment", "serial": moment["serial"], "new": moment["card"] not in owned})
    finished = finish_teams(m, season, cards, owned, {c["card"][:3] for c in out if c["new"] and c["tier"] != "moment"}, now)
    m["packs"] = [p for p in m["packs"] if p["id"] != pack_id]
    m["opened"] += 1
    m["last"] = {"id": pack_id, "season": season, "cards": out, "finished": finished}
    _save(_member_path(name), m)
    try:
        with (CARDS_DIR / "packs.jsonl").open("a") as f:
            f.write(json.dumps({"at": now, "member": name, **m["last"]}, separators=(",", ":"), ensure_ascii=False) + "\n")
    except OSError:
        logger.exception("cards: pack %s opened but not logged", pack_id)
    return m["last"]


# ── Endpoints ────────────────────────────────────────────────────────────────

@router.get("/api/cards")
def get_cards(authorization: Optional[str] = Header(None)):
    """The seasons with packs, and where the caller stands if signed in."""
    me = (_resolve_token(authorization) or {}).get("name")
    with _cards_lock:
        sets = _sets()
    return {"pack_size": PACK_SIZE, "price": PACK_PRICE, "buy_limit": BUY_LIMIT, "odds": ODDS, "run": RUN, "moment": {"odds": MOMENT_ODDS, "run": MOMENT_RUN},
            "seasons": [{"season": s, "cards": len(c), "moments": len(_moments().get(s, []))} for s, c in sets.items()],
            "me": _status(me) if me else None}


@router.get("/api/cards/sets/{season}")
def get_set(season: str):
    """One season's cards in order, and how many copies of each are gone.
    `taken` has the serial numbers gone, for the stock page to fill in."""
    with _cards_lock:
        cards = _sets().get(season)
    if not cards:
        raise HTTPException(404, "No packs for that season")
    hits = _load_json_shared(_hits_path(season), [])
    return {"season": season, "run": RUN, "cards": cards, "moments": _moments().get(season, []),
            "pulled": {t: dict(_pulled(hits, t)) for t in (*RUN, "moment")},
            "taken": _taken(hits)}


def _taken(hits: list[dict]) -> dict[str, dict[str, list[int]]]:
    taken: dict[str, dict[str, list[int]]] = {t: {} for t in (*RUN, "moment")}
    for h in hits:
        taken[h["tier"]].setdefault(h["card"], []).append(h["serial"])
    for by_card in taken.values():
        for serials in by_card.values():
            serials.sort()
    return taken


@router.get("/api/cards/sets/{season}/copies")
def get_copies(season: str, card: str):
    """Every Silver and Gold pulled of one card, and who has it. Public."""
    with _cards_lock:
        cards = _sets().get(season, [])
    if not cards or not (any(_key(c) == card for c in cards) or any(m["id"] == card for m in _moments().get(season, []))):
        raise HTTPException(404, "No such card")
    copies = [{"tier": h["tier"], "serial": h["serial"], "owner": h["owner"], "by": h.get("by") or h["owner"], "at": h["at"]}
              for h in _load_json_shared(_hits_path(season), []) if h["card"] == card]
    copies.sort(key=lambda h: (h["tier"] != "gold", h["serial"]))
    return {"season": season, "card": card, "run": RUN, "copies": copies}


@router.get("/api/cards/binder")
def get_binder(member: str):
    """One member's cards. Public."""
    if member not in load_members():
        raise HTTPException(404, "No member by that name")
    with _cards_lock:
        sets = _sets()
    m = _member(member)
    hits = [{"season": s, "card": h["card"], "tier": h["tier"], "serial": h["serial"], "at": h["at"]}
            for s in sets for h in _load_json_shared(_hits_path(s), []) if h["owner"] == member]
    # Their place among everyone who has completed each team.
    done: dict[str, list] = {}
    if m["teams"]:
        for name, other in _everyone():
            for k, at in other["teams"].items():
                done.setdefault(k, []).append((at, name))
    teams = {k: {"at": at, "place": sorted(done[k]).index((at, member)) + 1} for k, at in m["teams"].items()}
    return {"member": member, "opened": m["opened"], "base": m["base"], "hits": hits, "teams": teams,
            "showcase": _showcase(member, m)}


@router.get("/api/cards/collectors")
def get_collectors():
    """Everyone with an opened pack, most different cards first."""
    with _cards_lock:
        sets = _sets()
    hits = [(s, h) for s in sets for h in _load_json_shared(_hits_path(s), [])]
    held = Counter((h["owner"], h["tier"]) for _, h in hits)
    numbered: dict[str, set] = {}
    for s, h in hits:
        if h["tier"] != "moment":
            numbered.setdefault(h["owner"], set()).add((s, h["card"]))
    rows = [{"member": name, "opened": m["opened"], "cards": len(numbered.get(name, set()) | {(s, k) for s, b in m["base"].items() for k in b}),
             "silver": held[name, "silver"], "gold": held[name, "gold"], "moments": held[name, "moment"], "teams": len(m["teams"])}
            for name, m in _everyone() if m["opened"]]
    rows.sort(key=lambda r: (-r["cards"], -r["moments"], -r["gold"], -r["silver"], r["member"].lower()))
    return {"total": sum(len(c) for c in sets.values()), "collectors": rows}


@router.get("/api/cards/feed")
def get_feed(limit: int = 60):
    """The newest Silver, Gold and Moment pulls across every season, and who
    opened the pack. Public."""
    with _cards_lock:
        sets = _sets()
    pulls = [{"season": s, "card": h["card"], "tier": h["tier"], "serial": h["serial"],
              "member": h.get("by") or h["owner"], "at": h["at"]}
             for s in sets for h in _load_json_shared(_hits_path(s), [])]
    pulls.sort(key=lambda p: p["at"], reverse=True)
    return {"run": RUN, "pulls": pulls[:max(1, min(limit, 200))]}


@router.put("/api/cards/showcase")
def put_showcase(body: ShowcaseIn, info: dict = Depends(get_token_info)):
    """Set your showcase, in order. Every card in it must be yours."""
    name = info["name"]
    pins = [{"season": p.season, "card": p.card, "tier": p.tier, "serial": None if p.tier == "base" else p.serial}
            for p in body.cards]
    if len({(p["season"], p["card"], p["tier"], p["serial"]) for p in pins}) < len(pins):
        raise HTTPException(422, "That card is in your showcase twice")
    with _cards_lock:
        sets = _sets()
        m = _member(name)
        for p in pins:
            if p["season"] not in sets or not _owns(name, m, p, _load_json(_hits_path(p["season"]), [])):
                raise HTTPException(403, "You can only showcase cards you have")
        m["showcase"] = pins
        _save(_member_path(name), m)
    log_write(info, f"cards showcase {len(pins)}")
    return {"showcase": pins}


@router.post("/api/cards/claim")
def claim(body: ClaimIn, info: dict = Depends(get_token_info)):
    """Take today's pack, from the season you pick."""
    name = info["name"]
    with _cards_lock:
        if body.season not in _sets():
            raise HTTPException(404, "No packs for that season")
        m = _member(name)
        today = league_today_str()
        if m["claimed"] == today:
            raise HTTPException(409, "You already claimed today's pack. The next one is at midnight Eastern.")
        pack = {"id": secrets.token_hex(6), "season": body.season, "claimed": today}
        m["claimed"] = today
        m["packs"].append(pack)
        _save(_member_path(name), m)
    log_write(info, f"cards claim {body.season}")
    return {"pack": pack, "me": _status(name)}


@router.post("/api/cards/buy")
def buy(body: ClaimIn, info: dict = Depends(get_token_info)):
    """Buy a pack from the season you pick, once today's free one is taken."""
    name = info["name"]
    with _cards_lock:
        if body.season not in _sets():
            raise HTTPException(404, "No packs for that season")
        m = _member(name)
        today = league_today_str()
        if m["claimed"] != today:
            raise HTTPException(409, "Today's pack is free. Take that one first.")
        n = _bought_today(m)
        if n >= BUY_LIMIT:
            raise HTTPException(409, f"You've bought {BUY_LIMIT} packs today. You can buy more after midnight Eastern.")
        pack = {"id": secrets.token_hex(6), "season": body.season, "claimed": today, "bought": PACK_PRICE}
        m["packs"].append(pack)
        m["bought"] = {"date": today, "n": n + 1}
        wallet.commit([{"member": name, "delta": -PACK_PRICE, "kind": "card_pack",
                        "reason": f"Trading card pack, {body.season}", "ref": f"cards:{pack['id']}"}],
                      {_member_path(name): m})
    log_write(info, f"cards buy {body.season} {pack['id']}")
    return {"pack": pack, "me": _status(name)}


@router.post("/api/cards/gift")
def gift(body: GiftIn, info: dict = Depends(require_admin)):
    """Give every member a sealed pack and an inbox message. Sending the same
    gift again only reaches members who don't have it yet."""
    given = []
    with _cards_lock:
        if body.season not in _sets():
            raise HTTPException(404, "No packs for that season")
        for name in load_members():
            m = _member(name)
            if body.gift in m["gifts"]:
                continue
            pack = {"id": secrets.token_hex(6), "season": body.season, "claimed": league_today_str(), "gift": body.gift}
            if body.sure:
                pack["sure"] = body.sure
            m["packs"].append(pack)
            m["gifts"].append(body.gift)
            _save(_member_path(name), m)
            given.append(name)
    for name in given:
        inbox.notify_member(name, body.message, "/cards/")
    log_write(info, f"cards gift {body.gift!r} {body.season} to {len(given)} members")
    return {"given": given}


@router.post("/api/cards/packs/{pack_id}/open")
def open_pack(pack_id: str, info: dict = Depends(get_token_info)):
    """Open a claimed pack. Asking twice returns the same cards."""
    name = info["name"]
    with _cards_lock:
        pack = _open(name, pack_id)
    log_write(info, f"cards open {pack['season']} {pack_id}")
    return {**pack, "me": _status(name)}
