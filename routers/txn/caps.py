"""A team's books: roster counts, holds on the books, team salary, the room zone,
and whether the exception a deal names can pay for it (§ 1, § 2.1, § 3.3 to § 3.7)."""
import json
import logging
from datetime import datetime, timezone
from typing import Optional

from fastapi import HTTPException

from ..constants import (
    CAP_LEVELS_FILE, DATA_DIR, ROOKIE_SCALE_FILE, ROOM_ZONE_BASELINE_FILE, TRANSACTIONS_FILE, VALID_TEAMS,
    _state_lock,
)
from ..league_time import league_today_str
from ..players import load_player_bios
from ..roster_picks import (
    DEFAULT_SEASON_STATE, get_season_state, load_team_state, load_trade_exceptions, save_team_state,
)
from ..storage import (
    _current_league_year, _league_rollovers, _load_json, _parse_dollar, _save_json, _season_for_date,
    _season_shift, _season_start_date, log_write, read_csv,
)
from .ledger import _load_transactions
from .models import CheckResult, SetHardCapDetails, SigningBooks
from .rules import (
    _FA_HOLD_TYPES, _check_bae_absorption, _is_standard_roster_slot, _offer_deadline, _offer_hold_amount,
    _real_empty_roster_charge, _resolve_mle_bucket, _room_lock_problem,
)

# Same logger name as before the move, so log filters keep matching.
logger = logging.getLogger("routers.transactions")


def _apply_set_hard_cap(details: SetHardCapDetails, txn_date: str, info: dict, txn_id: Optional[str] = None) -> str:
    """Manually sets or clears a team's hard-cap level for the season, through
    the transaction log instead of the silent PUT /api/team-state side door
    (which leaves no reason/author trail). Unlike _maybe_set_hard_cap — the
    auto-trigger path used by sign/trade, which only ever raises the level —
    this is an explicit override and can also lower or clear it. Returns the
    team abbr."""
    team = details.team.upper()
    if team not in VALID_TEAMS:
        raise HTTPException(status_code=422, detail=f"Unknown team: {details.team!r}")
    if details.level not in ("first_apron", "second_apron", "default"):
        raise HTTPException(status_code=422, detail="level must be 'first_apron', 'second_apron', or 'default'")

    cur_season = _season_for_date(txn_date)
    new_cap = None if details.level == "default" else details.level
    with _state_lock:
        state = load_team_state()
        ts = state.get(team, {}).get(cur_season, dict(DEFAULT_SEASON_STATE))
        ts["hard_cap"] = new_cap
        ts["hard_cap_reason"] = details.reason
        # An explicit override always restamps the pointer — even to None on a
        # "default" clear — since this is the one path where the "reason" is
        # itself the override's own txn, not something to leave attributed to
        # whatever auto-trigger set it before.
        ts["hard_cap_txn_id"] = txn_id if new_cap else None
        state.setdefault(team, {})[cur_season] = ts
        save_team_state(state)

    log_write(info, f"TXN set_hard_cap_level — {team} {cur_season} -> {details.level}")
    return team


def _count_standard_roster(team: str, excluding: Optional[str] = None,
                           bios: Optional[dict] = None) -> int:
    """Standard bodies on `team`'s roster, optionally net of one player.

    `bios` is an optional hand-in of the bios the caller already has, purely to
    save a re-parse — `player-bios.json` is ~700KB and `load_player_bios()` is
    uncached, so calling this in a per-team loop without it costs a full parse
    per team (~9ms each, ~280ms over 30).

    `excluding` exists because a team's own free agent **stays on the roster CSV
    with `type: "player"`** — a cap hold is still a roster row. So re-signing him
    reuses the slot he already occupies, and the caller's `+1` would count him
    twice. This is the roster-count twin of the salary math in `_validate_sign`,
    which already nets the signee's own hold out of the projection rather than
    stacking the new contract on top of it.

    Only the signing path passes it. An offer sheet's signee is on the
    *incumbent's* roster, not the offering team's, and `convert_twoway`'s player
    is two-way and therefore already exempt from this count — both are genuine
    additions and their `+1` is right.
    """
    path = DATA_DIR / f"{team.lower()}-roster.csv"
    if not path.exists():
        return 0
    _, rows = read_csv(path)
    if bios is None:
        bios = load_player_bios()
    return sum(
        1 for r in rows
        if r.get("SLUG", "").strip()
        and r["SLUG"] != excluding
        and _is_standard_roster_slot(bios.get(r["SLUG"], {}).get("type", ""))
    )


def _standard_count_after_departure(team: str, bio: dict) -> int:
    """Standard bodies left on `team` once this player leaves it.

    Only a player who occupies a standard slot frees one. A two-way or unsigned
    draft rights was never in `_count_standard_roster`'s total, so taking one
    away must leave it unchanged — subtracting anyway read a 14-man roster as 13
    and raised a false § 2.1 warning (PHI renouncing lapsed two-way Isaac Jones,
    2026-09-25)."""
    count = _count_standard_roster(team)
    return count - 1 if _is_standard_roster_slot(bio.get("type", "")) else count


def _count_two_way_roster(team: str, excluding: Optional[str] = None) -> int:
    """§ 2.2 two-way slots in use. Same `excluding` rule as the standard count —
    a two-way whose deal has lapsed is still a roster row, so re-signing your own
    two-way must not read as claiming a fourth slot."""
    path = DATA_DIR / f"{team.lower()}-roster.csv"
    if not path.exists():
        return 0
    _, rows = read_csv(path)
    bios = load_player_bios()
    return sum(
        1 for r in rows
        if r.get("SLUG", "").strip()
        and r["SLUG"] != excluding
        and bios.get(r["SLUG"], {}).get("type", "") == "two-way"
    )


def _rookie_scale_contract(draft_year: Optional[int], draft_round: Optional[int],
                           draft_pick: Optional[int]) -> Optional[dict]:
    """§ 7.1's prescribed first-round rookie deal for one draft slot, or None
    when there's no scale on file for that year (or the pick isn't a first).

    Returns `{"salaries": {...}, "cap_holds": {...}, "amounts": [...]}`, with
    the season keys derived from the draft year: a 2026 pick's Year 1 is 26-27.

    **One reader, two callers.** The validator scores a submitted contract
    against this and the office form prefills from it, so the schedule — four
    years, Years 3 and 4 as team options, and a fifth figure that is the § 3.10
    RFA hold rather than a contract year — is stated once. `rookie-scale.json`
    is loaded per call rather than cached: it changes about once a year, and a
    stale table would silently price a real contract.
    """
    if draft_round != 1 or not draft_year or not draft_pick:
        return None
    if not ROOKIE_SCALE_FILE.exists():
        return None
    try:
        scale = json.loads(ROOKIE_SCALE_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return None
    rows = scale.get(str(draft_year))
    if not rows or not (1 <= draft_pick <= len(rows)):
        return None
    amounts = [int(a) for a in rows[draft_pick - 1]]
    if len(amounts) < 5 or not all(amounts[:5]):
        return None  # a pre-five-column table can't express the hold; don't guess

    first = f"{draft_year % 100:02d}-{(draft_year + 1) % 100:02d}"
    seasons = [first] + [_season_shift(first, i) for i in range(1, 5)]
    return {
        "amounts": amounts[:5],
        "salaries": {s: f"${a:,}" for s, a in zip(seasons, amounts[:5])},
        # Years 3 and 4 are team options; the fifth year is the free-agent hold
        # the deal rolls into, which is why it is tagged rather than left bare.
        "cap_holds": {seasons[2]: "TEAM_OPT", seasons[3]: "TEAM_OPT", seasons[4]: "RFA"},
        "seasons": seasons,
    }


def _draft_rights_hold_due(bio: dict, season: str) -> bool:
    """Whether § 7.1's cap hold applies to `bio` in `season`: an unsigned
    first-round pick who hasn't been stashed. Second-rounders and stashed picks
    carry none (§ 3.10).

    It applies from the pick's first season, and in a later one only once that
    league year has arrived with him still unsigned. A future season doesn't
    get one, since he'll have signed or been given up by then."""
    year = bio.get("draft_year")
    if (bio.get("type") != "draft-rights" or bio.get("draft_round") != 1
            or bio.get("stash") or not year):
        return False
    first = f"{year % 100:02d}-{(year + 1) % 100:02d}"
    return season == first or first < season <= _current_league_year()


def _draft_rights_hold(bio: dict, season: str) -> int:
    """§ 7.1's cap hold on an unsigned first-round pick, or 0.

    `rookie-scale.json` already holds the 120% figures, so the hold is Year 1 as
    stored. A pick whose draft has no scale on file prices at 0, because there
    is nothing to price it from; `cap_history._draft_rights` reports that case
    as None rather than 0. Signed players return before the scale is read, as
    this runs for every rostered player."""
    if not _draft_rights_hold_due(bio, season):
        return 0
    scale = _rookie_scale_contract(bio.get("draft_year"), bio.get("draft_round"), bio.get("draft_pick"))
    return scale["amounts"][0] if scale else 0


def _trade_draft_holds(details, bios: dict, season: str) -> dict[str, int]:
    """Net § 7.1 hold each team takes on in a trade, keyed by team.

    The hold follows the rights but is not outgoing or incoming salary (§ 3.10),
    so it stays out of `_trade_flows` and reaches only the cap-room side of the
    math. `_apply_trade` doesn't need it: it reads the rosters after the trade."""
    net: dict[str, int] = {}
    for xfer in details.transfers:
        for asset in xfer.assets:
            if asset.type != "player" or not asset.slug:
                continue
            hold = _draft_rights_hold(bios.get(asset.slug, {}), season)
            if hold:
                net[xfer.from_team.upper()] = net.get(xfer.from_team.upper(), 0) - hold
                net[xfer.to_team.upper()] = net.get(xfer.to_team.upper(), 0) + hold
    return net
_OPEN_OFFERS_CACHE: dict = {"key": None, "offers": []}


def _open_offer_sheets() -> list[dict]:
    """Offer sheets that have been extended but not yet resolved, newest first.

    Derived from the ledger rather than kept in its own file. A separate store
    would be a second source of truth that can drift out of step with the
    transactions it describes — and "is this offer still open?" is answerable
    exactly, by whether a matching `offer_sheet_decision` exists.

    Each entry is ``{id, date, deadline, player, offering_team, retaining_team,
    contract, hold, submitted_by, description}``. Cached against the ledger's
    (mtime, size) like `_player_acquisition_index`, since cap math consults this
    on every team-salary computation.

    A legacy combined `offer_sheet` (one that carries its own `outcome`) was
    applied at submission and is never open.
    """
    try:
        st = TRANSACTIONS_FILE.stat()
        key = (st.st_mtime, st.st_size)
    except OSError:
        key = None
    if _OPEN_OFFERS_CACHE["key"] == key and key is not None:
        return _OPEN_OFFERS_CACHE["offers"]

    decided: set[str] = set()
    offers: list[dict] = []
    for txn in _load_transactions():
        d = txn.get("details") or {}
        if txn.get("type") == "offer_sheet_decision":
            if d.get("offer_id"):
                decided.add(d["offer_id"])
        elif txn.get("type") == "offer_sheet" and not d.get("outcome"):
            offering = (d.get("offering_team") or "").upper()
            offers.append({
                "id": txn.get("id"),
                "date": txn.get("date"),
                "deadline": _offer_deadline(txn.get("date")),
                "player": d.get("player"),
                "offering_team": offering,
                "retaining_team": (d.get("retaining_team") or "").upper(),
                "contract": d.get("contract") or {},
                "hold": _offer_hold_amount(d.get("contract") or {}),
                "signing_method": d.get("signing_method"),
                "bird_rights_type": d.get("bird_rights_type"),
                "releases": d.get("releases") or [],
                "submitted_by": txn.get("created_by"),
                "description": txn.get("description") or "",
            })

    open_offers = [o for o in offers if o["id"] not in decided]
    open_offers.sort(key=lambda o: o["date"] or "", reverse=True)
    _OPEN_OFFERS_CACHE.update({"key": key, "offers": open_offers})
    return open_offers


def _pending_offer_hold(team: str, season: str) -> int:
    """§ 3.15: "The offering team has a cap hold equal to the offer sheet value
    placed on their books until the matching period concludes."

    Sum of open offer-sheet holds this team is carrying. Zero unless the team has
    an offer out, so it costs nothing for the other 29 — but it is what stops a
    team floating several offer sheets it could never collectively fund.

    Counted against the plain Cap only, exactly like the UFA/RFA holds it sits
    beside: § 3.10 excludes cap holds from Hard Cap and apron comparisons because
    a hold is a placeholder for a contract that doesn't exist yet, and a pending
    offer is the same species. It becomes real salary in both figures the moment
    the offer converts.
    """
    if season != _current_league_year():
        # The hold exists now, against the current league year's books. Applying
        # it to a future season would charge a team twice for one offer.
        return 0
    return sum(o["hold"] for o in _open_offer_sheets() if o["offering_team"] == team.upper())


def _compute_team_salary(team: str, bios: dict, season: str) -> int:
    """Sum all active salary + dead cap for a team in a given season, plus any
    § 3.15 hold from an offer sheet this team currently has outstanding and the
    § 7.1 hold on each unsigned first-round pick.

    Deliberately does NOT include the § 2.1a Empty Roster Charge. Most callers
    use this as the *baseline* of a projection and then apply their own charge
    for the roster count the transaction leaves behind — folding a charge in
    here would have every one of those double-count it against a stale count.
    A caller that wants the team's real current books adds
    `_real_empty_roster_charge` itself; `cap_history.build_rows` is the
    reference example."""
    total = 0
    path = DATA_DIR / f"{team.lower()}-roster.csv"
    if path.exists():
        _, rows = read_csv(path)
        for row in rows:
            slug = row.get("SLUG", "").strip()
            bio = bios.get(slug, {})
            total += _parse_dollar((bio.get("salaries") or {}).get(season, ""))
            total += _draft_rights_hold(bio, season)
    dc_path = DATA_DIR / f"{team.lower()}-deadcap.csv"
    if dc_path.exists():
        _, dc_rows = read_csv(dc_path)
        for row in dc_rows:
            total += _parse_dollar(row.get(season, ""))
    return total + _pending_offer_hold(team, season)


def _compute_team_salary_ex_holds(team: str, bios: dict, season: str) -> int:
    """Team Salary used for apron-level and league Hard Cap comparisons —
    excludes pure free-agent cap holds (UFA/RFA) and the § 7.1 hold on an
    unsigned first-round pick. A hold is a placeholder that
    reserves a roster spot during free agency, not a real salary obligation, so
    it doesn't count toward which apron tier a team sits in, nor toward the
    league Hard Cap (§ 1.3: "active player salaries plus dead cap" — a hold is
    not an active player salary). Conditional-but-real salary (TEAM_OPT/
    PLAYER_OPT/NON_GTD years) still counts, as does dead cap. The plain Salary
    Cap / cap-room checks (Room Exception eligibility, cap-space signings)
    still use the full `_compute_team_salary` figure — those track actual
    spendable room against the cap, where an unrenounced hold still occupies
    room until cleared."""
    total = 0
    path = DATA_DIR / f"{team.lower()}-roster.csv"
    if path.exists():
        _, rows = read_csv(path)
        for row in rows:
            slug = row.get("SLUG", "").strip()
            bio = bios.get(slug, {})
            if (bio.get("cap_holds") or {}).get(season) in _FA_HOLD_TYPES:
                continue
            total += _parse_dollar((bio.get("salaries") or {}).get(season, ""))
    dc_path = DATA_DIR / f"{team.lower()}-deadcap.csv"
    if dc_path.exists():
        _, dc_rows = read_csv(dc_path)
        for row in dc_rows:
            total += _parse_dollar(row.get(season, ""))
    return total


def load_room_zone_baseline() -> dict:
    return _load_json(ROOM_ZONE_BASELINE_FILE, {})


def save_room_zone_baseline(data: dict):
    _save_json(ROOM_ZONE_BASELINE_FILE, data)


def snapshot_room_zone_baseline(season: str, within_days: int = 7) -> list[str]:
    """§ 3.2: record every team's real Team Salary at the moment `season`'s
    league year actually begins, so Room Exception zone eligibility never has
    to guess or reconstruct after the fact — it just reads what was true on
    the day, the same way `_check_exception_absorption`'s `mle_type` lock
    already avoids re-testing once a team has actually used an exception.

    Idempotent per team/season: a team already recorded for `season` is left
    untouched, so calling this repeatedly (every pass of the scheduler loop
    in `picks_scheduler.py` — on every service start and at every rollover
    boundary) is free once it's done its job.

    Deliberately narrow: only snapshots within `within_days` of the season's
    actual rollover date. That bounds the damage from a service outage
    spanning the exact rollover moment (still caught within a few days of
    the real date) without ever back-dating a season that's genuinely been
    running for weeks — doing that would silently reintroduce a live-salary
    figure mislabeled as "July 1," exactly the bug this replaces. A season
    outside that window with no snapshot (26-27, as of this writing — it had
    already been running for five weeks when this was built) falls back to
    `_team_salary_as_of_league_year_start`'s after-the-fact reconstruction,
    kept around specifically as a bridge for seasons this snapshot missed.
    """
    rollover = _season_start_date(season, _league_rollovers())
    age_days = (datetime.now(timezone.utc).replace(tzinfo=None) - rollover).days
    if age_days < 0 or age_days > within_days:
        return []
    bios = load_player_bios()
    data = load_room_zone_baseline()
    season_data = data.setdefault(season, {})
    snapshotted = []
    for team in sorted(VALID_TEAMS):
        if team in season_data:
            continue
        season_data[team] = {
            "with_holds": _compute_team_salary(team, bios, season),
            "ex_holds": _compute_team_salary_ex_holds(team, bios, season),
            "snapshotted_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        snapshotted.append(team)
    if snapshotted:
        save_room_zone_baseline(data)
    return snapshotted
_ZONE_RECON_HANDLED_TYPES = {"trade", "sign", "sign_pick"}
_ZONE_RECON_UNHANDLED_TYPES = {"release", "option", "void_player", "renounce", "rescind_renounce", "convert_twoway", "offer_sheet", "offer_sheet_decision"}


def _team_salary_as_of_league_year_start(
    team: str, season: str, bios: dict
) -> tuple[Optional[int], Optional[int], Optional[str]]:
    """Bridge for a season whose rollover `snapshot_room_zone_baseline` never
    caught (it didn't exist yet, or the service was down past its freshness
    window) — reconstructs Team Salary (with-holds, ex-holds) as it stood at
    the start of `season`'s league year by starting from the CURRENT computed
    totals and reversing every transaction touching `team` dated after that
    rollover (honoring any BOD override in league-state.json, not just the
    plain July 1 default). `_room_exception_july1_eligible` only calls this
    when no real snapshot is on file — prefer that snapshot wherever one
    exists; this is strictly a fallback, not the primary mechanism.

    Only reverses `trade`, `sign`, and `sign_pick` — the types whose salary
    effect is fully recoverable from the log entry itself. A trade doesn't
    change a player's contract figure, so that player's *current* season
    salary is safe to use for it, unless the same player shows up in more than
    one salary-moving transaction in the reversal window — then a plain
    current-bio lookup can't tell which figure applied at which moment, and
    this abstains rather than guess. It also abstains outright if the team's
    post-rollover history includes a `release`, `option` decision,
    `void_player`, `renounce`, `convert_twoway`, or `offer_sheet` — none of
    those carry enough in the transaction log to reverse confidently (a
    release's real dead-cap split, an option's pre-decision state, a
    renounced hold's original amount aren't recoverable from the entry alone).

    Returns `(with_holds, ex_holds, None)` on success, or `(None, None, reason)`
    if it had to abstain — callers should fall back to their own prior
    behavior in that case, not treat an abstention as a real answer.
    """
    rollover = _season_start_date(season, _league_rollovers())
    rollover_str = rollover.strftime("%Y-%m-%d")

    with_holds = _compute_team_salary(team, bios, season)
    ex_holds = _compute_team_salary_ex_holds(team, bios, season)

    touched: dict[str, int] = {}
    for t in _load_transactions():
        if t.get("date", "") <= rollover_str:
            continue
        ttype = t.get("type")
        d = t.get("details", {}) or {}

        if ttype == "trade":
            if team not in (d.get("teams") or []):
                continue
            for xfer in d.get("transfers", []):
                if xfer.get("from_team") != team and xfer.get("to_team") != team:
                    continue
                sign = -1 if xfer.get("from_team") == team else 1
                for asset in xfer.get("assets", []):
                    if asset.get("type") != "player":
                        continue
                    slug = asset.get("slug")
                    touched[slug] = touched.get(slug, 0) + 1
                    sal = _parse_dollar((bios.get(slug, {}).get("salaries") or {}).get(season, ""))
                    with_holds -= sign * sal
                    ex_holds -= sign * sal
            continue

        if ttype in ("sign", "sign_pick"):
            if d.get("team") != team:
                continue
            slug = d.get("player")
            touched[slug] = touched.get(slug, 0) + 1
            new_sal = _parse_dollar((d.get("contract", {}).get("salaries") or {}).get(season, ""))
            with_holds -= new_sal
            ex_holds -= new_sal
            continue

        if d.get("team") == team or team in (d.get("teams") or []) or d.get("offering_team") == team:
            if ttype in _ZONE_RECON_UNHANDLED_TYPES:
                return None, None, (
                    f"{team}: a {ttype!r} transaction since {rollover_str} ({t.get('id')}) "
                    "can't be reversed confidently"
                )

    dupes = sorted(s for s, c in touched.items() if c > 1)
    if dupes:
        return None, None, (
            f"{team}: {', '.join(dupes)} moved more than once since {rollover_str} — "
            "can't reconstruct a reliable July-1 salary"
        )

    return with_holds, ex_holds, None


def _room_exception_july1_eligible(
    team: str, season: str, bios: dict, cap_levels: dict
) -> Optional[bool]:
    """§ 3.2: was `team` more than the full NTMLE amount below the Cap as of
    `season`'s league-year start — the real July-1 test the Room Exception
    zone assignment is supposed to run. Prefers the real recorded snapshot
    (`snapshot_room_zone_baseline`) when one exists; only falls back to
    after-the-fact reconstruction for a season the snapshot never caught.
    Returns None (couldn't determine) rather than guessing when neither
    source has an answer — callers should fall back to their prior behavior.
    """
    cl = cap_levels.get(season, {})
    cap = cl.get("cap")
    if cap is None:
        return None
    room_ceiling = cap - (cl.get("ntmle_amount", 0) or 0)

    baseline = load_room_zone_baseline().get(season, {}).get(team)
    if baseline is not None:
        return baseline["with_holds"] < room_ceiling

    with_holds, _ex_holds, warning = _team_salary_as_of_league_year_start(team, season, bios)
    if warning:
        logger.info("Room Exception July-1 reconstruction abstained: %s", warning)
        return None
    return with_holds < room_ceiling
_MLE_EXCEPTION_LABELS = {
    "ntmle": "Non-Taxpayer MLE",
    "tmle": "Taxpayer MLE",
    "room_exception": "Room Exception",
    "bae": "Bi-Annual Exception",
}


def _buyout_salary_above_ntmle(
    slug: str,
    txn_date: str,
    season: str,
    cap_levels: dict,
    prior_salary: str = "",
) -> Optional[int]:
    """§ 1.4 Row D / § 1.5.2: did this player reach free agency by having a
    contract terminated in the same season as this signing, carrying a salary
    above the full NTMLE amount? Returns that salary when it qualifies, else
    None.

    "Same Regular Season" is approximated by the league-year season clock
    (`_season_for_date`) — the only season boundary this API models, and the
    same one every other hard-cap trigger keys on. A release and a signing
    landing in the same league year therefore qualify even if one of them is
    technically in the offseason. Erring toward the league year is the safe
    direction: the rule exists to stop teams from scooping up a bought-out
    high-salary player, and that concern doesn't evaporate on the last day of
    the regular season.

    `prior_salary` is the player's release-season salary as it stood *before*
    the new contract overwrote it — needed for releases logged before
    `terminated_salary` was recorded on the transaction (added alongside this
    check), where the stored record has no salary figure of its own."""
    ntmle = (cap_levels.get(season) or {}).get("ntmle_amount")
    if not ntmle:
        return None
    for txn in _load_transactions():
        if txn.get("type") not in ("release", "void_player"):
            continue
        d = txn.get("details") or {}
        if d.get("player") != slug:
            continue
        rel_date = txn.get("date") or ""
        if not rel_date or rel_date > txn_date:
            continue
        if _season_for_date(rel_date) != season:
            continue
        salary = _parse_dollar(d.get("terminated_salary") or "") or _parse_dollar(prior_salary or "")
        if salary > ntmle:
            return salary
    return None


def _check_signing_method_funding(
    team: str,
    method: Optional[str],
    new_sal: int,
    team_salary_before: int,
    team_salary_ex_holds_before: int,
    season: str,
    cap_levels: dict,
    team_state: Optional[dict],
    unrenounced_holds: int = 0,
    bios: Optional[dict] = None,
) -> Optional[CheckResult]:
    """§ 3.1–§ 3.6: the declared `signing_method` must actually be available.

    Before this gate, `signing_method` was pure self-declaration — nothing
    compared it against real cap room or the remaining exception balance, so a
    `cap_space` signing by a team tens of millions over the cap passed clean.
    That mattered beyond the one bad record: `_apply_sign` stamps
    `mle_type = "room"` off any cap-space signing, so one wrong declaration
    silently downgraded the team's exception for every later signing that
    season (OKC declared Embiid's 2026-07-20 re-signing as cap space while
    ~$220M over the cap; Hachimura was then charged $11,000,000 against the
    $9,366,000 Room Exception instead of the $15,044,000 NTMLE).

    `cap_space` is measured against the **with-holds** Team Salary — an
    unrenounced hold occupies room until cleared (§ 3.10) — while the § 3.3
    apron test uses the ex-holds figure, matching `_check_bae_eligibility`.
    `bird_rights`, `minimum` and `sign_and_trade` are out of scope here: Bird
    Rights carry no amount ceiling of their own, and the other two have
    dedicated checks. For `bae` only the amount is checked here (§ 1.1); who
    may use it is `_check_bae_eligibility`.

    `bios` (optional) gates a further § 3.2 check: the Room Exception is
    unavailable unless Team Salary was more than the full NTMLE amount below
    the Cap as of the league year's start (unlike NTMLE/TMLE's § 1.5/§ 1.6
    apron bars, which stay live all season and are checked below regardless
    of `bios` — see `_check_exception_absorption` for why those two are
    deliberately not locked the same way). Only the real validation path
    (`_validate_sign`) passes `bios`; callers that construct scalars directly
    (this module's own test suite) skip that gate entirely, exactly as before
    it existed.
    """
    if method not in ("cap_space", "mle", "ntmle", "tmle", "room_exception", "bae"):
        return None

    cl = cap_levels.get(season, {})
    check_name = f"signing_method_{team.lower()}"
    if method == "bae":
        bae = cl.get("bae_amount")
        if bae is not None and new_sal > bae:
            return CheckResult(
                check=check_name, passed=False, level="error",
                message=(f"{team} cannot sign for ${new_sal:,} using the Bi-Annual Exception — "
                         f"it is worth ${bae:,} in {season} (§ 3.5)."),
            )
        return None
    ts = get_season_state(team_state or {}, team, season)

    if method == "cap_space":
        cap = cl.get("cap")
        if cap is None:
            return None
        room = cap - team_salary_before
        if new_sal > room:
            message = (
                f"{team} cannot sign for ${new_sal:,} with cap space — Team Salary of "
                f"${team_salary_before:,} (cap holds included) leaves "
                f"{'$' + format(room, ',') if room > 0 else 'no'} room under the "
                f"${cap:,} Salary Cap. Use Bird Rights or an exception (§ 3.1)."
            )
            # Don't just say "no room" when unentered renounces are the likely
            # cause — a hold occupies room only until it's cleared (§ 3.10), and
            # clearing enough of these would fund the signing outright.
            if unrenounced_holds > 0:
                would_clear = " — enough on its own to fund this signing" if \
                    room + unrenounced_holds >= new_sal else ""
                message += (
                    f" Note: {team} still carries ${unrenounced_holds:,} in unrenounced "
                    f"free-agent holds{would_clear}. If those free agents have already been "
                    f"renounced, enter the renounce transactions first (§ 3.10)."
                )
            return CheckResult(check=check_name, passed=False, level="error", message=message)
        return None

    # Exception-funded. A generic "mle" resolves against whatever bucket the
    # team is already locked into this season, exactly as _apply_sign does —
    # so validation and application can't disagree about which one was used.
    bucket = _resolve_mle_bucket(method, ts, team_salary_before, team_salary_ex_holds_before, cl)
    if bucket is None:
        return None
    resolved, amount_key, label = bucket

    if (locked := _room_lock_problem(team, resolved, ts)):
        return CheckResult(check=check_name, passed=False, level="error", message=locked)

    # § 3.3: the NTMLE is unavailable at or above the First Apron.
    if resolved == "ntmle":
        apron1 = cl.get("apron1")
        if apron1 is not None and team_salary_ex_holds_before >= apron1:
            return CheckResult(
                check=check_name, passed=False, level="error",
                message=(
                    f"{team} may not use the Non-Taxpayer MLE — Team Salary "
                    f"(${team_salary_ex_holds_before:,}) is at/above the First Apron "
                    f"(${apron1:,}). The Taxpayer MLE applies instead (§ 3.3)."
                ),
            )

    # § 3.2: the Room Exception zone is locked once assigned, but a team that
    # hasn't used any exception yet this season (`mle_type` unset) still has
    # to actually clear the July-1 line before it counts as assigned.
    if resolved == "room_exception" and ts.get("mle_type") not in ("room", "room_exception") and bios is not None:
        eligible = _room_exception_july1_eligible(team, season, bios, cap_levels)
        if eligible is False:
            room_ceiling = (cl.get("cap") or 0) - (cl.get("ntmle_amount") or 0)
            return CheckResult(
                check=check_name, passed=False, level="error",
                message=(
                    f"{team} may not use the Room Exception — Team Salary was not more than "
                    f"the full NTMLE amount below the Cap (${room_ceiling:,}) as of the start "
                    f"of the league year (§ 3.2)."
                ),
            )

    amount = cl.get(amount_key)
    if amount is None:
        return None
    remaining = amount - (ts.get("mle_used") or 0)
    if new_sal > remaining:
        return CheckResult(
            check=check_name, passed=False, level="error",
            message=(
                f"{team} cannot sign for ${new_sal:,} using the {label} — only "
                f"${remaining:,} of the ${amount:,} {label} remains this season (§ 3.2)."
            ),
        )
    return None


def _check_tpe_absorption(
    team: str,
    incoming: int,
    outgoing: int,
    tpe_id: str,
    trade_exceptions: dict,
    season: str,
    trade_date: str | None = None,
) -> CheckResult:
    """Trade Exception (TPE) absorption (§ 4.1a): a team may use a banked TPE
    to acquire a player at or below its remaining balance, without sending
    matching salary back. Cannot be combined with outgoing salary in the same
    acquisition (checked here) or with another exception (checked by the
    caller, which picks this path or the MLE path, never both). Expiry is
    judged on the trade's own date, so one entered late still uses a TPE that
    was good on the day."""
    check_name = f"salary_matching_{team.lower()}"
    record = next((e for e in trade_exceptions.get(team, []) if e.get("id") == tpe_id), None)
    if record is None:
        return CheckResult(
            check=check_name, passed=False, level="error",
            message=f"{team}: no Trade Exception with id {tpe_id!r} on file.",
        )
    if record.get("expires_date", "") < (trade_date or league_today_str()):
        return CheckResult(
            check=check_name, passed=False, level="error",
            message=(f"{team}: Trade Exception {tpe_id} expired {record['expires_date']} "
                      f"(banked {record['acquired_date']}) — cannot be used (§ 4.1a)."),
        )
    if outgoing > 0:
        return CheckResult(
            check=check_name, passed=False, level="error",
            message=(f"{team}: a Trade Exception cannot be combined with outgoing salary in the "
                      f"same acquisition (§ 4.1a) — this leg sends ${outgoing:,} in outgoing salary."),
        )
    remaining = record.get("remaining", 0)
    if incoming > remaining:
        over = incoming - remaining
        return CheckResult(
            check=check_name, passed=False, level="error",
            message=(f"{team}: Trade Exception {tpe_id} absorption failed — incoming salary "
                      f"${incoming:,} exceeds the remaining balance of ${remaining:,} "
                      f"(${record['amount']:,} original, expires {record['expires_date']}) by ${over:,}."),
        )
    return CheckResult(
        check=check_name, passed=True,
        message=(f"{team}: incoming salary ${incoming:,} absorbed via Trade Exception {tpe_id} "
                  f"(${remaining:,} of ${record['amount']:,} remaining before this trade, "
                  f"expires {record['expires_date']}) — no salary match required."),
    )


def _check_exception_absorption(
    team: str,
    incoming: int,
    exception_type: str,
    team_salary_before: int,
    team_salary_ex_holds_before: int,
    cl: dict,
    team_state: Optional[dict],
    season: str,
    bios: Optional[dict] = None,
) -> CheckResult:
    """A team may absorb incoming trade salary using its remaining season MLE
    balance in lieu of matching outgoing salary — incoming salary must not
    exceed the exception's remaining amount (outgoing is not a factor). Same
    apron-eligibility restrictions as free-agent signings apply (§ 1.5/§ 1.6,
    § 3.2-§ 3.4): NTMLE unavailable at/above the First Apron, TMLE unavailable
    at/above the Second Apron, Room Exception only below Cap - full NTMLE.

    NTMLE/TMLE eligibility (apron-level checks) use `team_salary_ex_holds_before`
    — pure free-agent cap holds (UFA/RFA) don't count toward apron level. Room
    Exception eligibility is Cap-based, not apron-based, so it still uses the
    full `team_salary_before` (with holds).

    `bios` (optional): when the Room Exception has no recorded assignment yet,
    lets the fallback use a real reconstructed July-1 Team Salary instead of
    the live current figure. Only the real validation path (`_validate_trade`)
    passes it; this module's own test suite constructs scalars directly and
    exercises the live-figure fallback exactly as before `bios` existed.
    """
    check_name = f"salary_matching_{team.lower()}"
    if exception_type == "bae":
        return _check_bae_absorption(team, incoming, team_salary_ex_holds_before, cl, team_state, season)
    label = _MLE_EXCEPTION_LABELS.get(exception_type)
    if label is None:
        return CheckResult(
            check=check_name, passed=False, level="error",
            message=f"{team}: unknown exception type {exception_type!r}.",
        )

    if (locked := _room_lock_problem(team, exception_type,
                                     get_season_state(team_state or {}, team, season))):
        return CheckResult(check=check_name, passed=False, level="error", message=locked)

    apron1 = cl.get("apron1")
    apron2 = cl.get("apron2")
    cap = cl.get("cap")
    ntmle_amount = cl.get("ntmle_amount", 0) or 0

    if exception_type == "ntmle":
        eligible = apron1 is not None and team_salary_ex_holds_before < apron1
        threshold_msg = f"the First Apron (${apron1:,}) — § 1.5" if apron1 is not None else "the First Apron"
        salary_shown = team_salary_ex_holds_before
    elif exception_type == "tmle":
        eligible = apron2 is not None and team_salary_ex_holds_before < apron2
        threshold_msg = f"the Second Apron (${apron2:,}) — § 1.6, § 3.4" if apron2 is not None else "the Second Apron"
        salary_shown = team_salary_ex_holds_before
    else:  # room_exception
        # § 3.2: unlike the NTMLE/TMLE — whose § 1.5/§ 1.6 apron bars are
        # *standing restrictions*, live at the moment of every transaction —
        # the Room Exception assignment is locked on July 1: "A team assigned
        # the Room Exception cannot move out of it during that year, even if
        # they later exceed the cap." So a team that holds it keeps it all
        # year, and re-testing current Team Salary here was wrong. The locked
        # assignment is what team_state's mle_type records.
        # "room" is the canonical short form, but accept the long key too so a
        # record written before that was normalized still reads correctly.
        assigned = get_season_state(team_state or {}, team, season).get("mle_type")
        room_ceiling = (cap - ntmle_amount) if cap is not None else None
        if assigned in ("room", "room_exception"):
            eligible = True
        else:
            # No assignment on record. Prefer a real reconstructed July-1
            # figure when bios is available (the production path); otherwise
            # fall back to the live-salary approximation this used before
            # reconstruction existed.
            # `cl` here is already season-indexed (this function's param, not
            # the full cap-levels dict); _room_exception_july1_eligible does
            # its own `cap_levels.get(season, {})`, so wrap it back into a
            # single-season dict rather than double-indexing into {}.
            july1 = _room_exception_july1_eligible(team, season, bios, {season: cl}) if bios is not None else None
            if july1 is not None:
                eligible = july1
            else:
                eligible = room_ceiling is not None and team_salary_before < room_ceiling
        threshold_msg = (f"the Cap minus the full NTMLE amount (${room_ceiling:,}) as of July 1, and "
                          f"holds no recorded Room Exception assignment — § 3.2"
                          if room_ceiling is not None else "the Room Exception eligibility line")
        salary_shown = team_salary_before

    if not eligible:
        return CheckResult(
            check=check_name, passed=False, level="error",
            message=(f"{team} is not eligible for the {label} — Team Salary (${salary_shown:,}) "
                      f"is at/above {threshold_msg}."),
        )

    ts = get_season_state(team_state or {}, team, season)
    amount_key = {"ntmle": "ntmle_amount", "tmle": "tmle_amount", "room_exception": "room_amount"}[exception_type]
    total = cl.get(amount_key, 0) or 0
    used = ts.get("mle_used", 0) or 0
    remaining = max(0, total - used)

    if incoming > remaining:
        over = incoming - remaining
        return CheckResult(
            check=check_name, passed=False, level="error",
            message=(f"{team}: {label} absorption failed — incoming salary ${incoming:,} exceeds the "
                      f"remaining {label} balance of ${remaining:,} (${total:,} total, ${used:,} used this "
                      f"season) by ${over:,}."),
        )

    return CheckResult(
        check=check_name, passed=True,
        message=(f"{team}: incoming salary ${incoming:,} absorbed via the {label} (${remaining:,} of "
                  f"${total:,} remaining before this trade) — no salary match required."),
    )


def _signee_existing_hold(team: str, player: str, bios: dict, season: str) -> tuple[int, bool]:
    """The signee's own cap hold already on `team`'s books, as
    ``(amount, is_fa_hold)``.

    If the signee already sits on this team's own roster as a cap hold (e.g. a
    Bird-rights re-signing), that hold's figure is still counted in the team's
    ex-holds salary unless it's a pure UFA/RFA hold (already excluded) — so
    callers back it out to avoid double-counting hold + new contract (rulebook
    § 3.10: the hold is replaced, not stacked, by the signed contract's Year 1
    figure). An unsigned first-round pick's § 7.1 hold behaves like a UFA/RFA
    one here: it is in Team Salary, not in the ex-holds figure, and signing him
    replaces it.

    Shared by `_validate_sign`, `_validate_offer_sheet` and the simulator's
    fact sheet so all three back out the same figure.
    """
    roster_path = DATA_DIR / f"{team.lower()}-roster.csv"
    if not roster_path.exists():
        return 0, False
    _, roster_rows = read_csv(roster_path)
    if not any(r.get("SLUG", "").strip() == player for r in roster_rows):
        return 0, False
    bio = bios.get(player, {})
    pick_hold = _draft_rights_hold(bio, season)
    if pick_hold:
        return pick_hold, True
    return (
        _parse_dollar((bio.get("salaries") or {}).get(season, "")),
        (bio.get("cap_holds") or {}).get(season) in _FA_HOLD_TYPES,
    )


def _apron_salary_now(team: str, bios: dict, season: str, cap_levels: dict) -> int:
    """What a trade's apron tests ask of a team's books as they stand: Team
    Salary without free-agent holds, plus the § 2.1a charge it carries today
    ("exactly as a real player contract would"). A signing has its own figure,
    `SigningBooks.funding_base_ex_holds`, since it fills one of those slots."""
    _, charge = _real_empty_roster_charge(_count_standard_roster(team, bios=bios), season, cap_levels)
    return _compute_team_salary_ex_holds(team, bios, season) + charge


def _signing_books(team: str, player: str, salaries: Optional[dict],
                   bios: dict, season: str, cap_levels: dict, *,
                   two_way: bool = False) -> SigningBooks:
    """The one place a signing's salary projection is computed.

    `_validate_sign`, `_validate_offer_sheet`, `_validate_offer_sheet_decision`
    and `_signing_fact_sheet` all read their figures from here. Each used to
    carry its own copy of these lines, and the fact sheet has to agree with the
    validators exactly (it shows the room the validator credits), so a fix made
    in one copy and not the others would put the simulator and the office at
    odds. Change the math here, never at a caller.

    The signee's own hold is backed out of the projection unless it's a UFA/RFA
    hold, which ex-holds salary never contained — the contract replaces the
    hold rather than stacking on it (§ 3.10).

    § 2.1a: a team below 12 standard players carries the rookie minimum for
    each empty slot, as guaranteed salary in every comparison ("exactly as a
    real player contract would") — cap room included. It is priced on the
    count *after* the signing, since the slot this signing fills stops
    costing anything. The salary helpers leave it out on purpose (see
    `_compute_team_salary`), so it is added here and only here. The signee is
    excluded before adding him back, because a team's own free agent already
    sits on the roster CSV and re-signing him reuses his slot."""
    current = _compute_team_salary(team, bios, season)
    current_ex_holds = _compute_team_salary_ex_holds(team, bios, season)
    existing_hold, is_fa_hold = _signee_existing_hold(team, player, bios, season)
    new_sal = _parse_dollar((salaries or {}).get(season, ""))
    standard_after = (_count_standard_roster(team, excluding=player, bios=bios)
                      + (0 if two_way else 1))
    _, erc_after = _real_empty_roster_charge(standard_after, season, cap_levels)
    return SigningBooks(
        current=current,
        current_ex_holds=current_ex_holds,
        existing_hold=existing_hold,
        is_fa_hold=is_fa_hold,
        new_sal=new_sal,
        # Both salary figures include dead cap, so the difference is exactly
        # the holds: UFA/RFA, unsigned first-round picks and offer sheets.
        other_holds=(current - current_ex_holds) - (existing_hold if is_fa_hold else 0),
        standard_after=standard_after,
        erc_after=erc_after,
        funding_base=current - existing_hold + erc_after,
        funding_base_ex_holds=current_ex_holds + erc_after,
        projected_ex_holds=(current_ex_holds - (0 if is_fa_hold else existing_hold)
                            + new_sal + erc_after),
    )


def _validation_ctx() -> dict:
    """The read-only context every `/api/validate/*` endpoint hands its
    validator. Identical in shape to what the submit path builds, so the
    simulator judges against exactly the same live data — but nothing here
    opens a write path or takes the API lock."""
    return {
        "bios":       load_player_bios(),
        "team_state": load_team_state(),
        "cap_levels": json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {},
        "cur_season": _current_league_year(),
        "txn_date":   league_today_str(),
        "trade_exceptions": load_trade_exceptions(),
    }
