import copy
import re
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from .constants import (
    DATA_DIR, PLAYER_BIOS_FILE, OVR_FILE, ATTRIBUTES_FILE, VALID_TEAMS,
    RATINGS_UPDATED_FILE, _ratings_updated_lock,
    RATINGS_SPECIAL_FILE, _ratings_special_lock,
    _ovr_lock, _txn_lock, CURATOR_FIELDS, BIO_REWARD_FIELDS, BIO_REWARDS_FILE, _bio_rewards_lock, logger,
)
from .storage import _load_json, _load_json_shared, _save_json, read_csv, log_write, shared_json_response
from .names import player_name
from .auth import get_token_info, has_role, require_any_role, require_admin, require_role
from .bets import _award_bio_reward, NBY_BIO_REWARD

router = APIRouter()

VALID_POSITIONS = {"PG", "SG", "SF", "PF", "C"}

# Rulebook § 2.3. Positions in floor order.
POSITION_ORDER = ["PG", "SG", "SF", "PF", "C"]

# ── Positions ─────────────────────────────────────────────────────────────────
#
# A player keeps his positions until his team takes 2K's current ones (§ 2.3,
# ruled 2026-11-15). A 2K re-rating doesn't move him, and neither does a
# trade: the choice is always "stay what he is" or "update to 2K's today",
# made by his team (`take_2k_position` on the team-settings PUT). The record
# is the bio's `position`:
#
#   {"primary": "SG", "secondary": "SF", "team": "BOS", "set": "2026-10-24",
#    "reason": "initial" | "team update" | "team change" | "bio"}
#
# `secondary` there is 2K's secondary at the moment it was taken: the
# default, used while the team hasn't chosen. `team` is where he is now
# ("team change" marks a trade, which moves nothing but this and drops the
# old team's chosen secondary). "bio" marks a record seeded from the old
# hand-kept `pos` list for a player 2K had no rating for; it is replaced from
# 2K as soon as one exists.
#
# The team's own choice is the bio's `secondary_pos`: null means it hasn't
# chosen, "none" means it removed the secondary, a position is its pick. A
# legal pick is one step from the primary or any position 2K has ever listed
# for him (`secondary_pool`). One outside that is saved anyway and flagged
# for the streamer, whose setting it in 2K is the OK.
#
# The bio's `pos` is derived: [primary, effective secondary], rewritten
# whenever either changes, so the many pages that read it agree with this.
NO_SECONDARY = "none"


def _snaps(slug: str, attrs: Optional[dict]) -> list:
    return (attrs if attrs is not None else load_attributes()).get(slug) or []


def _twok_pos(slug: str, attrs: Optional[dict] = None) -> list[str]:
    """2K's position list as of the latest scrape, valid positions only."""
    entries = _snaps(slug, attrs)
    pos = entries[-1].get("2k_pos") if entries else None
    return [p for p in pos if p in POSITION_ORDER] if isinstance(pos, list) else []


def _twok_primary(slug: str, attrs: Optional[dict] = None) -> Optional[str]:
    """2K's primary today. Not the player's primary: see _primary_pos."""
    pos = _twok_pos(slug, attrs)
    return pos[0] if pos else None


def _twok_secondary(slug: str, attrs: Optional[dict] = None) -> Optional[str]:
    """2K's secondary today, as 2K has it."""
    pos = _twok_pos(slug, attrs)
    return pos[1] if len(pos) > 1 and pos[1] != pos[0] else None


def twok_positions_seen(slug: str, attrs: Optional[dict] = None) -> list[str]:
    """Every position 2K has listed for him in any scrape, in PG→C order."""
    seen = set()
    for e in _snaps(slug, attrs):
        pos = e.get("2k_pos")
        if isinstance(pos, list):
            seen.update(p for p in pos if p in POSITION_ORDER)
    return [p for p in POSITION_ORDER if p in seen]


def _primary_pos(slug: str, attrs: Optional[dict] = None, bio: Optional[dict] = None) -> Optional[str]:
    """The player's primary: the frozen one, or 2K's today if he has none
    yet. Pass `attrs` (load_attributes()) and `bio` when asking about many
    players: attributes is 2.7MB, and loading it per player made a 400-player
    slate take a minute."""
    if bio is None:
        bio = load_player_bios().get(slug) or {}
    rec = bio.get("position") or {}
    if rec.get("primary") in POSITION_ORDER:
        return rec["primary"]
    return _twok_primary(slug, attrs)


def default_secondary(slug: str, bio: dict, attrs: Optional[dict] = None) -> Optional[str]:
    """The secondary he has while his team hasn't chosen: the one frozen with
    his primary, or 2K's today if nothing is frozen."""
    rec = bio.get("position") or {}
    if rec.get("primary") in POSITION_ORDER:
        sec = rec.get("secondary")
        return sec if sec in POSITION_ORDER and sec != rec["primary"] else None
    return _twok_secondary(slug, attrs)


def effective_secondary(slug: str, bio: dict, attrs: Optional[dict] = None) -> Optional[str]:
    """The secondary a player actually has: his team's pick, or the default."""
    sec = bio.get("secondary_pos") or None
    if sec == NO_SECONDARY:
        return None
    if sec:
        return sec
    return default_secondary(slug, bio, attrs)


def secondary_pos_options(primary: Optional[str]) -> list[str]:
    """§ 2.3's one step either side of the primary."""
    if primary not in POSITION_ORDER:
        return []
    i = POSITION_ORDER.index(primary)
    return [POSITION_ORDER[j] for j in (i - 1, i + 1) if 0 <= j < len(POSITION_ORDER)]


def secondary_pool(slug: str, bio: dict, attrs: Optional[dict] = None) -> list[str]:
    """Every legal secondary: one step from the primary, or any position 2K
    has ever listed for him. Never the primary itself."""
    primary = _primary_pos(slug, attrs, bio)
    if primary is None:
        return []
    ok = set(secondary_pos_options(primary)) | set(twok_positions_seen(slug, attrs))
    rec = bio.get("position") or {}
    if rec.get("secondary") in POSITION_ORDER:
        ok.add(rec["secondary"])   # a "bio" seed, which 2K may never have listed
    ok.discard(primary)
    return [p for p in POSITION_ORDER if p in ok]


def secondary_is_legal(slug: str, bio: dict, secondary: Optional[str], attrs: Optional[dict] = None) -> bool:
    """No secondary is always legal; otherwise it must be in the pool."""
    if not secondary or secondary == NO_SECONDARY:
        return True
    return secondary in secondary_pool(slug, bio, attrs)


def eligible_positions(slug: str, bio: dict, attrs: Optional[dict] = None) -> list[str]:
    """[primary, effective secondary]: what the bio's `pos` holds."""
    primary = _primary_pos(slug, attrs, bio)
    if primary is None:
        return []
    sec = effective_secondary(slug, bio, attrs)
    return [primary] + ([sec] if sec in POSITION_ORDER and sec != primary else [])


def _sync_pos(slug: str, bio: dict, attrs: Optional[dict]) -> bool:
    """Rewrite the bio's derived `pos`. True if it changed."""
    new = eligible_positions(slug, bio, attrs)
    if not new or bio.get("pos") == new:
        return False
    bio["pos"] = new
    return True


def _freeze(slug: str, bio: dict, team: Optional[str], attrs: Optional[dict], reason: str, today: str) -> bool:
    """Freeze his positions from 2K as it is now (or, with no 2K rating, from
    the old `pos` list). True if anything on the bio changed."""
    twok = _twok_pos(slug, attrs)
    if twok:
        primary, secondary = twok[0], (twok[1] if len(twok) > 1 else None)
    else:
        old = [p for p in (bio.get("pos") or []) if p in POSITION_ORDER]
        if not old:
            return False
        primary, secondary, reason = old[0], (old[1] if len(old) > 1 else None), "bio"
    if secondary == primary:
        secondary = None
    bio["position"] = {"primary": primary, "secondary": secondary, "team": team,
                       "set": today, "reason": reason}
    _sync_pos(slug, bio, attrs)
    return True


def reconcile_positions(bios: dict, team_map: dict, attrs: dict, today: str) -> list[str]:
    """Freeze whoever needs it, in place. Returns the slugs changed.

    - no record yet: frozen from 2K now ("initial");
    - a "bio" seed and 2K now rates him: frozen from 2K;
    - on a team other than the record's: the old team's chosen secondary is
      dropped and the record moves to the new team. His positions stay: only
      his team taking 2K's (take_2k_position) changes them;
    - otherwise only the derived `pos` is brought up to date."""
    changed = []
    for slug, bio in bios.items():
        if not isinstance(bio, dict):
            continue
        team = team_map.get(slug)
        rec = bio.get("position")
        if not isinstance(rec, dict) or rec.get("primary") not in POSITION_ORDER:
            hit = _freeze(slug, bio, team, attrs, "initial", today)
        elif rec.get("reason") == "bio" and _twok_pos(slug, attrs):
            hit = _freeze(slug, bio, team or rec.get("team"), attrs, "initial", today)
        elif team and team != rec.get("team"):
            bio["secondary_pos"] = None
            bio["position"] = {**rec, "team": team, "reason": "team change"}
            _sync_pos(slug, bio, attrs)
            hit = True
        else:
            hit = _sync_pos(slug, bio, attrs)
        if hit:
            changed.append(slug)
    return changed


_roster_mtimes: Optional[tuple] = None


def _roster_stamp() -> tuple:
    out = []
    for team in sorted(VALID_TEAMS):
        p = DATA_DIR / f"{team.lower()}-roster.csv"
        try:
            out.append(p.stat().st_mtime_ns)
        except OSError:
            out.append(0)
    return tuple(out)


def reconcile_positions_now(force: bool = False) -> list[str]:
    """Run reconcile_positions against the files, if any roster has changed
    since the last run (or `force`). Called after every API write and at
    startup, so a trade or signing re-freezes the player within the request
    that made it."""
    global _roster_mtimes
    from .league_time import league_today_str
    stamp = _roster_stamp()
    if not force and stamp == _roster_mtimes:
        return []
    with _txn_lock:
        bios = load_player_bios()
        changed = reconcile_positions(bios, _build_team_map(), load_attributes(), league_today_str())
        if changed:
            save_player_bios(bios)
        _roster_mtimes = stamp
    if changed:
        logger.info("positions: froze/updated %d player(s): %s", len(changed),
                    ", ".join(changed[:20]) + (" …" if len(changed) > 20 else ""))
    return changed


def _check_secondary_pos(slug: str, secondary: Optional[str], bio: Optional[dict] = None):
    """A team may pick any position but the primary. One outside the pool is
    saved anyway: there are exceptions, so it is flagged for the streamer,
    and setting it in 2K is the streamer's OK."""
    if not secondary or secondary == NO_SECONDARY:
        return
    if secondary not in POSITION_ORDER:
        raise HTTPException(status_code=422, detail=f"Unknown position: {secondary}")
    primary = _primary_pos(slug, None, bio)
    if primary is None:
        raise HTTPException(status_code=422, detail="This player has no primary position yet, so no secondary position can be set (§ 2.3)")
    if secondary == primary:
        raise HTTPException(status_code=422, detail=f"{secondary} is already his primary position")


def load_player_bios() -> dict:
    return _load_json(PLAYER_BIOS_FILE, {})


def player_bios_shared() -> dict:
    """player-bios.json for read-only paths: parsed once per file change and
    shared between requests (`_load_json_shared`). **Never mutate it** — a
    path that edits bios uses `load_player_bios()`, which hands out its own
    copy."""
    return _load_json_shared(PLAYER_BIOS_FILE, {})


def save_player_bios(data: dict):
    _save_json(PLAYER_BIOS_FILE, data)


def load_ovr() -> dict:
    return _load_json(OVR_FILE, {})


def ovr_shared() -> dict:
    """ovr-history.json, shared and read-only like `player_bios_shared`."""
    return _load_json_shared(OVR_FILE, {})


def save_ovr(data: dict):
    _save_json(OVR_FILE, data)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _display_name(canonical: str) -> str:
    """'LAST, FIRST' bio name -> 'First Last', the way the site shows it
    (names.player_name, the mirror of names.js): "Jared McCain", "RJ Barrett",
    "Royce O'Neale". Until 2026-11-16 this title-cased, giving "Jared Mccain"."""
    return player_name(canonical) if canonical else ''


def _build_team_map() -> dict[str, str]:
    result = {}
    for team in VALID_TEAMS:
        path = DATA_DIR / f"{team.lower()}-roster.csv"
        if not path.exists():
            continue
        _, rows = read_csv(path)
        for row in rows:
            slug = row.get("SLUG", "").strip()
            if slug:
                result[slug] = team
    return result


def _block_key(name: str) -> str:
    """How trading-block names compare. The block stores display names written
    by three casers over the years: hand-typed ("Jared McCain"), the old
    title-case ("Jared Mccain", "Royce Oneale") and names.py ("Royce
    O'Neale"). Ignoring case, apostrophes and periods makes them one name, or
    the same player reads as absent and gets listed twice. Mirrors nameKey in
    nbn-today/trade/index.html."""
    return " ".join(re.sub(r"['’.]", "", name or "").casefold().split())


def drop_dealt_picks(team: str, block: dict, claims: dict) -> list[dict]:
    """Take the picks `team` has no stake in, or that have been used, off its
    normalized block, off limits included. Returns what came off. `claims` is
    `tradeblock_board._pick_claims()`; empty means it couldn't be read, and
    nothing is touched."""
    from .tradeblock_board import _holds
    gone = []
    for lst in (block, block["off_limits"]) if claims else ():
        gone += [p for p in lst["picks"] if not _holds(team, p, claims)]
        lst["picks"] = [p for p in lst["picks"] if _holds(team, p, claims)]
    return gone


def _scrub_trading_block(removals: dict[str, set[str]], bios: dict, pick_teams=()) -> None:
    """Remove players from their source teams' trading block entries after a trade or release.
    Every way off a roster comes through here, so it also tells a team whose
    saved rotation just lost someone.

    removals: {team_abbr: {slug, ...}}
    pick_teams: teams that just traded a pick. Theirs come off by what the team
    still holds, not by which pick moved: trading a protected pick can leave it
    a stake, and trading one half of a swap gives up both.
    """
    from . import fo_hooks
    fo_hooks.left_roster(removals)
    from .roster_picks import (load_trading_block, save_trading_block, trading_block_lock,
                               _normalize_team_block)
    claims = {}
    if pick_teams:
        from .tradeblock_board import _pick_claims
        try:
            claims = _pick_claims()
        except Exception as exc:    # a listing isn't worth undoing the trade for
            logger.warning("trading block: couldn't check picks after a trade: %s", exc)
    with trading_block_lock:
        data = load_trading_block()
        changed = False
        for team in pick_teams:
            block = _normalize_team_block(data.get(team, []))
            if drop_dealt_picks(team, block, claims):
                data[team] = block
                changed = True
        for team, slugs in removals.items():
            display_names = {_block_key(_display_name(bios[s].get('name', ''))) for s in slugs if s in bios}
            display_names.discard('')
            if not display_names:
                continue
            block = _normalize_team_block(data.get(team, []))
            # Off limits too: a player traded away is no longer this team's to protect.
            for lst in (block, block["off_limits"]):
                original = lst["players"]
                updated  = [e for e in original if _block_key(e.get('player')) not in display_names]
                if len(updated) != len(original):
                    lst["players"] = updated
                    data[team] = block
                    changed = True
        if changed:
            save_trading_block(data)


# ── Pydantic models ───────────────────────────────────────────────────────────

class PlayerBio(BaseModel):
    name: str
    pos: list[str] = []
    dob: str = ""
    college: str = ""
    country: str = ""
    draft_year: Optional[int] = None
    draft_round: Optional[int] = None
    draft_pick: Optional[int] = None
    draft_team: Optional[str] = None
    photo_url: str = ""
    height: str = ""
    weight: Optional[int] = None
    wingspan: str = ""
    type: str = ""
    cap_holds: dict[str, str] = {}
    bird_tiers: dict[str, str] = {}
    salaries: dict[str, str] = {}
    guaranteed: dict[str, str] = {}
    guarantee_dates: dict[str, str] = {}
    guarantee_schedule: dict[str, list[dict]] = {}
    contracts: list[dict] = []
    jersey_number: Optional[str] = None
    secondary_pos: Optional[str] = None
    retired: bool = False
    notes: str = ""


class PlayerCreate(PlayerBio):
    slug: str


class TeamSettingsUpdate(BaseModel):
    jersey_number: Optional[str] = None
    secondary_pos: Optional[str] = None
    # § 2.3: replace his positions with 2K's today. Otherwise he stays as is.
    take_2k_position: bool = False


def differs_from_2k(slug: str, bio: dict, attrs: Optional[dict] = None) -> bool:
    """Whether 2K lists him differently from his positions now, so his team
    has the choice to take 2K's."""
    twok = _twok_pos(slug, attrs)
    if not twok:
        return False
    rec = bio.get("position") or {}
    sec = twok[1] if len(twok) > 1 and twok[1] != twok[0] else None
    return rec.get("primary") != twok[0] or rec.get("secondary") != sec


class OvrEntry(BaseModel):
    date: str
    ovr: int


class OvrBatchEntry(BaseModel):
    slug: str
    date: str
    ovr: int


# ── Bio reward helpers ────────────────────────────────────────────────────────

def _is_bio_empty(val) -> bool:
    if val is None:
        return True
    if isinstance(val, str):
        return val == ""
    return False


def _maybe_award_bio_reward(member: str, slug: str, old_bio: dict, new_bio: dict):
    """Award NB¥100 per BIO_REWARD_FIELD that goes from empty to non-empty for the first time."""
    newly_filled = [
        f for f in BIO_REWARD_FIELDS
        if _is_bio_empty(old_bio.get(f)) and not _is_bio_empty(new_bio.get(f))
    ]
    if not newly_filled:
        return
    with _bio_rewards_lock:
        rewarded = _load_json(BIO_REWARDS_FILE, {})
        new_fields = [f for f in newly_filled if f"{slug}:{f}" not in rewarded]
        if not new_fields:
            return
        for f in new_fields:
            rewarded[f"{slug}:{f}"] = True
        _save_json(BIO_REWARDS_FILE, rewarded)
    _award_bio_reward(member, NBY_BIO_REWARD * len(new_fields))


# ── Player routes ─────────────────────────────────────────────────────────────

@router.get("/api/players")
def get_players(slugs: Optional[str] = None):
    # `?slugs=a,b,c` returns only those bios. The whole file is ~85KB gzipped,
    # which a page naming a dozen players (the homepage feed) shouldn't pay.
    # Unknown slugs are simply absent from the result. Read-only, so it reads
    # the shared parse rather than the 620KB file on every call.
    if slugs is None:
        return shared_json_response("players", [PLAYER_BIOS_FILE], player_bios_shared)
    bios = player_bios_shared()
    wanted = {s.strip() for s in slugs.split(",") if s.strip()}
    return {s: bios[s] for s in wanted if s in bios}


@router.post("/api/players")
def create_player(body: PlayerCreate, info: dict = Depends(require_any_role("rosters"))):
    slug = body.slug.strip().lower()
    if not slug:
        raise HTTPException(status_code=422, detail="slug is required")
    invalid_pos = [p for p in body.pos if p not in VALID_POSITIONS]
    if invalid_pos:
        raise HTTPException(status_code=422, detail=f"Invalid positions: {invalid_pos}")
    _check_secondary_pos(slug, body.secondary_pos)
    from .league_time import league_today_str
    # Under the lock every other bios writer takes: without it, a transaction
    # saving player-bios.json between this load and save was overwritten.
    with _txn_lock:
        bios = load_player_bios()
        if slug in bios:
            raise HTTPException(status_code=409, detail="Player already exists")
        data = body.model_dump()
        data.pop("slug")
        # `pos` on a new player is only the seed for his frozen positions, used
        # until 2K rates him.
        _freeze(slug, data, _build_team_map().get(slug), None, "initial", league_today_str())
        bios[slug] = data
        save_player_bios(bios)
    log_write(info, f"POST players — created {slug!r} ({body.name})")
    return {"ok": True, "slug": slug}


@router.put("/api/players/{slug}")
def update_player(slug: str, body: PlayerBio, info: dict = Depends(require_any_role("rosters", "curator"))):
    invalid_pos = [p for p in body.pos if p not in VALID_POSITIONS]
    if invalid_pos:
        raise HTTPException(status_code=422, detail=f"Invalid positions: {invalid_pos}")
    with _txn_lock:
        bios = load_player_bios()
        existed = slug in bios
        old_bio = dict(bios.get(slug, {}))

        # § 2.3 applies only when this write changes secondary_pos, so a bio edit
        # that carries an older, now-invalid value along doesn't fail on it.
        if 'secondary_pos' in body.model_fields_set and body.secondary_pos != old_bio.get('secondary_pos'):
            _check_secondary_pos(slug, body.secondary_pos, old_bio)
        # `pos` is derived from the frozen positions (see "Positions" above),
        # so a bio edit can't set it.
        if has_role(info, "curator") and not has_role(info, "rosters") and not has_role(info, "admin"):
            existing = bios.get(slug, {})
            update_data = body.model_dump()
            for field in CURATOR_FIELDS:
                existing[field] = update_data[field]
            bios[slug] = existing
            new_bio = existing
        else:
            # Merge onto the existing record instead of replacing it wholesale.
            # Any key the PlayerBio model doesn't declare (e.g. draft_team, stamped
            # directly by the draft-pick transaction) or that this particular caller
            # simply didn't include in its JSON body must survive untouched — a full
            # replace has silently wiped fields like this before (jersey_number).
            update = body.model_dump(exclude_unset=True)
            if old_bio.get("position"):
                update.pop("pos", None)
            bios[slug] = {**old_bio, **update}
            new_bio = bios[slug]
        _sync_pos(slug, bios[slug], None)
        save_player_bios(bios)
    log_write(info, f"PUT players/{slug} ({body.name})")
    if existed:
        _maybe_award_bio_reward(info["name"], slug, old_bio, new_bio)
    return {"ok": True}


@router.put("/api/players/{slug}/team-settings")
def update_team_settings(slug: str, body: TeamSettingsUpdate, info: dict = Depends(get_token_info)):
    bios = load_player_bios()
    if slug not in bios:
        raise HTTPException(status_code=404, detail="Player not found")

    # Deliberately narrower than most roster writes: only the player's own
    # team role may set these, never admin/rosters/bod — these are the team's
    # own cosmetic identity choices (jersey number, chosen secondary position),
    # not league-administered roster data.
    team_roles = {r.upper() for r in info.get("roles", []) if r.upper() in VALID_TEAMS}
    if not team_roles:
        raise HTTPException(status_code=403, detail="Insufficient permissions")
    team_map = _build_team_map()
    player_team = team_map.get(slug)
    if not player_team or player_team not in team_roles:
        raise HTTPException(status_code=403, detail="Player is not on your roster")

    if body.jersey_number is not None and not re.fullmatch(r'\d{1,2}', body.jersey_number):
        raise HTTPException(status_code=422, detail="jersey_number must be 1–2 digits")
    # A player who just changed teams is frozen again first, so this team's
    # pick lands on his new record rather than being dropped with the old.
    reconcile_positions_now()
    if body.take_2k_position and not _twok_pos(slug):
        raise HTTPException(status_code=422, detail="2K has no position for this player yet")
    if body.take_2k_position:
        # Checked against the primary he is about to have.
        preview = copy.deepcopy(load_player_bios().get(slug) or {})
        _freeze(slug, preview, player_team, None, "team update", "")
        _check_secondary_pos(slug, body.secondary_pos, preview)
    else:
        _check_secondary_pos(slug, body.secondary_pos)

    from . import coaching_settings, game_day_notify
    # The team page saves every changed player at once, so these requests
    # arrive in parallel. Without the lock each one reloads the file, sets its
    # own player and writes it back over the others, and only the last save
    # survives.
    with _txn_lock:
        bios = load_player_bios()
        old_jersey = bios[slug].get("jersey_number") or None
        jersey_changed = old_jersey != (body.jersey_number or None)
        took_2k = body.take_2k_position and differs_from_2k(slug, bios[slug])
        pos_changed = ((bios[slug].get("secondary_pos") or None) != (body.secondary_pos or None)
                       or jersey_changed or took_2k)
        # Tell the streamer once, on the way from nothing waiting to something.
        # Coaching settings waiting count too: the streamer enters both from
        # one card, so a team saving both gets one message, not two.
        # A failed check only costs the message, never the save.
        try:
            already_waiting = pos_changed and (coaching_settings.has_position_changes(player_team)
                                               or coaching_settings.coaching_pending(player_team)
                                               or coaching_settings.note_open(player_team))
        except Exception:
            already_waiting = True

        bios[slug]["jersey_number"] = body.jersey_number
        bios[slug]["secondary_pos"] = body.secondary_pos
        if took_2k:
            from .league_time import league_today_str
            _freeze(slug, bios[slug], player_team, None, "team update", league_today_str())
        _sync_pos(slug, bios[slug], None)
        save_player_bios(bios)
    log_write(info, f"PUT players/{slug}/team-settings — jersey={body.jersey_number} secondary_pos={body.secondary_pos}"
                    + (f" took 2K's position {bios[slug]['position']['primary']}" if took_2k else ""))
    if jersey_changed:
        coaching_settings.note_jersey_change(player_team, slug, old_jersey)
    try:
        if pos_changed and not already_waiting and coaching_settings.has_position_changes(player_team):
            game_day_notify.positions_changed(player_team, info.get("name"))
    except Exception as exc:
        logger.warning("positions_changed check failed for %s: %s", player_team, exc)
    return {"ok": True}


# ── OVR routes ────────────────────────────────────────────────────────────────

@router.get("/api/ovr")
def get_ovr():
    # Encoded once per change to the file. Every player page load asks for
    # the whole history, and a scraper walking the player pages fires it
    # hundreds of times a minute.
    return shared_json_response("ovr", [OVR_FILE], ovr_shared)


@router.get("/api/ovr/current")
def get_ovr_current():
    history = load_ovr()
    return {slug: entries[-1]["ovr"] for slug, entries in history.items() if entries}


@router.put("/api/ovr/{slug}")
def put_ovr(slug: str, body: OvrEntry, info: dict = Depends(require_any_role("rosters", "curator"))):
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', body.date):
        raise HTTPException(status_code=422, detail="date must be YYYY-MM-DD")
    if not (50 <= body.ovr <= 99):
        raise HTTPException(status_code=422, detail="ovr must be 50–99")
    with _ovr_lock:
        history = load_ovr()
        entries = history.get(slug, [])
        entries.append({"date": body.date, "ovr": body.ovr})
        entries.sort(key=lambda e: e["date"])
        history[slug] = entries
        save_ovr(history)
    log_write(info, f"PUT ovr/{slug} — {body.date} {body.ovr}")
    return {"ok": True}


@router.put("/api/ovr/{slug}/history")
def put_ovr_history(slug: str, body: list[OvrEntry], info: dict = Depends(require_any_role("rosters", "curator"))):
    bad_dates = [e.date for e in body if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', e.date)]
    if bad_dates:
        raise HTTPException(status_code=422, detail=f"bad date format: {bad_dates}")
    bad_ovr = [e.ovr for e in body if not (50 <= e.ovr <= 99)]
    if bad_ovr:
        raise HTTPException(status_code=422, detail="ovr must be 50–99")
    entries = sorted([{"date": e.date, "ovr": e.ovr} for e in body], key=lambda e: e["date"])
    with _ovr_lock:
        history = load_ovr()
        history[slug] = entries
        save_ovr(history)
    log_write(info, f"PUT ovr/{slug}/history — {len(entries)} entries")
    return {"ok": True}


@router.post("/api/ovr/batch")
def post_ovr_batch(body: list[OvrBatchEntry], info: dict = Depends(require_admin)):
    bad_dates = [e.slug for e in body if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', e.date)]
    if bad_dates:
        raise HTTPException(status_code=422, detail=f"bad date format for: {bad_dates}")
    with _ovr_lock:
        history = load_ovr()
        for entry in body:
            entries = history.get(entry.slug, [])
            entries.append({"date": entry.date, "ovr": entry.ovr})
            entries.sort(key=lambda e: e["date"])
            history[entry.slug] = entries
        save_ovr(history)
    log_write(info, f"POST ovr/batch — {len(body)} entries")
    return {"ok": True, "count": len(body)}


# ── Attribute routes ──────────────────────────────────────────────────────────
# player-attributes.json is written by build/scrape_2k_attributes.py (2kratings.com
# scrape), not through this API — these routes are read-only.
# Stored as {slug: [snapshot, ...]} (append-only, oldest first, mirrors
# ovr-history.json) — a new snapshot is only appended when the scrape detects
# a real change, so "current" is always the last entry in the list.

def load_attributes() -> dict:
    return _load_json(ATTRIBUTES_FILE, {})


@router.get("/api/attributes")
def get_attributes():
    # The whole 2.7 MB history, parsed and re-encoded on every player page
    # load until 2026-11-17, when a scraper walking the player pages ran 40
    # of these at once and froze the API for six minutes. Shared now, like
    # /api/attributes/current.
    return shared_json_response("attributes", [ATTRIBUTES_FILE],
                                lambda: _load_json_shared(ATTRIBUTES_FILE, {}))


@router.get("/api/attributes/current")
def get_attributes_current():
    # `2k_pos_seen` rides along: every position 2K has listed for him, which
    # the team page needs for the secondary pool (see "Positions" above).
    # Built once per change to the file: the 2.7MB history was parsed and the
    # 900KB answer encoded on every team page load.
    def build():
        history = _load_json_shared(ATTRIBUTES_FILE, {})
        return {slug: {**entries[-1], "2k_pos_seen": twok_positions_seen(slug, history)}
                for slug, entries in history.items() if entries}
    return shared_json_response("attributes-current", [ATTRIBUTES_FILE], build)


@router.get("/api/attributes/{slug}")
def get_player_attributes(slug: str):
    entries = load_attributes().get(slug)
    if not entries:
        raise HTTPException(status_code=404, detail="No attribute data for this player")
    return entries[-1]


@router.get("/api/attributes/{slug}/history")
def get_player_attributes_history(slug: str):
    entries = load_attributes().get(slug)
    if not entries:
        raise HTTPException(status_code=404, detail="No attribute data for this player")
    return entries


# ── Ratings changes ───────────────────────────────────────────────────────────
# Derived, not stored: player-attributes.json is already a full append-only
# snapshot history per player (a new entry only lands when something really
# changed -- see the module comment above), so "who changed and by how much"
# is just consecutive-pair diffing within each player's own list. No separate
# log to write or keep in sync, and it surfaces every change already on
# record rather than only ones from scrapes run after this endpoint existed.

def _diff_2k_snapshots(prev: dict, cur: dict) -> dict:
    change = {}
    if prev.get("2k_ovr") != cur.get("2k_ovr"):
        change["ovr"] = {"old": prev.get("2k_ovr"), "new": cur.get("2k_ovr")}
    if prev.get("2k_pos") != cur.get("2k_pos"):
        change["position"] = {"old": prev.get("2k_pos"), "new": cur.get("2k_pos")}

    prev_attrs, cur_attrs = prev.get("attributes", {}), cur.get("attributes", {})
    changed_attrs = {
        k: {"old": prev_attrs.get(k), "new": v}
        for k, v in cur_attrs.items()
        if prev_attrs.get(k) != v
    }
    if changed_attrs:
        change["attributes"] = changed_attrs

    prev_badges, cur_badges = prev.get("badges", []), cur.get("badges", [])
    if prev_badges != cur_badges:
        prev_names = {b["name"] for b in prev_badges}
        cur_names = {b["name"] for b in cur_badges}
        gained = sorted(cur_names - prev_names)
        lost = sorted(prev_names - cur_names)
        prev_tiers = {b["name"]: b["tier"] for b in prev_badges}
        cur_tiers = {b["name"]: b["tier"] for b in cur_badges}
        retiered = {
            n: {"old": prev_tiers[n], "new": cur_tiers[n]}
            for n in (prev_names & cur_names) if prev_tiers[n] != cur_tiers[n]
        }
        if gained:
            change["badges_gained"] = gained
        if lost:
            change["badges_lost"] = lost
        if retiered:
            change["badges_retiered"] = retiered

    return change


# Every change in player-attributes.json, diffed once per change to it (or to
# the bios, which name each change) and kept until then. Diffing every snapshot
# of every player was most of what /api/ratings-changes cost, on every homepage
# load. Keyed on each file's stat, like the gamelog index: an atomic write
# replaces the inode, so any save is a miss. Only the diff is kept, never the
# parsed attributes file, and the committee's ticks are applied per request,
# since they change far more often than the scrape.
_RATINGS_CHANGES: dict = {}


def _file_stamp(path) -> Optional[tuple]:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def _diff_all_ratings(history: dict, bios: dict) -> list[dict]:
    entries = []
    for player_slug, snapshots in history.items():
        for prev, cur in zip(snapshots, snapshots[1:]):
            change = _diff_2k_snapshots(prev, cur)
            if not change:
                continue
            change["date"] = cur.get("date", "")
            change["slug"] = player_slug
            change["name"] = bios.get(player_slug, {}).get("name") or cur.get("2k_name") or player_slug
            # Stamped by the scrape at the moment it ran (see scrape_2k_attributes.py's
            # module docstring) -- never reconstructed here, so it's null for any
            # snapshot taken before "team" started being recorded.
            change["team"] = cur.get("team")
            # The real NBA team 2K listed him on when this snapshot was taken
            # (null for 2K's free agents, and for snapshots before 2026-11-21).
            change["nba_team"] = cur.get("nba_team")
            # True when this change was a not-yet-rated stub (2K hadn't assigned
            # the player a real rating -- see scrape_2k_attributes.py's
            # STUB_OVR_THRESHOLD/DIVERGENCE_THRESHOLD) and so was never synced
            # into the live OVR badge/roster tables. Absent (falsy) for any
            # snapshot taken before this field existed, same as "team" above.
            change["ovr_stub"] = bool(cur.get("ovr_stub"))
            entries.append(change)
    # Stable sort, so equal dates keep file order, as they always have.
    entries.sort(key=lambda e: e["date"], reverse=True)
    return entries


def all_ratings_changes() -> list[dict]:
    """Every 2K ratings change, newest first, without the committee's ticks.
    **Read-only**: the list is shared between requests. With either file
    missing (a test's patched loaders) nothing is cached."""
    key = (_file_stamp(ATTRIBUTES_FILE), _file_stamp(PLAYER_BIOS_FILE))
    # One read and one write of a single (key, entries) pair. It used to be
    # two keys on a dict that a rebuild cleared and refilled: a request that
    # had matched the key could look up "entries" in that gap and 500 (seen
    # on /api/ratings-changes?latest=1, 2026-11-16).
    hit = _RATINGS_CHANGES.get("v")
    if None not in key and hit is not None and hit[0] == key:
        return hit[1]
    entries = _diff_all_ratings(load_attributes(), load_player_bios())
    if None not in key:
        _RATINGS_CHANGES["v"] = (key, entries)
    else:
        _RATINGS_CHANGES.pop("v", None)
    return entries


@router.get("/api/ratings-changes")
def get_ratings_changes(
    slug: Optional[str] = None,
    since: Optional[str] = None,
    until: Optional[str] = None,
    limit: int = Query(2000, ge=1, le=20000),
    latest: bool = Query(False, description="only the newest scrape date's changes"),
):
    updated = _load_json(RATINGS_UPDATED_FILE, {})
    picked = [e for e in all_ratings_changes()
              if (not slug or e["slug"] == slug)
              and (not since or e["date"] >= since)
              and (not until or e["date"] <= until)]
    if latest and picked:
        picked = [e for e in picked if e["date"] == picked[0]["date"]]
    # Set once the updates committee has put this change into the league's 2K
    # roster file; null until then. A copy per entry, so the shared list
    # never carries one request's ticks into the next.
    entries = [{**e, "updated": updated.get(f"{e['slug']}|{e['date']}")} for e in picked]
    return {"count": len(entries), "entries": entries[:limit]}


def _require_ratings_change(slug: str, date: str) -> str:
    """The "slug|date" key of a real change, or 404, so a typo can't leave a
    tick nothing will ever show."""
    snapshots = load_attributes().get(slug) or []
    is_change = any(
        cur.get("date") == date and _diff_2k_snapshots(prev, cur)
        for prev, cur in zip(snapshots, snapshots[1:])
    )
    if not is_change:
        raise HTTPException(status_code=404, detail=f"No ratings change for {slug} on {date}")
    return f"{slug}|{date}"


class RatingsUpdatedBody(BaseModel):
    slug: str
    date: str
    updated: bool


@router.put("/api/ratings-changes/updated")
def set_ratings_updated(body: RatingsUpdatedBody, info: dict = Depends(require_role("updates"))):
    """Tick (or untick) one change on /ratings-changes as entered into 2K.

    A change is one player's snapshot on one date, so (slug, date) names it.
    Refuses a pair that isn't a real change, so a typo can't leave a tick
    nothing will ever show."""
    key = _require_ratings_change(body.slug, body.date)
    with _ratings_updated_lock:
        data = _load_json(RATINGS_UPDATED_FILE, {})
        if body.updated:
            data[key] = {"by": info.get("name"), "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        else:
            data.pop(key, None)
        _save_json(RATINGS_UPDATED_FILE, data)
    log_write(info, f"ratings change {key} {'marked' if body.updated else 'unmarked'} updated")
    # Loading the DNA can overwrite the positions his team set, so a streamer
    # has to look. Rostered players only: a signing re-freezes from 2K anyway.
    from . import coaching_settings
    try:
        if body.updated:
            team = _build_team_map().get(body.slug)
            if team:
                coaching_settings.note_dna_update(team, body.slug, body.date, info.get("name"))
        else:
            coaching_settings.drop_dna_update(body.slug, body.date)
    except Exception as exc:
        logger.warning("dna position check failed for %s: %s", key, exc)
    return {"slug": body.slug, "date": body.date, "updated": data.get(key)}


class RatingsSpecialBody(BaseModel):
    slug: str
    date: str
    special: bool


@router.get("/api/ratings-changes/special")
def get_ratings_special(info: dict = Depends(require_role("updates"))):
    """Every change flagged as a special request: {"slug|date": {by, at}}.
    Behind the role, unlike the public list, which never carries it."""
    return _load_json(RATINGS_SPECIAL_FILE, {})


@router.put("/api/ratings-changes/special")
def set_ratings_special(body: RatingsSpecialBody, info: dict = Depends(require_role("updates"))):
    """Flag (or unflag) one change on /ratings-changes as a special request."""
    key = _require_ratings_change(body.slug, body.date)
    with _ratings_special_lock:
        data = _load_json(RATINGS_SPECIAL_FILE, {})
        if body.special:
            data[key] = {"by": info.get("name"), "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        else:
            data.pop(key, None)
        _save_json(RATINGS_SPECIAL_FILE, data)
    log_write(info, f"ratings change {key} {'flagged' if body.special else 'unflagged'} special request")
    return {"slug": body.slug, "date": body.date, "special": data.get(key)}


# ── Team map ──────────────────────────────────────────────────────────────────

@router.get("/api/team-map")
def get_team_map():
    return _build_team_map()
