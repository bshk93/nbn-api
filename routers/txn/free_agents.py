"""Free-agent holds and qualifying offers: renounce, rescind, the hold and QO
sweeps, accepting a QO (§ 3.1, § 3.10)."""
import json
import logging
import secrets
from datetime import datetime, timezone
from typing import Optional

from fastapi import HTTPException

from .. import fo_hooks, inbox, season_calendar
from ..constants import (
    CAP_LEVELS_FILE, DATA_DIR, FA_STATE_FILE, ROSTER_CHARGE_MIN, ROSTER_MIN, TRANSACTIONS_FILE,
    VALID_TEAMS, _txn_lock,
)
from ..discord_notify import _player_name, notify_transaction
from ..league_time import league_today_str
from ..players import (
    _build_team_map, _display_name, _scrub_trading_block, load_player_bios, save_player_bios,
)
from ..roster_move_notify import announce as announce_roster_move
from ..storage import (
    _current_league_year, _league_rollovers, _load_json, _parse_dollar, _save_json, _season_for_date,
    _season_shift, _season_start, _season_start_date, log_write, read_csv, write_csv,
)
from .caps import (
    _compute_team_salary, _compute_team_salary_ex_holds, _count_standard_roster, _draft_rights_hold,
    _open_offer_sheets, _standard_count_after_departure,
)
from .ledger import _append_transaction, _load_transactions
from .models import (
    AcceptQualifyingOfferDetails, CheckResult, QualifyingOfferDetails, RenounceDetails,
    RescindRenounceDetails, SignDetails,
)
from .releases import _RENOUNCE_SNAPSHOT_FIELDS
from .rules import (
    _ROSTER_EXEMPT_TYPES, _finishes_rookie_scale, _qo_amount, _qo_contract, _qo_record, _qo_status,
    _qo_target_season, _qo_years_exp, _rookie_min_salary, _season_after,
)
from .signing import _apply_sign
from .tenure import _bird_tenure, _preview_fa_hold

# Same logger name as before the move, so log filters keep matching.
logger = logging.getLogger("routers.transactions")


def _renounce_eligibility(player: str, bios: dict, cur_season: str, txn_date: str) -> dict:
    """Whether `player` is a renounceable free-agent hold — or unsigned draft
    rights (§ 7.1) — as ``{ok, team, cutoff, hold_type, reason}``.

    The single § 3.10 eligibility test, shared by `_apply_renounce` (which
    hard-fails on it), `_validate_renounce` (which reports it as a check) and
    the fact sheet. Keeping one copy is what stops the simulator or the roster
    page from offering a renounce the apply path would then reject — the same
    reason the signing validators share `_signee_existing_hold`.

    `cutoff` is the earliest UFA/RFA hold season: everything from there on is
    hold bookkeeping rather than real pay, so it's what the apply path trims to.
    For unsigned draft rights (nothing stored on the bio, `hold_type` "DRAFT_RIGHTS")
    it's just `next_season` — the trim is a no-op since there's nothing to trim.
    """
    out = {"ok": False, "team": None, "cutoff": None, "hold_type": None, "reason": ""}
    if player not in bios:
        out["reason"] = f"Unknown player slug: {player!r}"
        return out

    team = _build_team_map().get(player)
    if not team:
        out["reason"] = f"Player {player!r} is not on any roster"
        return out
    out["team"] = team

    next_season = _season_after(cur_season)
    bio = bios[player]
    holds = (bio.get("cap_holds") or {})

    # Unsigned draft rights (§ 7.1's "retaining unsigned draft rights") have no
    # salary and no cap_holds entry, since the player has never signed a
    # contract. A first-rounder's § 7.1 hold is worked out from the rookie scale
    # (`_draft_rights_hold`), so it goes when he leaves the roster. The rights themselves are what's given up, so
    # they're renounceable on that basis alone rather than needing a UFA/RFA
    # hold to point at.
    if bio.get("type") == "draft-rights":
        out.update(ok=True, cutoff=next_season, hold_type="DRAFT_RIGHTS")
        return out

    # Must be a clean free-agent hold for the current FA period: the player's
    # earliest cap hold is a UFA/RFA for the upcoming season (their contract has
    # lapsed). Players under contract, or with an unresolved option, are excluded.
    fa_years = sorted(y for y, t in holds.items() if t in ("UFA", "RFA"))
    earliest_hold = min(holds) if holds else None
    if not fa_years or earliest_hold not in fa_years or fa_years[0] > next_season:
        out["reason"] = (
            f"Player {player!r} is not a free-agent hold for {next_season}. "
            "Renounce only applies to UFA/RFA holds — decline any option, or "
            "use Release to waive a player under contract."
        )
        return out

    # A hold for next season means the contract still runs through this one.
    # That player is only a free agent once this season's games are over;
    # before that he is under contract and leaves by release (§ 5.1), with
    # dead cap. Unknown season end (no schedule yet) counts as not over.
    if fa_years[0] == next_season:
        bounds = season_calendar.regular_season_bounds(cur_season)
        if not bounds or txn_date <= bounds[1]:
            out["reason"] = (
                f"Player {player!r} is under contract for {cur_season}. Renounce "
                f"applies once that season ends; use Release to waive a player "
                f"under contract (§ 3.10, § 5.1)."
            )
            return out

    out.update(ok=True, cutoff=fa_years[0], hold_type=holds[fa_years[0]])
    return out


def _apply_renounce(details: RenounceDetails, txn_date: str, info: dict) -> tuple[str, dict]:
    """Renounce a free-agent hold: remove the player from the roster and clear the
    cap hold, turning them into an unsigned free agent. Unlike a release, no dead cap
    is created — a renounced free agent is owed nothing. Earnings history is preserved.

    Returns ``(team, snapshot)`` — the player's former team, and the pre-renounce
    values of every field this trims. The snapshot is stored on the transaction so
    `rescind_renounce` can put the player back exactly as they were; a renounce
    otherwise destroys contract state with nothing to reconstruct it from.
    """
    bios = load_player_bios()
    elig = _renounce_eligibility(details.player, bios, _season_for_date(txn_date), txn_date)
    if not elig["ok"]:
        raise HTTPException(status_code=422, detail=elig["reason"])
    team = elig["team"]

    cur_season = _season_for_date(txn_date)
    next_season = _season_after(cur_season)
    bio = bios[details.player]
    holds = bio.get("cap_holds") or {}
    snapshot = {f: json.loads(json.dumps(bio.get(f))) for f in _RENOUNCE_SNAPSHOT_FIELDS if f in bio}

    # Preserve earnings; drop the hold salary and the renounced cap hold(s).
    # The `salaries` entry for the hold season itself (and any season after) is
    # never real pay — it's just the cap-hold number — so the cutoff is the
    # earliest FA hold, not cur_season (which would wrongly keep a hold-season
    # entry that happens to equal the current in-progress season).
    cutoff = elig["cutoff"]
    keep = lambda s: s < cutoff
    bio["salaries"] = {k: v for k, v in bio.get("salaries", {}).items() if keep(k)}
    bio["guaranteed"] = {k: v for k, v in bio.get("guaranteed", {}).items() if keep(k)}
    bio["guarantee_dates"] = {k: v for k, v in bio.get("guarantee_dates", {}).items() if keep(k)}
    bio["guarantee_schedule"] = {k: v for k, v in bio.get("guarantee_schedule", {}).items() if keep(k)}
    bio["cap_holds"] = {y: t for y, t in holds.items() if y > next_season}
    bio["type"] = ""
    bio.pop("stash", None)
    save_player_bios(bios)

    # Remove from roster CSV
    path = DATA_DIR / f"{team.lower()}-roster.csv"
    headers, rows = read_csv(path)
    rows = [r for r in rows if r.get("SLUG", "").strip() != details.player]
    write_csv(path, headers, rows)

    _scrub_trading_block({team: {details.player}}, bios)
    log_write(info, f"TXN renounce — {details.player} from {team}")
    return team, snapshot


# Transactions that change the contract of the one player they name.
_CONTRACT_CHANGE_TYPES = {
    "sign", "sign_pick", "pick", "convert_twoway", "extension", "accept_qo", "release",
    "renounce", "waiver_clear", "offer_sheet", "offer_sheet_decision", "void_player", "stash",
}


def _later_contract_change(src: dict, player: str, txns: list[dict]) -> dict | None:
    """The first transaction logged after `src` that changed `player`'s contract
    or moved him, or None. The ledger is append-only, so its order is the order
    things were applied in, whatever date each one carries."""
    start = next(i for i, t in enumerate(txns) if t.get("id") == src.get("id")) + 1
    for t in txns[start:]:
        d = t.get("details") or {}
        if t.get("type") in _CONTRACT_CHANGE_TYPES and d.get("player") == player:
            return t
        if t.get("type") == "trade" and any(
                a.get("slug") == player
                for x in d.get("transfers") or [] for a in x.get("assets") or []):
            return t
    return None


def _apply_rescind_renounce(details: "RescindRenounceDetails", txn_date: str, info: dict) -> tuple[str, str]:
    """Restore a renounced free agent to the team that renounced them, from the
    snapshot the renounce recorded. Returns ``(team, player)``.

    Two distinct uses, one mechanism:
      * § 3.10 rescission — a team renounced holds to fund an RFA offer sheet and
        the retaining team matched, so the space was never actually spent.
      * Administrative undo of a mistaken renounce (the case owner self-serve
        makes reachable).

    The § 3.10 (a)/(b) cap restrictions are enforced in `_validate_rescind_renounce`
    rather than here, so a genuine correction can still be forced through by the
    office when the restriction isn't the point.
    """
    txns = _load_transactions()
    src = next((t for t in txns if t.get("id") == details.txn_id), None)
    if src is None:
        raise HTTPException(status_code=422, detail=f"No transaction with id {details.txn_id!r}")
    if src.get("type") != "renounce":
        raise HTTPException(
            status_code=422,
            detail=f"Transaction {details.txn_id!r} is a {src.get('type')!r}, not a renounce",
        )
    snapshot = (src.get("details") or {}).get("_snapshot")
    if not snapshot:
        raise HTTPException(
            status_code=422,
            detail=(f"Renounce {details.txn_id!r} predates snapshotting and can't be rescinded "
                    "automatically — restore the bio by hand."),
        )
    if (src.get("details") or {}).get("_rescinded"):
        raise HTTPException(
            status_code=422,
            detail=f"Renounce {details.txn_id!r} has already been rescinded.",
        )

    player = src["details"]["player"]
    team = (src["details"].get("team") or "").upper()
    if team not in VALID_TEAMS:
        raise HTTPException(status_code=422, detail=f"Renounce {details.txn_id!r} has no usable team")

    bios = load_player_bios()
    if player not in bios:
        raise HTTPException(status_code=422, detail=f"Unknown player slug: {player!r}")

    # Restoring a player who has since signed somewhere would duplicate them onto
    # two rosters and overwrite a real contract with a stale hold.
    current_team = _build_team_map().get(player)
    if current_team:
        raise HTTPException(
            status_code=422,
            detail=(f"{player!r} is already on {current_team}'s roster — a renounce can only be "
                    "rescinded while the player is still unsigned."),
        )
    # Unsigned now isn't enough: he may have signed elsewhere and been released
    # since, and the snapshot would overwrite what that contract left behind.
    later = _later_contract_change(src, player, txns)
    if later:
        raise HTTPException(
            status_code=422,
            detail=(f"{player!r} has had a {later['type']} since this renounce ({later.get('date')}), "
                    "so it can't be rescinded."),
        )

    bio = bios[player]
    for field in _RENOUNCE_SNAPSHOT_FIELDS:
        if field in snapshot:
            bio[field] = json.loads(json.dumps(snapshot[field]))
        else:
            bio.pop(field, None)
    save_player_bios(bios)

    path = DATA_DIR / f"{team.lower()}-roster.csv"
    headers, rows = read_csv(path)
    if not any(r.get("SLUG", "").strip() == player for r in rows):
        rows.append({h: (player if h == "SLUG" else "") for h in headers})
        write_csv(path, headers, rows)

    # Mark the source renounce as spent, so it can't be rescinded twice (the
    # second restore would re-add a roster row and overwrite whatever contract
    # state the player has picked up since). The transactions page reads this
    # to drop the undo button.
    src["details"]["_rescinded"] = True
    _save_json(TRANSACTIONS_FILE, txns)

    log_write(info, f"TXN rescind_renounce — {player} restored to {team} (undoes {details.txn_id})")
    return team, player


# ── § 3.1 qualifying offers ───────────────────────────────────────────────────
#
# A contract's trailing `RFA` tag only says the player *can* be made a
# restricted free agent. Whether he is one is the team's decision, recorded in
# bio["qualifying_offers"][season] (season = the hold season):
#
#   {"status": "extended" | "withdrawn" | "accepted" | "lapsed" | "superseded",
#    "amount": int | None, "two_way": bool, "date": "YYYY-MM-DD",
#    "txn_id": str | None, "base_hold": int (only if the QO raised the hold)}
#
# A tag with no decision is "pending" until the hold season's league year
# begins — July 1, the deadline — and "lapsed" from then on, whether or not the
# daily sweep has written that down yet. Reads derive it, so nothing depends
# on the sweep having run. docs/qualifying-offers.md.


def _qo_round_opened(slug: str, season: str) -> Optional[str]:
    """When the player's PDC round opened in `season`'s free agency, or None.
    A QO can be withdrawn only until then (§ 3.1), so the ballot never loses
    its QO line mid-vote. An entry from an earlier year's free agency doesn't
    count; one with no timestamp at all does, since it can't be ruled out."""
    entry = ((_load_json(FA_STATE_FILE, {}) or {}).get("players") or {}).get(slug) or {}
    if not entry.get("round_id"):
        return None
    opened = entry.get("opened_at") or (entry.get("ffa") or {}).get("started_at")
    if not opened:
        return "an unknown date"
    start = _season_start_date(season, _league_rollovers())
    when = datetime.fromisoformat(opened).replace(tzinfo=None)
    return opened[:10] if when >= start else None


def sweep_lapsed_qualifying_offers(as_of: Optional[str] = None) -> list[str]:
    """Write down the QOs that lapsed at the July 1 deadline: every player still
    tagged RFA for the current league year with no decision becomes a UFA.

    Reads already treat these players as UFAs (`_qo_status`), so this only
    brings the stored tag into line for everything that displays it. Run daily
    by `snapshot_cap_history.py`. Returns the slugs it changed."""
    season = as_of or _current_league_year()
    today = league_today_str()
    with _txn_lock:
        bios = load_player_bios()
        lapsed = []
        for slug, bio in bios.items():
            if _qo_status(bio, season, season) != "lapsed" or _qo_record(bio, season):
                continue
            bio.setdefault("qualifying_offers", {})[season] = {
                "status": "lapsed", "amount": None, "two_way": bio.get("type") == "two-way",
                "date": today, "txn_id": None,
            }
            bio["cap_holds"][season] = "UFA"
            lapsed.append(slug)
        if lapsed:
            save_player_bios(bios)
    return lapsed


def _lapsed_fa_holds(bios: dict, season: str) -> list[dict]:
    """Players still on a roster as a UFA/RFA hold for `season` itself — the
    free agents a team kept through free agency without re-signing or
    renouncing. Skips one with an open offer sheet: that RFA is still being
    decided (§ 3.15). Same test as `cap_history._roster_counts`' `fa_holds`.

    Also skips a player whose opening-night renounce this season was rescinded:
    the office restored the hold on purpose (2026-10-20, Jaden Hardy, so MIL
    could re-sign him on Bird rights), and the next hourly run would otherwise
    renounce him again."""
    open_offers = {o.get("player") for o in _open_offer_sheets()}
    rescinded = {(t.get("details") or {}).get("player") for t in _load_transactions()
                 if t.get("type") == "renounce"
                 and (t.get("details") or {}).get("_source") == "auto_opening_night"
                 and (t.get("details") or {}).get("_rescinded")
                 and _season_for_date(t.get("date", "")) == season}
    out = []
    for slug, team in _build_team_map().items():
        bio = bios.get(slug) or {}
        if bio.get("type", "") in _ROSTER_EXEMPT_TYPES or slug in open_offers or slug in rescinded:
            continue
        hold = (bio.get("cap_holds") or {}).get(season)
        if hold in ("UFA", "RFA"):
            out.append({"slug": slug, "team": team, "hold": hold})
    return sorted(out, key=lambda h: (h["team"], h["slug"]))


def sweep_fa_holds(today: Optional[str] = None) -> dict:
    """§ 3.10: a free-agent hold still on a roster at opening night is
    renounced automatically (league office, 2026-10-20). A hold reserves a
    spot during free agency; once the season starts it only blocks a roster
    spot. Run hourly by `sweep_fa_holds.py`, so it fires within the hour after
    midnight league time on opening night, and catches up after downtime.

    Each one is an ordinary renounce, announced like an owner's own: ledger
    (with the snapshot `rescind_renounce` restores from), the transactions
    embed relayed to #roster-log, #fa-news, and the team's inbox."""
    today = today or league_today_str()
    season = _season_for_date(today)
    opening = season_calendar.opening_night(season)
    done = {"renounced": []}
    if not opening or today < opening:
        return done
    info = {"name": "system"}
    txns = []
    with _txn_lock:
        for h in _lapsed_fa_holds(load_player_bios(), season):
            details = RenounceDetails(player=h["slug"])
            try:
                team, snapshot = _apply_renounce(details, today, info)
            except HTTPException as e:
                logger.warning("sweep_fa_holds: %s not renounced: %s", h["slug"], e.detail)
                continue
            txn = {
                "id": secrets.token_hex(8),
                "type": "renounce",
                "date": today,
                "created_by": "system",
                "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "description": (f"Renounced automatically: {h['hold']} hold still unsigned at "
                                f"opening night ({opening}) (§ 3.10)"),
                "details": {"player": h["slug"], "team": team, "_snapshot": snapshot,
                            "_source": "auto_opening_night"},
            }
            _append_transaction(txn)
            txns.append(txn)
    bios = load_player_bios()
    for txn in txns:
        d = txn["details"]
        notify_transaction(txn, relay_to_roster_log=True)
        announce_roster_move(txn)
        inbox.notify_team(d["team"], f"{_player_name(d['player'], bios)} was still a free-agent hold "
                                     f"on opening night, so he was renounced. He's now an unsigned "
                                     f"free agent (§ 3.10).", link=f"/teams/{d['team']}/")
        fo_hooks.fa_hold_renounced(d["team"], d["player"])
        done["renounced"].append((d["team"], d["player"]))
    return done


def _validate_renounce(details: RenounceDetails, ctx: dict) -> list[CheckResult]:
    """§ 3.10 renounce checks.

    Only one is an error — the eligibility test, shared verbatim with
    `_apply_renounce` via `_renounce_eligibility`. The roster-count consequences
    are warnings on purpose: neither § 2.1 nor § 2.1a forbids renouncing your way
    below the minimum, they just charge you for it, so blocking would invent a
    rule. Surfacing them still matters because the strike and the Empty Roster
    Charge both land on the team days later, well after the click.
    """
    checks: list[CheckResult] = []
    bios = ctx["bios"]; season = ctx["cur_season"]

    elig = _renounce_eligibility(details.player, bios, season, ctx["txn_date"])
    if not elig["ok"]:
        checks.append(CheckResult(
            check="renounce_eligible", passed=False, level="error", message=elig["reason"],
        ))
        # Everything below is measured against the team this renounce would hit.
        # Without one there's nothing to measure, and reporting cheerful passes
        # off an unevaluatable transaction is the failure mode _require_validatable
        # exists to prevent.
        return checks

    team = elig["team"]
    name = (bios.get(details.player) or {}).get("name") or details.player
    if elig["hold_type"] == "DRAFT_RIGHTS":
        checks.append(CheckResult(
            check="renounce_eligible", passed=True,
            message=f"{name} is unsigned draft rights — renounceable under § 3.10.",
        ))
    else:
        checks.append(CheckResult(
            check="renounce_eligible", passed=True,
            message=(f"{name} is a {elig['hold_type']} cap hold for {elig['cutoff']} — "
                     f"renounceable under § 3.10."),
        ))

    after = _standard_count_after_departure(team, bios.get(details.player) or {})
    if after < ROSTER_CHARGE_MIN:
        short = ROSTER_CHARGE_MIN - after
        per = _rookie_min_salary(season, ctx["cap_levels"])
        checks.append(CheckResult(
            check="roster_minimum", passed=False, level="warning",
            message=(f"This leaves {team} with {after} standard players, below the {ROSTER_CHARGE_MIN}-player "
                     f"floor — an Empty Roster Charge of ${per:,} per open slot "
                     f"(${per * short:,} total) applies immediately and counts toward hard cap "
                     f"and apron comparisons (§ 2.1a)."),
        ))
    elif after < ROSTER_MIN:
        checks.append(CheckResult(
            check="roster_minimum", passed=False, level="warning",
            message=(f"This leaves {team} with {after} standard players, below the {ROSTER_MIN}-player "
                     f"minimum. No dollar charge applies above {ROSTER_CHARGE_MIN}, but every FO member "
                     f"takes an activity strike if the shortfall lasts a week (§ 2.1)."),
        ))
    else:
        checks.append(CheckResult(
            check="roster_minimum", passed=True,
            message=f"{team} is left with {after} standard players, at or above the {ROSTER_MIN}-player minimum.",
        ))

    # Bird Rights are forfeited outright (§ 3.10) — the § 3.8 clock this player
    # had accrued with the team is gone, and re-signing them later starts over
    # at Non-QVFA. That cost is invisible on the cap sheet, so it gets said out
    # loud rather than left for the owner to remember.
    bird = _bird_tenure(details.player, team, season, bios.get(details.player) or {})
    if bird["tier"] in ("QVFA", "EQVFA"):
        # A trade_floor basis means the derived figure is a lower bound (no
        # record predates the trade), so the tenure is "at least" this long —
        # which only strengthens the case that real rights are being given up.
        span = (f"at least {bird['seasons']}" if bird["basis"] == "trade_floor" else str(bird["seasons"]))
        checks.append(CheckResult(
            check="bird_rights_forfeited", passed=False, level="warning",
            message=(f"{team} forfeits {name}'s {bird['tier']} Bird Rights "
                     f"({span} seasons of continuous service — {bird['evidence']}). "
                     f"Re-signing them afterwards would be a Non-QVFA signing needing cap space "
                     f"or an exception (§ 3.8, § 3.10)."),
        ))
    elif bird["basis"] == "unknown":
        checks.append(CheckResult(
            check="bird_rights_forfeited", passed=False, level="warning",
            message=(f"{name} has no acquisition on file, so their § 3.8 tenure can't be derived — "
                     f"unknown usually means long-tenured, not Non-QVFA. Assume Bird Rights are "
                     f"being forfeited (§ 3.10)."),
        ))
    else:
        checks.append(CheckResult(
            check="bird_rights_forfeited", passed=True,
            message=(f"{name} holds no Bird Rights with {team} to forfeit "
                     f"({bird['evidence']})."),
        ))

    return checks


def _renounce_fact_sheet(details: RenounceDetails, ctx: dict) -> dict:
    """What the renounce actually does to the team's books.

    Cap figures come from `_compute_team_salary*` — the same helpers the
    validators use — so this can't credit a team with room the validator didn't.
    """
    bios = ctx["bios"]; season = ctx["cur_season"]
    elig = _renounce_eligibility(details.player, bios, season, ctx["txn_date"])
    team = elig["team"]
    bio = bios.get(details.player) or {}

    sheet = {
        "season": season,
        "team": team,
        "player": details.player,
        "player_name": bio.get("name") or details.player,
        "eligible": elig["ok"],
        "reason": elig["reason"],
        "hold_type": elig["hold_type"],
        "hold_season": elig["cutoff"],
    }
    if not elig["ok"]:
        return sheet

    cap = (ctx["cap_levels"].get(season) or {}).get("cap")
    hold = (_draft_rights_hold(bio, season) if elig["hold_type"] == "DRAFT_RIGHTS"
            else _parse_dollar((bio.get("salaries") or {}).get(elig["cutoff"], "")))
    before = _compute_team_salary(team, bios, season)
    before_count = _count_standard_roster(team)
    bird = _bird_tenure(details.player, team, season, bio)

    sheet.update({
        "cap_levels": ctx["cap_levels"].get(season) or {},
        "hold_amount": hold,
        # Renouncing clears the hold, so team salary *including holds* drops by
        # exactly the hold figure. The ex-holds figure (what hard cap and apron
        # compare against, § 1.3) never counted it in the first place — so a
        # renounce buys cap room and moves the apron picture not at all.
        "team_salary_before": before,
        "team_salary_after": before - hold,
        "team_salary_ex_holds": _compute_team_salary_ex_holds(team, bios, season),
        "cap_room_before": (cap - before) if cap else None,
        "cap_room_after": (cap - (before - hold)) if cap else None,
        "standard_count_before": before_count,
        "standard_count_after": before_count - 1,
        "roster_min": ROSTER_MIN,
        "roster_charge_min": ROSTER_CHARGE_MIN,
        "bird_tier": bird["tier"],
        "bird_seasons": bird["seasons"],
        "bird_basis": bird["basis"],
        "bird_evidence": bird["evidence"],
    })
    return sheet


def _validate_rescind_renounce(details: RescindRenounceDetails, ctx: dict) -> list[CheckResult]:
    """§ 3.10 rescission restrictions: a team may not rescind a renouncement if
    doing so would move them from under the cap to over it, or — if already over
    — increase their cap figure further.

    Warnings rather than errors. The restrictions are written for the offer-sheet
    case, where rescinding hands back space the team only ever borrowed; an
    administrative undo of a mistaken renounce is a correction, and refusing to
    let the office restore a player because the restoration costs cap room would
    leave the books wrong in a different way. The hard structural failures (no
    such transaction, no snapshot, player already signed elsewhere) are raised by
    `_apply_rescind_renounce` and are not forceable.
    """
    checks: list[CheckResult] = []
    src = next((t for t in _load_transactions() if t.get("id") == details.txn_id), None)
    if src is None or src.get("type") != "renounce":
        # _apply_rescind_renounce hard-fails these; scoring them here would only
        # produce a verdict on a transaction that doesn't exist.
        return checks

    snap = (src.get("details") or {}).get("_snapshot") or {}
    team = (src["details"].get("team") or "").upper()
    player = src["details"].get("player") or ""
    if team not in VALID_TEAMS or not snap:
        return checks

    bios = ctx["bios"]; season = ctx["cur_season"]
    cap = (ctx["cap_levels"].get(season) or {}).get("cap")
    # The snapshot holds the fields a renounce trims; the draft slot that prices
    # a § 7.1 hold is still on the bio.
    restored = (_parse_dollar((snap.get("salaries") or {}).get(season, ""))
                or _draft_rights_hold({**(bios.get(player) or {}), "stash": None, **snap}, season))
    if not cap or not restored:
        return checks

    before = _compute_team_salary(team, bios, season)
    after = before + restored
    name = (bios.get(player) or {}).get("name") or player

    if before <= cap < after:
        checks.append(CheckResult(
            check="rescind_cap_restriction", passed=False, level="warning",
            message=(f"Restoring {name}'s ${restored:,} hold moves {team} from ${before:,} "
                     f"(under the ${cap:,} cap) to ${after:,} (over it) — § 3.10 bars rescission "
                     f"that crosses the cap."),
        ))
    elif before > cap:
        checks.append(CheckResult(
            check="rescind_cap_restriction", passed=False, level="warning",
            message=(f"{team} is already ${before - cap:,} over the ${cap:,} cap; restoring "
                     f"{name}'s ${restored:,} hold increases that further — § 3.10 bars rescission "
                     f"for a team already above the cap."),
        ))
    else:
        checks.append(CheckResult(
            check="rescind_cap_restriction", passed=True,
            message=(f"{team} stays under the ${cap:,} cap after restoring {name}'s "
                     f"${restored:,} hold (${after:,})."),
        ))
    return checks


def _qo_subject(details, bios: dict) -> tuple[Optional[dict], Optional[str], list[CheckResult]]:
    """(bio, team, failures) — the player must exist and be on a roster."""
    bio = bios.get(details.player)
    if bio is None:
        return None, None, [CheckResult(check="qo_player", passed=False,
                                        message=f"Unknown player {details.player!r}.")]
    team = _build_team_map().get(details.player)
    if not team:
        return bio, None, [CheckResult(
            check="qo_player", passed=False,
            message=f"{_display_name(bio.get('name') or details.player)} is not on any roster — "
                    f"only his own team can make him a qualifying offer.")]
    return bio, team, []


def _validate_qualifying_offer(details: QualifyingOfferDetails, ctx: dict) -> list[CheckResult]:
    """§ 3.1 qualifying offer checks, for both extending and withdrawing one."""
    bio, team, fails = _qo_subject(details, ctx["bios"])
    if fails:
        return fails
    cur = ctx["cur_season"]
    name = _display_name(bio.get("name") or details.player)
    season = details.season or _qo_target_season(bio, details.action)
    checks: list[CheckResult] = []

    if details.action == "withdraw":
        rec = _qo_record(bio, season) if season else {}
        if rec.get("status") != "extended":
            return [CheckResult(
                check="qo_withdrawable", passed=False,
                message=f"{name} has no extended qualifying offer to withdraw.")]
        if (bio.get("cap_holds") or {}).get(season) != "RFA":
            # He has signed for that season since (an extension, a re-sign):
            # withdrawing would write the old hold over a real salary.
            return [CheckResult(
                check="qo_withdrawable", passed=False,
                message=(f"{name} no longer holds a {season} RFA hold — he has signed for that "
                         f"season, so there is no qualifying offer left to withdraw."))]
        checks.append(CheckResult(
            check="qo_withdrawable", passed=True,
            message=(f"Withdrawing {name}'s {season} qualifying offer makes him a UFA. {team} "
                     f"keeps his cap hold and Bird Rights until he signs elsewhere (§ 3.1).")))
        opened = _qo_round_opened(details.player, season)
        checks.append(CheckResult(
            check="qo_withdraw_window", passed=not opened,
            message=(f"{name}'s free-agency round opened on {opened}; a qualifying offer can only "
                     f"be withdrawn before then (§ 3.1)." if opened else
                     f"{name}'s free-agency round hasn't opened, so the offer can still be withdrawn.")))
        return checks

    if not season:
        return [CheckResult(check="qo_rfa_eligible", passed=False,
                            message=f"{name} has no free-agent hold on file to attach a qualifying offer to.")]
    tag = (bio.get("cap_holds") or {}).get(season)
    if tag != "RFA":
        checks.append(CheckResult(
            check="qo_rfa_eligible", passed=False,
            message=f"{name}'s {season} hold is {tag}, not RFA-eligible — no qualifying offer applies (§ 3.1)."))
    elif _finishes_rookie_scale(bio, season):
        checks.append(CheckResult(
            check="qo_rfa_eligible", passed=True,
            message=f"{name} is finishing his first-round rookie-scale deal, so he is RFA-eligible (§ 3.1)."))
    else:
        exp = _qo_years_exp(bio, season)
        if exp is None:
            checks.append(CheckResult(
                check="qo_rfa_eligible", passed=False, level="warning",
                message=(f"{name}'s NBA experience isn't on file, so the under-4-years test can't "
                         f"be checked — confirm it by hand (§ 3.1).")))
        else:
            checks.append(CheckResult(
                check="qo_rfa_eligible", passed=exp < 4,
                message=(f"{name} will have {exp} years of experience entering {season} — "
                         + ("under 4, so he is RFA-eligible (§ 3.1)." if exp < 4 else
                            "4 or more makes him a UFA regardless of any qualifying offer (§ 3.1).")),
            ))

    final_year = _season_shift(season, -1)
    deadline = _season_start_date(season, _league_rollovers()).strftime("%Y-%m-%d")
    if cur == final_year:
        checks.append(CheckResult(
            check="qo_deadline", passed=True,
            message=f"Inside the window: a {season} qualifying offer is due by {deadline}."))
    elif _season_start(cur) >= _season_start(season):
        checks.append(CheckResult(
            check="qo_deadline", passed=False,
            message=f"The deadline for {name}'s {season} qualifying offer was {deadline} (§ 3.1)."))
    else:
        checks.append(CheckResult(
            check="qo_deadline", passed=False,
            message=(f"A {season} qualifying offer can only be extended during the final year of "
                     f"{name}'s contract, {final_year} (§ 3.1).")))

    status = _qo_record(bio, season).get("status")
    checks.append(CheckResult(
        check="qo_undecided", passed=not status,
        message=(f"{name}'s {season} qualifying offer is already {status}." if status else
                 f"No qualifying offer has been decided for {name} yet.")))

    amount = details.amount if details.amount is not None else _qo_amount(bio, season, ctx["cap_levels"])
    if amount is None:
        checks.append(CheckResult(
            check="qo_amount", passed=False, level="warning",
            message=(f"{name}'s qualifying offer can't be priced from what's on file (no "
                     f"{final_year} salary or minimum scale) — the office sets the amount.")))
    else:
        checks.append(CheckResult(
            check="qo_amount", passed=True,
            message=("A two-way qualifying offer: a one-year two-way contract, no cap figure."
                     if bio.get("type") == "two-way" else
                     f"Qualifying offer: ${amount:,} for one year (§ 3.1).")))
    return checks


def _qualifying_offer_fact_sheet(details: QualifyingOfferDetails, ctx: dict) -> dict:
    """What the QO decision does to the books. The hold only ever moves when an
    extended QO is larger than the § 3.10 hold (the RFA hold is the greater of
    the two), and a withdrawal puts it back."""
    bio = ctx["bios"].get(details.player) or {}
    season = details.season or _qo_target_season(bio, details.action)
    if not season:
        return {}
    rec = _qo_record(bio, season)
    hold = _parse_dollar((bio.get("salaries") or {}).get(season) or "")
    two_way = bio.get("type") == "two-way"
    if details.action == "withdraw":
        amount = rec.get("amount")
        after = rec["base_hold"] if rec.get("base_hold") is not None else hold
    else:
        amount = details.amount if details.amount is not None else _qo_amount(bio, season, ctx["cap_levels"])
        after = max(hold, amount) if (amount and not two_way) else hold
    return {"season": season, "amount": amount, "two_way": two_way,
            "status": _qo_status(bio, season, ctx["cur_season"]),
            "hold_before": hold, "hold_after": after,
            "deadline": _season_start_date(season, _league_rollovers()).strftime("%Y-%m-%d")}


def _validate_accept_qo(details: AcceptQualifyingOfferDetails, ctx: dict) -> list[CheckResult]:
    """§ 3.1: a player can sign his qualifying offer only while it's extended,
    in the league year it's for, and while he's still unsigned with his team."""
    bio, team, fails = _qo_subject(details, ctx["bios"])
    if fails:
        return fails
    cur = ctx["cur_season"]
    name = _display_name(bio.get("name") or details.player)
    rec = _qo_record(bio, cur)
    if rec.get("status") != "extended":
        return [CheckResult(
            check="qo_acceptable", passed=False,
            message=f"{name} has no extended {cur} qualifying offer to accept (§ 3.1).")]
    if (bio.get("cap_holds") or {}).get(cur) != "RFA":
        return [CheckResult(
            check="qo_acceptable", passed=False,
            message=f"{name} no longer holds a {cur} RFA hold with {team} — he has already signed.")]
    if rec.get("amount") is None:
        return [CheckResult(
            check="qo_acceptable", passed=False,
            message=f"{name}'s qualifying offer has no amount on file — the office has to set it first.")]
    what = ("a one-year two-way contract" if rec.get("two_way")
            else f"one year at ${rec['amount']:,}")
    checks = [CheckResult(
        check="qo_acceptable", passed=True,
        message=f"{name} signs his qualifying offer with {team}: {what}, then a UFA (§ 3.1).")]
    # The deal rolls into a UFA hold next season, priced at signing (§ 3.10).
    # A Full Bird hold needs that season's EAPS; with none on file, signing
    # 422s unless someone says which side of it the QO falls. Ask here, where
    # it can be answered, instead of failing at apply (Agbaji, 2026-10-14).
    hold = _preview_fa_hold(bio, team, _qo_contract(rec, cur), ctx.get("cap_levels") or {},
                            eaps_assumption=details.eaps_assumption, slug=details.player,
                            signing_method="qualifying_offer")
    if hold and hold.get("needs_eaps"):
        checks.append(CheckResult(
            check="qo_hold_eaps", passed=False,
            message=(f"His {hold['season']} UFA hold is Full Bird, which is 150% or 190% of "
                     f"${rec['amount']:,} depending on {hold['season']}'s EAPS, and that EAPS "
                     f"isn't set yet (§ 3.10). Say whether ${rec['amount']:,} is above or "
                     f"below it; the hold is a placeholder until the EAPS is set.")))
    return checks


def _apply_qualifying_offer(details: QualifyingOfferDetails, txn_date: str, info: dict,
                            txn_id: Optional[str] = None) -> tuple[str, str, dict]:
    """Extend or withdraw a QO. Returns ``(team, season, record)``.

    Extending records the decision and, if the QO is larger than the § 3.10
    hold, raises the hold to it (remembering the old figure). Withdrawing makes
    the player a UFA — the tag flips, the hold and Bird Rights stay — and puts
    back any hold the QO had raised."""
    bios = load_player_bios()
    bio = bios.get(details.player)
    team = _build_team_map().get(details.player)
    if bio is None or not team:
        raise HTTPException(status_code=422, detail=f"{details.player!r} is not on any roster")
    season = details.season or _qo_target_season(bio, details.action)
    if not season:
        raise HTTPException(status_code=422, detail="No hold season to attach a qualifying offer to")
    qos = bio.setdefault("qualifying_offers", {})
    salaries = bio.setdefault("salaries", {})

    if details.action == "extend":
        cap_levels = json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {}
        amount = details.amount if details.amount is not None else _qo_amount(bio, season, cap_levels)
        two_way = bio.get("type") == "two-way"
        rec = {"status": "extended", "amount": amount, "two_way": two_way,
               "date": txn_date, "txn_id": txn_id}
        hold = _parse_dollar(salaries.get(season) or "")
        if amount and not two_way and amount > hold:
            rec["base_hold"] = hold
            salaries[season] = f"${amount:,}"
        qos[season] = rec
    else:
        rec = qos.get(season) or {}
        if rec.get("status") != "extended":
            raise HTTPException(status_code=422, detail=f"No extended {season} qualifying offer to withdraw")
        if (bio.get("cap_holds") or {}).get(season) != "RFA":
            raise HTTPException(status_code=422,
                                detail=f"{details.player!r} has signed for {season} — no RFA hold left to withdraw a QO from")
        rec.update(status="withdrawn", withdrawn_date=txn_date, withdraw_txn_id=txn_id)
        if rec.get("base_hold") is not None:
            salaries[season] = f"${rec['base_hold']:,}"
        bio.setdefault("cap_holds", {})[season] = "UFA"

    save_player_bios(bios)
    log_write(info, f"TXN qualifying_offer {details.action} — {details.player} ({team}, {season})")
    return team, season, rec


def _apply_accept_qo(details: AcceptQualifyingOfferDetails, txn_date: str, info: dict,
                     txn_id: Optional[str] = None) -> tuple[str, dict]:
    """Sign the player to his qualifying offer through `_apply_sign`, so the
    contract is written exactly as any other signing is — a one-year deal
    rolling into a UFA hold — then mark the QO accepted. Returns
    ``(team, record)``."""
    bios = load_player_bios()
    bio = bios.get(details.player)
    team = _build_team_map().get(details.player)
    cur = _season_for_date(txn_date)
    rec = _qo_record(bio or {}, cur)
    if not team or rec.get("status") != "extended" or rec.get("amount") is None:
        raise HTTPException(status_code=422, detail=f"No extended {cur} qualifying offer to accept")
    _apply_sign(SignDetails(player=details.player, team=team, contract=_qo_contract(rec, cur),
                            signing_method="qualifying_offer",
                            eaps_assumption=details.eaps_assumption), txn_date, info, txn_id=txn_id)

    bios = load_player_bios()
    rec = bios[details.player]["qualifying_offers"][cur]
    rec.update(status="accepted", accepted_date=txn_date, accept_txn_id=txn_id)
    save_player_bios(bios)
    log_write(info, f"TXN accept_qo — {details.player} signs his qualifying offer with {team}")
    return team, rec
