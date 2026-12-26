import os
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional, Union

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .constants import (
    DATA_DIR, VALID_TEAMS, PICKS_HEADERS, PICKS_FILE, TRADING_BLOCK_FILE,
    TEAM_STATE_FILE, TRADE_EXCEPTIONS_FILE, _picks_lock, _state_lock,
    _deadcap_lock, _trade_exc_lock, _txn_lock,
)
from .storage import read_csv, write_csv, _load_json, _save_json, log_write, _current_league_year, _season_start
from .auth import get_token_info, has_role, require_role
from .league_time import league_today, league_today_str
from . import inbox, odds_refresh, tradeblock_notify

router = APIRouter()

# ── Team path helper ──────────────────────────────────────────────────────────

def team_path(team: str, kind: str):
    team = team.upper()
    if team not in VALID_TEAMS:
        raise HTTPException(status_code=404, detail="Unknown team")
    path = DATA_DIR / f"{team.lower()}-{kind}.csv"
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"{kind} file not found")
    return path


# ── Roster ────────────────────────────────────────────────────────────────────

@router.get("/api/roster/{team}")
def get_roster(team: str):
    path = team_path(team, "roster")
    headers, rows = read_csv(path)
    return {"headers": headers, "rows": rows}


@router.get("/api/rosters/slugs")
def get_roster_slugs():
    """Every team's roster as slugs, {"ATL": [...], ...}: one request where a
    page would otherwise fetch all 30 roster CSVs (the homepage's Milestone
    Watch did). Roster order is the file's. A missing file is an empty list."""
    out = {}
    for team in sorted(VALID_TEAMS):
        path = DATA_DIR / f"{team.lower()}-roster.csv"
        rows = read_csv(path)[1] if path.exists() else []
        out[team] = [s for s in ((r.get("SLUG") or "").strip() for r in rows) if s]
    return out


@router.put("/api/roster/{team}")
def put_roster(team: str, body: dict, info: dict = Depends(require_role("rosters"))):
    """Replace a team's roster file by hand. `rows` is the whole roster, so a
    missing or empty one is refused rather than wiping the team."""
    from .players import load_player_bios, _scrub_trading_block
    path = team_path(team, "roster")
    rows = body.get("rows")
    if not isinstance(rows, list) or not rows or not all(isinstance(r, dict) for r in rows):
        raise HTTPException(422, "`rows` must be the whole roster — an empty one would clear the team")
    slugs = lambda rs: [s for s in ((r.get("SLUG") or "").strip() for r in rs) if s]
    new = slugs(rows)
    if len(new) != len(rows):
        raise HTTPException(422, "Every row needs a SLUG")
    twice = sorted({s for s in new if new.count(s) > 1})
    if twice:
        raise HTTPException(422, f"Listed twice: {', '.join(twice)}")
    # The same lock every transaction holds, from the read to the write, so an
    # edit can't undo a trade or signing that lands in between.
    with _txn_lock:
        existing_headers, existing_rows = read_csv(path)
        headers = body.get("headers") or existing_headers
        added = set(new) - set(slugs(existing_rows))
        if added:
            unknown = sorted(added - set(load_player_bios()))
            if unknown:
                raise HTTPException(422, f"No such player: {', '.join(unknown)}")
            for other, theirs in get_roster_slugs().items():
                both = sorted(added & set(theirs)) if other != team.upper() else []
                if both:
                    raise HTTPException(409, f"Already on {other}: {', '.join(both)}. "
                                             f"Take them off that roster first, or enter the move as a transaction.")
        write_csv(path, headers, rows)
    log_write(info, f"PUT roster/{team.upper()} — {len(rows)} rows")
    odds_refresh.schedule()
    # A player edited off this roster comes off this team's trading block too,
    # as he already does after a trade or release. Without it he stays listed
    # by a team that no longer has him.
    removed = set(slugs(existing_rows)) - set(new)
    if removed:
        _scrub_trading_block({team.upper(): removed}, load_player_bios())
    return {"ok": True}


# ── Dead Cap ──────────────────────────────────────────────────────────────────

@router.get("/api/deadcap/{team}")
def get_deadcap(team: str):
    team = team.upper()
    if team not in VALID_TEAMS:
        raise HTTPException(status_code=404, detail="Unknown team")
    path = DATA_DIR / f"{team.lower()}-deadcap.csv"
    if not path.exists():
        return []
    _, rows = read_csv(path)
    return rows


@router.put("/api/deadcap/{team}")
def put_deadcap(
    team: str,
    body: list[dict],
    info: dict = Depends(require_role("rosters")),
):
    team = team.upper()
    if team not in VALID_TEAMS:
        raise HTTPException(status_code=404, detail="Unknown team")
    season_keys = sorted({
        k for row in body for k in row
        if k != "SLUG" and re.fullmatch(r'\d{2}-\d{2}', k)
    })
    headers = ["SLUG"] + season_keys
    path = DATA_DIR / f"{team.lower()}-deadcap.csv"
    with _deadcap_lock:
        write_csv(path, headers, body)
    log_write(info, f"PUT deadcap/{team} — {len(body)} rows")
    return {"ok": True}


# ── Picks ─────────────────────────────────────────────────────────────────────

def load_picks() -> list[dict]:
    if not PICKS_FILE.exists():
        return []
    _, rows = read_csv(PICKS_FILE)
    return rows


def save_picks(picks: list[dict]) -> dict | None:
    """Write the flat ledger and rebuild the conveyance store from it. Returns
    the rebuilt store, or None when the rebuild failed. Doesn't take
    `_picks_lock`: the caller holds it from the read that produced `picks`."""
    write_csv(PICKS_FILE, PICKS_HEADERS, picks)
    # Keep the conveyance model (picks_conveyance/) in sync with every write to
    # the flat ledger — never raises, so a bug here can't corrupt the write above
    # (which has already completed). A trade checks what comes back and undoes
    # itself on None; a single-pick write goes through save_picks_or_undo.
    from picks_conveyance import resync as _pc_resync
    return _pc_resync.resync()


def save_picks_or_undo(picks: list[dict], before: list[dict]) -> None:
    """`save_picks`, or put `before` back and refuse with a 500. The site reads
    the conveyance store, so a flat ledger it couldn't be rebuilt from is a pick
    change nobody can see. The caller holds `_picks_lock`."""
    if save_picks(picks) is None:
        save_picks(before)
        raise HTTPException(status_code=500, detail=(
            "The pick ledger couldn't be rebuilt with this change, so nothing was saved."))


def _pick_year_horizon(season: str) -> int:
    """The farthest draft year a pick may be traded through, or the picks
    ledger should carry a row for, given a league year: that season's start
    calendar year plus § 7.2's 7-year advance limit. Parameterized on season
    (rather than always "today") so a validator can check a transaction
    against the league year it's actually dated in, same as everything else
    in the transaction validators does."""
    return 2000 + _season_start(season) + 7


def picks_horizon_target_year() -> int:
    """The farthest draft year the picks ledger should currently cover."""
    return _pick_year_horizon(_current_league_year())


def ensure_picks_horizon() -> list[int]:
    """Idempotently make sure every draft year through the current horizon has
    a full set of self-owned rows for all 30 teams. Only ever creates rows —
    never deletes or modifies an existing one — so this is always safe to
    re-run; retries, process restarts, and manual re-runs all converge to the
    same result. Returns the list of years actually created (empty if the
    ledger already reaches the horizon)."""
    target = picks_horizon_target_year()
    with _picks_lock:
        picks = load_picks()
        existing_years = {int(p["YEAR"]) for p in picks}
        start = max(existing_years, default=target - 1) + 1
        created = list(range(start, target + 1))
        for year in created:
            for team in sorted(VALID_TEAMS):
                for rnd in (1, 2):
                    picks.append({
                        "YEAR": str(year), "ROUND": str(rnd), "ORIG": team,
                        "OWNER": team, "PICK": "", "PLAYER": "",
                        "PROTECTED": "", "SWAP_OWNER": "", "NOTES": "",
                        "FROZEN": "", "FROZEN_REASON": "",
                    })
        if created:
            picks.sort(key=lambda p: (p["YEAR"], p["ROUND"], p["ORIG"]))
            save_picks(picks)
    return created


def pick_to_response(p: dict) -> dict:
    pick      = int(p["PICK"])      if p.get("PICK")      else None
    protected = int(p["PROTECTED"]) if p.get("PROTECTED") else None
    conveys = (pick > protected) if (pick is not None and protected is not None) else None
    swap_owner = p.get("SWAP_OWNER", "").strip() or None
    return {
        "year":          int(p["YEAR"]),
        "round":         int(p["ROUND"]),
        "orig":          p["ORIG"],
        "owner":         p["OWNER"],
        "pick":          pick,
        "player":        p.get("PLAYER", "").strip() or None,
        "protected":     protected,
        "conveys":       conveys,
        "swap_owner":    swap_owner,
        "swap_conveys":  None,   # filled in by enrich_swap_conveys
        "notes":         p.get("NOTES", ""),
        "frozen":        p.get("FROZEN", "").strip().upper() == "TRUE",
        "frozen_reason": p.get("FROZEN_REASON", ""),
    }


def enrich_swap_conveys(picks: list[dict]) -> None:
    # Build (year, round, owner) -> pick number for cross-referencing
    owner_pick = {}
    for p in picks:
        if p["pick"] is not None:
            owner_pick[(p["year"], p["round"], p["owner"])] = p["pick"]
    for p in picks:
        if p["swap_owner"] and p["pick"] is not None:
            swap_num = owner_pick.get((p["year"], p["round"], p["swap_owner"]))
            if swap_num is not None:
                # swap conveys when this pick is better (lower #) than swap_owner's own pick
                p["swap_conveys"] = p["pick"] < swap_num
        # else stays None


def _all_picks_flat() -> list[dict]:
    """The rows GET /api/picks serves — from the conveyance model when
    PICKS_READ_SOURCE=conveyance is set (cutover flag), else the flat CSV
    (default, unchanged behavior). Reads the env var per-call so the flag can
    be flipped without a restart."""
    if os.environ.get("PICKS_READ_SOURCE") == "conveyance":
        from picks_conveyance.serve import flat_rows
        picks = flat_rows()
    else:
        picks = [pick_to_response(p) for p in load_picks()]
    enrich_swap_conveys(picks)
    return picks


def _pick_matches_team(p: dict, team: str) -> bool:
    """Does `team` have a real claim on this pick? Exact owner, any
    pipe-joined candidate, or the orig team as a fallback when the owner is
    still fully undetermined ("?"). ALSO checks `ladder_fallback_of.to` —
    a pick that's compensation for a DIFFERENT pick's protection ladder
    never resolving shows an ordinary-looking `owner`/`leaves` (e.g.
    owner="OKC", leaves=[]) with no hint of the real claimant, who appears
    only in this sibling field. Missed until 2026-07-23 (found auditing
    nbn-today's Stepien Rule check against real ladder+fallback data) —
    every consumer of GET /api/picks/{team} was silently missing a team's
    real fallback claims, not just the Stepien feature."""
    owner = p["owner"]
    if owner == "?":
        matched = p["orig"] == team          # fallback: serve to orig team
    else:
        matched = team in owner.split("|")   # single team or pipe-separated candidates
    if matched:
        return True
    fallback = p.get("ladder_fallback_of")
    return bool(fallback and fallback.get("to") == team)


@router.get("/api/picks")
def get_all_picks():
    return _all_picks_flat()


@router.get("/api/picks/{team}")
def get_team_picks(team: str, claims: Optional[str] = None):
    """`claims=all` adds every pick where the team holds any leaf, such as
    the top of its own protected pick, or keeps a ladder's protection. `owner` names only the team the pick
    goes to unprotected, so without it a protecting team can't see, or
    trade away, the band it keeps. The trade builder asks for it; other
    pages keep the narrower list."""
    team = team.upper()
    if team not in VALID_TEAMS:
        raise HTTPException(status_code=404, detail="Unknown team")
    all_picks = _all_picks_flat()
    every_leaf = claims == "all"
    return [p for p in all_picks if _pick_matches_team(p, team)
            or (every_leaf and (any(l.get("team") == team for l in p.get("leaves") or [])
                                or (p.get("ladder") or {}).get("from") == team))]


class PickUpsert(BaseModel):
    owner: str
    pick: Optional[int] = None
    player: Optional[str] = None
    protected: Optional[int] = None
    swap_owner: Optional[str] = None
    notes: str = ""
    frozen: bool = False
    frozen_reason: str = ""


class PickEntry(BaseModel):
    year: int
    round: str    # "1st" or "2nd"
    team: str = "Own"   # origin from picks CSV (e.g. "Own", "from NYK")
    notes: str = ""
    # Trading block only: how keen the team is to move it (see STANCES).
    stance: Literal["shopping", "listening"] = "listening"


@router.put("/api/picks/{year}/{rnd}/{orig}")
def upsert_pick(
    year: int, rnd: int, orig: str,
    body: PickUpsert,
    info: dict = Depends(require_role("rosters")),
):
    orig = orig.upper()
    if orig not in VALID_TEAMS:
        raise HTTPException(status_code=404, detail="Unknown team")
    if rnd not in (1, 2):
        raise HTTPException(status_code=422, detail="Round must be 1 or 2")
    owner_raw = body.owner.strip().upper()
    if owner_raw == "?":
        owner = "?"
    else:
        parts = [p.strip() for p in owner_raw.split("|") if p.strip()]
        bad = [p for p in parts if p not in VALID_TEAMS]
        if bad:
            raise HTTPException(status_code=422, detail=f"Unknown owner team(s): {', '.join(bad)}")
        owner = "|".join(parts)   # normalized, no spaces around |

    swap_owner = body.swap_owner.upper() if body.swap_owner else ""
    if swap_owner and swap_owner not in VALID_TEAMS:
        raise HTTPException(status_code=422, detail=f"Unknown swap_owner team: {swap_owner}")
    updated = {"YEAR": str(year), "ROUND": str(rnd), "ORIG": orig,
               "OWNER":      owner,
               "PICK":       str(body.pick)      if body.pick      is not None else "",
               "PLAYER":     body.player.strip() if body.player    else "",
               "PROTECTED":  str(body.protected) if body.protected is not None else "",
               "SWAP_OWNER": swap_owner,
               "NOTES":      body.notes,
               "FROZEN":        "TRUE" if body.frozen else "",
               "FROZEN_REASON": body.frozen_reason.strip()}

    with _picks_lock:
        before = load_picks()
        picks = list(before)
        for i, p in enumerate(picks):
            if p.get("YEAR") == str(year) and p.get("ROUND") == str(rnd) and p.get("ORIG", "").upper() == orig:
                old_owner = p.get("OWNER", "")
                picks[i] = updated
                save_picks_or_undo(picks, before)
                action = f"traded to {owner}" if old_owner.upper() != owner else "updated"
                log_write(info, f"PUT picks {year} R{rnd} {orig} — {action} pick={body.pick} protected={body.protected} swap_owner={swap_owner or None} notes={body.notes!r} frozen={body.frozen}")
                responses = [pick_to_response(p) for p in picks]
                enrich_swap_conveys(responses)
                return next(r for r in responses if r["orig"] == orig and r["year"] == year and r["round"] == rnd)

        # New pick
        picks.append(updated)
        picks.sort(key=lambda p: (p["YEAR"], p["ROUND"], p["ORIG"]))
        save_picks_or_undo(picks, before)
        log_write(info, f"PUT picks {year} R{rnd} {orig} (new) — owner={owner}")
        responses = [pick_to_response(p) for p in picks]
        enrich_swap_conveys(responses)
        return next(r for r in responses if r["orig"] == orig and r["year"] == year and r["round"] == rnd)


@router.delete("/api/picks/{year}/{rnd}/{orig}")
def delete_pick(year: int, rnd: int, orig: str, info: dict = Depends(require_role("rosters"))):
    orig = orig.upper()
    with _picks_lock:
        picks = load_picks()
        new_picks = [p for p in picks
                     if not (p.get("YEAR") == str(year) and p.get("ROUND") == str(rnd)
                             and p.get("ORIG", "").upper() == orig)]
        if len(new_picks) == len(picks):
            raise HTTPException(status_code=404, detail="Pick not found")
        save_picks_or_undo(new_picks, picks)
    log_write(info, f"DELETE picks {year} R{rnd} {orig}")
    return {"ok": True}


# ── Trading Block ──────────────────────────────────────────────────────────────

# A listed asset's stance: "shopping" means the team wants him gone,
# "listening" means available for the right price. An entry saved before
# stances existed reads as listening. "Off limits" is not a stance on a listed
# entry: those live in the block's own `off_limits` lists, so nothing that
# reads `players`/`picks` as "available" (the nudge, the Discord post, the
# team page's on-block badge) can mistake an untouchable for a listing.
STANCES = ("shopping", "listening")
DEFAULT_STANCE = "listening"

# The team-wide motive: where the team is heading, and what it wants to do
# with its payroll. Each is one choice or unset. What it is looking for is two
# lists, positions and kinds of asset, so the hub can match teams to listings.
MOTIVE_DIRECTIONS = ("buying", "retooling", "selling")
MOTIVE_SALARY = ("take_on", "shed")
MOTIVE_POSITIONS = ("PG", "SG", "SF", "PF", "C")
MOTIVE_ASSETS = ("picks", "young", "vets", "expiring", "cap_relief")


def _with_stance(entries: list) -> list:
    for e in entries:
        if e.get("stance") not in STANCES:
            e["stance"] = DEFAULT_STANCE
    return entries


def _normalize_team_block(raw) -> dict:
    """Coerce legacy flat-array format to the full block shape:
    {players, picks, off_limits: {players, picks}, motive}."""
    if isinstance(raw, list):
        raw = {"players": raw}
    off = raw.get("off_limits") or {}
    return {
        "players": _with_stance(raw.get("players", [])),
        "picks": _with_stance(raw.get("picks", [])),
        "off_limits": {"players": off.get("players", []), "picks": off.get("picks", [])},
        "motive": raw.get("motive") or None,
    }


# Held from the load to the save, so two teams saving at once keep both saves.
# Take it after _txn_lock, never before.
trading_block_lock = threading.Lock()


def load_trading_block() -> dict:
    if not TRADING_BLOCK_FILE.exists():
        return {t: {"players": [], "picks": []} for t in sorted(VALID_TEAMS)}
    raw = _load_json(TRADING_BLOCK_FILE, {})
    return {team: _normalize_team_block(val) for team, val in raw.items()}


def save_trading_block(data: dict):
    _save_json(TRADING_BLOCK_FILE, data)


class TradingBlockEntry(BaseModel):
    player: str
    notes: str = ""
    stance: Literal["shopping", "listening"] = "listening"


class OffLimitsPlayer(BaseModel):
    player: str
    notes: str = ""


class OffLimitsPick(BaseModel):
    year: int
    round: str
    team: str = "Own"
    notes: str = ""


class OffLimits(BaseModel):
    players: list[OffLimitsPlayer] = []
    picks: list[OffLimitsPick] = []


def _carry_stance_at(entry: dict, old: dict) -> None:
    """`stance_at`: the day the entry took its current stance. Kept while the
    stance holds, today when it changes. An entry from before stance dates
    has none and reads as dated from `added_at`. A note edit moves neither
    date, so neither can be used to make a listing look fresh."""
    stance = entry.get("stance") or DEFAULT_STANCE
    if old and (old.get("stance") or DEFAULT_STANCE) == stance:
        if old.get("stance_at"):
            entry["stance_at"] = old["stance_at"]
        else:
            entry.pop("stance_at", None)
    else:
        entry["stance_at"] = league_today_str()


def _carry_block_fields(entry: dict, old: Optional[dict]) -> dict:
    """Give a saved player entry the fields only the server sets, never the
    caller: when the player went on the block (kept from the old entry, else
    today) and any "still available" snooze from the stale-block nudge
    (`tradeblock_nudge.py`). A player taken off and put back starts over —
    that is a new listing."""
    old = old or {}
    entry["added_at"] = old.get("added_at") or league_today_str()
    _carry_stance_at(entry, old)
    if old.get("snoozed_until"):
        entry["snoozed_until"] = old["snoozed_until"]
    else:
        entry.pop("snoozed_until", None)
    return entry


class TeamTradeBlock(BaseModel):
    players: list[TradingBlockEntry] = []
    picks: list[PickEntry] = []
    # None keeps what is stored, so a client that predates off-limits can't
    # wipe them by saving its block.
    off_limits: Optional[OffLimits] = None
    # Not persisted — see the diff/notify block below. Off by default: most
    # tradeblock edits are routine roster management, not news.
    notify_discord: bool = False


@router.get("/api/trading-block")
def get_trading_block():
    return load_trading_block()


def _pick_orig(team: str, value) -> str:
    """A block pick's orig abbr from its stored `team`: "Own", blank or the
    team itself is the team's own pick; "from NYK" is NYK's."""
    v = re.sub(r"^from\s+", "", str(value or ""), flags=re.I).strip().upper()
    return team if v in ("", "OWN") else v


def _pick_key(p) -> tuple:
    # Works on both a PickEntry (attribute access) and a raw stored dict.
    get = (lambda k: getattr(p, k)) if hasattr(p, "year") else (lambda k: p.get(k))
    return (get("year"), get("round"), get("team"))


@router.put("/api/trading-block/{team}")
def put_trading_block(
    team: str,
    body: TeamTradeBlock,
    info: dict = Depends(get_token_info),
):
    team = team.upper()
    if team not in VALID_TEAMS:
        raise HTTPException(status_code=404, detail="Unknown team")
    if not has_role(info, team.lower()) and not has_role(info, "admin"):
        raise HTTPException(status_code=403, detail=f"'{team.lower()}' role required")
    from .players import _block_key
    with trading_block_lock:
        data = load_trading_block()
        old_block = _normalize_team_block(data.get(team, []))
        new_block = body.model_dump(exclude={"notify_discord", "off_limits"})
        # A pick's `team` is its orig, written "Own", the team's own abbr or
        # "from NYK" over the years. One pick, one key, whichever form it came in.
        def pk(p) -> tuple:
            get = (lambda k: getattr(p, k)) if hasattr(p, "year") else (lambda k: p.get(k))
            return (int(get("year")), str(get("round")), _pick_orig(team, get("team")))
        # One entry per player, however the name is cased (see _block_key).
        old_by_key = {_block_key(e.get("player")): e for e in old_block["players"]}
        seen, players = set(), []
        for e in new_block["players"]:
            if _block_key(e["player"]) not in seen:
                seen.add(_block_key(e["player"]))
                players.append(_carry_block_fields(e, old_by_key.get(_block_key(e["player"]))))
        new_block["players"] = players
        old_picks = {pk(p): p for p in old_block["picks"]}
        for p in new_block["picks"]:
            p["team"] = _pick_orig(team, p.get("team"))
            old = old_picks.get(pk(p)) or {}
            p["added_at"] = old.get("added_at") or league_today_str()
            _carry_stance_at(p, old if old else None)

        if body.off_limits is None:
            off = old_block["off_limits"]
        else:
            old_off = {_block_key(e.get("player")): e for e in old_block["off_limits"]["players"]}
            off_players, off_seen = [], set()
            for e in body.off_limits.players:
                k = _block_key(e.player)
                if k in off_seen:
                    continue
                off_seen.add(k)
                entry = e.model_dump()
                entry["added_at"] = (old_off.get(k) or {}).get("added_at") or league_today_str()
                off_players.append(entry)
            old_off_picks = {pk(p): p for p in old_block["off_limits"]["picks"]}
            off_picks = []
            for p in body.off_limits.picks:
                entry = p.model_dump()
                entry["team"] = _pick_orig(team, entry.get("team"))
                entry["added_at"] = (old_off_picks.get(pk(p)) or {}).get("added_at") or league_today_str()
                off_picks.append(entry)
            off = {"players": off_players, "picks": off_picks}
        # Listed and off limits at once is a contradiction, not a preference.
        both = seen & {_block_key(e.get("player")) for e in off["players"]}
        both_picks = {pk(p) for p in body.picks} & {pk(p) for p in off["picks"]}
        if both or both_picks:
            raise HTTPException(status_code=422, detail="An asset can't be on the block and off limits at once")
        new_block["off_limits"] = off
        new_block["motive"] = old_block["motive"]
        data[team] = new_block
        save_trading_block(data)
    n_players = len(new_block["players"])
    n_picks   = len(body.picks)
    log_write(info, f"PUT trading-block/{team} — {n_players} players, {n_picks} picks")

    if body.notify_discord:
        tradeblock_notify.notify_tradeblock_change(
            member=info.get("name"), team=team,
            listed_players=new_block["players"],
            **_block_diff(team, old_block["players"], old_block["picks"], new_block),
        )
    return {"ok": True}


def _block_diff(team: str, before_players: list, before_picks: list, after: dict) -> dict:
    """What a team listed, took off and changed between two states of its
    block, as `notify_tradeblock_change`'s keyword arguments. Off-limits
    assets are not listings, so they count as off the block on both sides.

    A listing on both sides is changed when its stance or note differs. A
    before-entry that doesn't say its stance (an announce from a page that
    sent only names) can't be compared, so it never reads as changed."""
    from .players import _block_key

    def pk(p) -> tuple:
        get = (lambda k: getattr(p, k)) if hasattr(p, "year") else (lambda k: p.get(k))
        return (int(get("year")), str(get("round")), _pick_orig(team, get("team")))

    def pdict(p) -> dict:
        return p.model_dump() if hasattr(p, "model_dump") else dict(p)

    def known(p) -> dict:
        """Only the fields the entry actually carries."""
        return p.model_dump(exclude_unset=True) if hasattr(p, "model_dump") else dict(p)

    def note(e) -> str:
        return " ".join(str(e.get("notes") or "").split())

    def changed(was: dict, now: dict) -> bool:
        if "stance" not in was:
            return False
        return ((was.get("stance") or DEFAULT_STANCE) != (now.get("stance") or DEFAULT_STANCE)
                or note(was) != note(now))

    def with_was(now: dict, was: dict) -> dict:
        return {**pdict(now), "was_stance": was.get("stance") or DEFAULT_STANCE}

    before = {_block_key(e.get("player")): e for e in before_players}
    now = {_block_key(e.get("player")): e for e in after["players"]}
    before_p = {pk(p): known(p) for p in before_picks}
    after_keys = {pk(p) for p in after["picks"]}
    return {
        "added_players": sorted(e.get("player") for k, e in now.items() if k not in before),
        "removed_players": sorted(e.get("player") for k, e in before.items() if k not in now),
        "added_picks": [pdict(p) for p in after["picks"] if pk(p) not in before_p],
        "removed_picks": [pdict(p) for p in before_picks if pk(p) not in after_keys],
        "changed_players": sorted((with_was(e, before[k]) for k, e in now.items()
                                   if k in before and changed(before[k], e)),
                                  key=lambda e: e.get("player") or ""),
        "changed_picks": [with_was(p, before_p[pk(p)]) for p in after["picks"]
                          if pk(p) in before_p and changed(before_p[pk(p)], p)],
    }


class TradingBlockPlayerIn(BaseModel):
    notes: str = ""
    stance: Literal["shopping", "listening"] = "listening"


def _require_block_write(info: dict, team: str) -> str:
    team = team.upper()
    if team not in VALID_TEAMS:
        raise HTTPException(status_code=404, detail="Unknown team")
    if not has_role(info, team.lower()) and not has_role(info, "admin"):
        raise HTTPException(status_code=403, detail=f"'{team.lower()}' role required")
    return team


def _block_player_name(slug: str, team: str) -> str:
    """The trading block stores display names ("Stephen Curry"), not slugs — so
    these endpoints translate, and verify the player is actually on the team's
    roster while they're at it. Without that check a team could park an opposing
    player on their own block."""
    from .players import load_player_bios, _display_name
    bios = load_player_bios()
    if slug not in bios:
        raise HTTPException(status_code=404, detail=f"Unknown player '{slug}'")
    path = DATA_DIR / f"{team.lower()}-roster.csv"
    _, rows = read_csv(path) if path.exists() else ([], [])
    if not any(r.get("SLUG", "").strip() == slug for r in rows):
        raise HTTPException(status_code=422, detail=f"'{slug}' is not on {team}'s roster")
    name = _display_name(bios[slug].get("name", ""))
    if not name:
        raise HTTPException(status_code=422, detail=f"'{slug}' has no usable display name")
    return name


@router.put("/api/trading-block/{team}/player/{slug}")
def put_trading_block_player(
    team: str, slug: str, body: TradingBlockPlayerIn,
    info: dict = Depends(get_token_info),
):
    """Add (or re-note) one player on a team's block, without rewriting the rest.

    The whole-block `PUT` above is a last-write-wins replace — fine for the
    trade hub's desk, which owns the entire block, but wrong for a one-click add
    from the roster page, where a stale read would silently wipe whatever else
    the team had listed. Same permission as the whole-block PUT.
    """
    team = _require_block_write(info, team)
    name = _block_player_name(slug, team)
    with trading_block_lock:
        data = load_trading_block()
        block = _normalize_team_block(data.get(team, []))
        from .players import _block_key
        entry = next((e for e in block["players"] if _block_key(e.get("player")) == _block_key(name)), None)
        if entry:
            old = dict(entry)
            entry["player"] = name
            entry["notes"] = body.notes
            entry["stance"] = body.stance
            _carry_block_fields(entry, old)
        else:
            block["players"].append(_carry_block_fields({"player": name, "notes": body.notes, "stance": body.stance}, None))
        # Listing a player lifts any off-limits tag on him.
        block["off_limits"]["players"] = [e for e in block["off_limits"]["players"]
                                          if _block_key(e.get("player")) != _block_key(name)]
        data[team] = block
        save_trading_block(data)
    log_write(info, f"PUT trading-block/{team}/player — {name}")
    return {"ok": True, "player": name, "on_block": True}


@router.delete("/api/trading-block/{team}/player/{slug}")
def delete_trading_block_player(team: str, slug: str, info: dict = Depends(get_token_info)):
    """Remove one player from a team's block, leaving the rest untouched."""
    team = _require_block_write(info, team)
    from .players import load_player_bios, _display_name
    bios = load_player_bios()
    if slug not in bios:
        raise HTTPException(status_code=404, detail=f"Unknown player '{slug}'")
    name = _display_name(bios[slug].get("name", ""))
    with trading_block_lock:
        data = load_trading_block()
        block = _normalize_team_block(data.get(team, []))
        from .players import _block_key
        block["players"] = [e for e in block["players"] if _block_key(e.get("player")) != _block_key(name)]
        block["off_limits"]["players"] = [e for e in block["off_limits"]["players"]
                                          if _block_key(e.get("player")) != _block_key(name)]
        data[team] = block
        save_trading_block(data)
    log_write(info, f"DELETE trading-block/{team}/player — {name}")
    return {"ok": True, "player": name, "on_block": False}


class TeamMotiveIn(BaseModel):
    direction: Optional[Literal["buying", "retooling", "selling"]] = None
    salary: Optional[Literal["take_on", "shed"]] = None
    wants_positions: list[Literal["PG", "SG", "SF", "PF", "C"]] = []
    wants_assets: list[Literal["picks", "young", "vets", "expiring", "cap_relief"]] = []
    note: str = ""


@router.put("/api/trading-block/{team}/motive")
def put_trading_block_motive(team: str, body: TeamMotiveIn, info: dict = Depends(get_token_info)):
    """Set (or clear) a team's league-visible motive: buying / retooling /
    selling, taking on or shedding salary, and the positions and kinds of
    asset it wants. Its own endpoint so it never races the whole-block PUT.
    Everything unset clears it."""
    team = _require_block_write(info, team)
    note = body.note.strip()[:200]
    # Deduped, in canonical order, so the stored lists read the same every time.
    positions = [p for p in MOTIVE_POSITIONS if p in body.wants_positions]
    assets = [a for a in MOTIVE_ASSETS if a in body.wants_assets]
    with trading_block_lock:
        data = load_trading_block()
        block = _normalize_team_block(data.get(team, []))
        if body.direction or body.salary or positions or assets or note:
            block["motive"] = {
                "direction": body.direction, "salary": body.salary,
                "wants_positions": positions, "wants_assets": assets, "note": note,
                "updated_at": league_today_str(),
            }
        else:
            block["motive"] = None
        data[team] = block
        save_trading_block(data)
    log_write(info, f"PUT trading-block/{team}/motive — {body.direction or '-'} / {body.salary or '-'}")
    return {"ok": True, "motive": block["motive"]}


class BlockSincePlayer(BaseModel):
    player: str
    stance: Optional[Literal["shopping", "listening"]] = None
    notes: str = ""


class BlockSince(BaseModel):
    # A bare name is the old form: it can say a player was listed, not how.
    players: list[Union[str, BlockSincePlayer]] = []
    picks: list[PickEntry] = []


class BlockAnnounceIn(BaseModel):
    since: BlockSince


@router.post("/api/trading-block/{team}/announce")
def announce_trading_block(team: str, body: BlockAnnounceIn, info: dict = Depends(get_token_info)):
    """Post what a team has listed and taken off since `since` (its listed
    players and picks as the page last announced or loaded them) to the
    tradeblock channel. The trade hub's desk saves every change as it is made,
    so a per-save `notify_discord` would post once per click; this posts the
    session's changes once, when the team asks. Added and removed come from
    the stored block, so only what is really listed now can be announced as
    added. When `since` carries each listing's stance and note, a listing
    whose stance or note changed is announced too."""
    team = _require_block_write(info, team)
    block = _normalize_team_block(load_trading_block().get(team, []))
    since_players = [{"player": e} if isinstance(e, str)
                     else e.model_dump(exclude_none=True) for e in body.since.players]
    diff = _block_diff(team, since_players, body.since.picks, block)
    if not any(diff.values()):
        return {"ok": True, "posted": False, **diff}
    tradeblock_notify.notify_tradeblock_change(member=info.get("name"), team=team,
                                                listed_players=block["players"], **diff)
    log_write(info, f"POST trading-block/{team}/announce — +{len(diff['added_players']) + len(diff['added_picks'])} "
                    f"-{len(diff['removed_players']) + len(diff['removed_picks'])} "
                    f"~{len(diff['changed_players']) + len(diff['changed_picks'])}")
    return {"ok": True, "posted": True, **diff}


# ── Stale-block nudge buttons ─────────────────────────────────────────────────
#
# The two buttons the weekly nudge puts on each stale player (see
# tradeblock_nudge.py). Taking him off is the one-click answer; "still
# available" only snoozes him, so a team can't park a player for good — the
# point of the nudge is a block that stays current.

SNOOZE_DAYS = 14


def _find_block_entry(data: dict, team: str, player: str):
    from .players import _block_key
    block = _normalize_team_block(data.get(team, []))
    entry = next((e for e in block["players"] if _block_key(e.get("player")) == _block_key(player)), None)
    return block, entry


def _inbox_remove_from_block(info: dict, action: dict) -> str:
    """Inbox action `tradeblock_remove`. Same permission as editing the block.
    A player already gone (traded, released, taken off since) is done, not an
    error — the button's job is already finished."""
    team = _require_block_write(info, action.get("team", ""))
    with trading_block_lock:
        data = load_trading_block()
        block, entry = _find_block_entry(data, team, action.get("player", ""))
        if entry is None:
            return f"{action.get('player')} is already off the block"
        block["players"] = [e for e in block["players"] if e is not entry]
        data[team] = block
        save_trading_block(data)
    log_write(info, f"trading-block/{team} — removed {entry['player']} (stale-block nudge)")
    return f"Removed {entry['player']} from the block"


def _inbox_snooze_block_player(info: dict, action: dict) -> str:
    """Inbox action `tradeblock_snooze`: "still available" — leaves him listed
    and out of the nudge for SNOOZE_DAYS, then he's back in it."""
    team = _require_block_write(info, action.get("team", ""))
    with trading_block_lock:
        data = load_trading_block()
        block, entry = _find_block_entry(data, team, action.get("player", ""))
        if entry is None:
            raise HTTPException(status_code=409, detail=f"{action.get('player')} is no longer on {team}'s trading block")
        until = league_today() + timedelta(days=SNOOZE_DAYS)
        entry["snoozed_until"] = until.isoformat()
        entry.setdefault("added_at", league_today_str())
        data[team] = block
        save_trading_block(data)
    log_write(info, f"trading-block/{team} — {entry['player']} still available, snoozed to {until}")
    return f"{entry['player']} still available — next check {until.strftime('%b')} {until.day}"


inbox.register_action("tradeblock_remove", _inbox_remove_from_block)
inbox.register_action("tradeblock_snooze", _inbox_snooze_block_player)


# ── Team State ────────────────────────────────────────────────────────────────

DEFAULT_SEASON_STATE: dict = {
    "hard_cap": None, "hard_cap_reason": "", "hard_cap_txn_id": None,
    "mle_used": 0, "bae_used": False, "mle_type": None,
}

# Ranked by actual restrictiveness (dollar ceiling), not apron number — First
# Apron ($209M-ish) is the *tighter* cap, Second Apron ($221M-ish) the looser
# one. _maybe_set_hard_cap only ever tightens, so first_apron must outrank
# second_apron or a later second-apron trigger would loosen an existing
# first-apron lock, contradicting "effective ceiling is the lowest of any
# triggered apron lock" (rulebook § 1.4) and the "for the remainder of the
# season" language on the NTMLE/TMLE triggers (§ 3.3, § 3.4).
CAP_RANK = {None: 0, "second_apron": 1, "first_apron": 2}


def load_team_state() -> dict:
    return _load_json(TEAM_STATE_FILE, {})


def save_team_state(data: dict):
    _save_json(TEAM_STATE_FILE, data)


def get_season_state(state: dict, team: str, season: str) -> dict:
    return state.get(team, {}).get(season, dict(DEFAULT_SEASON_STATE))


def _bae_available(state: dict, team: str, cur_season: str) -> bool:
    if state.get(team, {}).get(cur_season, {}).get("bae_used", False):
        return False
    seasons = sorted(state.get(team, {}).keys())
    prior = [s for s in seasons if s < cur_season]
    if not prior:
        return True
    return not state[team][prior[-1]].get("bae_used", False)


def _maybe_set_hard_cap(ts: dict, new_cap: str, reason: str, txn_id: Optional[str] = None):
    if CAP_RANK.get(new_cap, 0) > CAP_RANK.get(ts.get("hard_cap"), 0):
        ts["hard_cap"] = new_cap
        ts["hard_cap_reason"] = reason
        ts["hard_cap_txn_id"] = txn_id


class TeamSeasonState(BaseModel):
    hard_cap: Optional[str] = None
    hard_cap_reason: str = ""
    hard_cap_txn_id: Optional[str] = None
    mle_used: int = 0
    bae_used: bool = False
    mle_type: Optional[str] = None


@router.get("/api/team-state")
def get_all_team_state():
    state = load_team_state()
    cur = _current_league_year()
    return {
        team: {
            "seasons": state.get(team, {}),
            "current": get_season_state(state, team, cur),
            "bae_available": _bae_available(state, team, cur),
        }
        for team in sorted(VALID_TEAMS)
    }


@router.get("/api/team-state/{team}")
def get_team_state(team: str, season: Optional[str] = None):
    team = team.upper()
    if team not in VALID_TEAMS:
        raise HTTPException(status_code=404, detail="Unknown team")
    state = load_team_state()
    cur = season or _current_league_year()
    return {
        "season": cur,
        **get_season_state(state, team, cur),
        "bae_available": _bae_available(state, team, cur),
        "seasons": state.get(team, {}),
    }


@router.put("/api/team-state/{team}")
def put_team_state(
    team: str,
    body: TeamSeasonState,
    season: Optional[str] = None,
    info: dict = Depends(require_role("rosters")),
):
    team = team.upper()
    if team not in VALID_TEAMS:
        raise HTTPException(status_code=404, detail="Unknown team")
    if body.hard_cap not in (None, "first_apron", "second_apron"):
        raise HTTPException(status_code=422, detail="hard_cap must be null, 'first_apron', or 'second_apron'")
    if body.mle_type not in (None, "room", "ntmle", "tmle"):
        raise HTTPException(status_code=422, detail="mle_type must be null, 'room', 'ntmle', or 'tmle'")
    cur = season or _current_league_year()
    with _state_lock:
        state = load_team_state()
        if team not in state:
            state[team] = {}
        state[team][cur] = body.model_dump()
        save_team_state(state)
    log_write(info, f"PUT team-state/{team}/{cur} — hard_cap={body.hard_cap} mle_used={body.mle_used} bae_used={body.bae_used} mle_type={body.mle_type}")
    return {"season": cur, **state[team][cur], "bae_available": _bae_available(state, team, cur)}


# ── Trade Exceptions (TPE) ──────────────────────────────────────────────────
# Rulebook § 4.1a. Not itself a tradeable asset — belongs to the team that
# banked it. Both ends are automated in txn/trades.py: _apply_trade banks a
# new exception when an over-the-cap team sends out more salary than it takes
# back, and draws down the balance when one is used via `tpe_usage`. The
# endpoints below remain for manual entry and correction (the 4 original
# entries were ported by hand from the league's roster/cap spreadsheet).

def load_trade_exceptions() -> dict:
    return _load_json(TRADE_EXCEPTIONS_FILE, {})


def save_trade_exceptions(data: dict):
    _save_json(TRADE_EXCEPTIONS_FILE, data)


def _tpe_response(e: dict) -> dict:
    expired = e["expires_date"] < league_today_str()
    return {**e, "expired": expired}


class TradeExceptionCreate(BaseModel):
    amount: int
    acquired_date: Optional[str] = None  # YYYY-MM-DD, defaults to today
    expires_date: Optional[str] = None   # YYYY-MM-DD, defaults to acquired_date + 365 days
    note: str = ""


class TradeExceptionUpdate(BaseModel):
    remaining: Optional[int] = None
    expires_date: Optional[str] = None
    note: Optional[str] = None


@router.get("/api/trade-exceptions")
def get_all_trade_exceptions():
    data = load_trade_exceptions()
    return {team: [_tpe_response(e) for e in data.get(team, [])] for team in sorted(VALID_TEAMS)}


@router.get("/api/trade-exceptions/{team}")
def get_team_trade_exceptions(team: str):
    team = team.upper()
    if team not in VALID_TEAMS:
        raise HTTPException(status_code=404, detail="Unknown team")
    data = load_trade_exceptions()
    return [_tpe_response(e) for e in data.get(team, [])]


@router.post("/api/trade-exceptions/{team}")
def create_trade_exception(
    team: str,
    body: TradeExceptionCreate,
    info: dict = Depends(require_role("rosters")),
):
    team = team.upper()
    if team not in VALID_TEAMS:
        raise HTTPException(status_code=404, detail="Unknown team")
    if body.amount <= 0:
        raise HTTPException(status_code=422, detail="amount must be positive")
    acquired = body.acquired_date or league_today_str()
    try:
        acquired_dt = datetime.strptime(acquired, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=422, detail="acquired_date must be YYYY-MM-DD")
    if body.expires_date:
        expires = body.expires_date
    else:
        expires = (acquired_dt + timedelta(days=365)).strftime("%Y-%m-%d")
    entry = {
        "id": uuid.uuid4().hex[:12],
        "amount": body.amount,
        "remaining": body.amount,
        "acquired_date": acquired,
        "expires_date": expires,
        "note": body.note,
    }
    with _trade_exc_lock:
        data = load_trade_exceptions()
        data.setdefault(team, []).append(entry)
        save_trade_exceptions(data)
    log_write(info, f"POST trade-exceptions/{team} — ${body.amount:,} exp {expires}")
    return _tpe_response(entry)


@router.patch("/api/trade-exceptions/{team}/{exc_id}")
def update_trade_exception(
    team: str,
    exc_id: str,
    body: TradeExceptionUpdate,
    info: dict = Depends(require_role("rosters")),
):
    team = team.upper()
    if team not in VALID_TEAMS:
        raise HTTPException(status_code=404, detail="Unknown team")
    with _trade_exc_lock:
        data = load_trade_exceptions()
        for e in data.get(team, []):
            if e["id"] == exc_id:
                if body.remaining is not None:
                    if body.remaining < 0 or body.remaining > e["amount"]:
                        raise HTTPException(status_code=422, detail="remaining must be between 0 and amount")
                    e["remaining"] = body.remaining
                if body.expires_date is not None:
                    e["expires_date"] = body.expires_date
                if body.note is not None:
                    e["note"] = body.note
                save_trade_exceptions(data)
                log_write(info, f"PATCH trade-exceptions/{team}/{exc_id}")
                return _tpe_response(e)
    raise HTTPException(status_code=404, detail="Trade exception not found")


@router.delete("/api/trade-exceptions/{team}/{exc_id}")
def delete_trade_exception(team: str, exc_id: str, info: dict = Depends(require_role("rosters"))):
    team = team.upper()
    if team not in VALID_TEAMS:
        raise HTTPException(status_code=404, detail="Unknown team")
    with _trade_exc_lock:
        data = load_trade_exceptions()
        team_list = data.get(team, [])
        new_list = [e for e in team_list if e["id"] != exc_id]
        if len(new_list) == len(team_list):
            raise HTTPException(status_code=404, detail="Trade exception not found")
        data[team] = new_list
        save_trade_exceptions(data)
    log_write(info, f"DELETE trade-exceptions/{team}/{exc_id}")
    return {"ok": True}
