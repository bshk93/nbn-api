import csv
import json
import logging
import os
import re
import secrets
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Literal, NamedTuple, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .constants import (
    DATA_DIR, PLAYER_BIOS_FILE, DERIVED_DIR, CAP_LEVELS_FILE, TRANSACTIONS_FILE, VALID_TEAMS, ROOM_ZONE_BASELINE_FILE,
    ROOKIE_SCALE_FILE, ATTRIBUTES_FILE, FA_STATE_FILE,
    PICKS_FILE, TRADING_BLOCK_FILE, TEAM_STATE_FILE, TRADE_EXCEPTIONS_FILE,
    _txn_lock, _deadcap_lock, _state_lock, _picks_lock, _trade_exc_lock,
    ROSTER_MAX, ROSTER_OFFSEASON_MAX, ROSTER_MIN, ROSTER_CHARGE_MIN, TWO_WAY_MAX,
    TRADE_LIMIT, TRADE_LIMIT_FROM,
)
from .storage import (
    read_csv, write_csv, _atomic_write, _load_json, _save_json, log_write, _parse_dollar, _season_start, _season_shift,
    _season_for_date, _current_league_year, _league_rollovers, _season_start_date,
)
from .auth import require_role, get_token_info, is_front_office
from .discord_notify import notify_transaction, _player_name
from .roster_move_notify import announce as announce_roster_move
from . import fo_hooks
from . import inbox
from . import odds_refresh
from . import season_calendar
from . import years_of_service
from .league_time import league_today_str, LEAGUE_TZ
from .players import load_player_bios, save_player_bios, _build_team_map, _scrub_trading_block, _display_name
from .roster_picks import (
    load_picks, save_picks, save_picks_or_undo, _all_picks_flat, _pick_year_horizon,
    load_team_state, save_team_state, get_season_state,
    DEFAULT_SEASON_STATE, _maybe_set_hard_cap, _bae_available,
    load_trade_exceptions, save_trade_exceptions,
)
from season_clock import season_shift, season_starting

# Moved to routers/txn/ (pure rules and models, nothing a test patches).
# Re-imported so routers.transactions.<name> keeps working everywhere.
from .txn.rules import (  # noqa: F401
    _option_fa_tag, _eaps_unset, _dead_cap_from_schedule, _retained_history,
    _season_after, _ROSTER_EXEMPT_TYPES, _is_standard_roster_slot, _check_signing_method_declared,
    _two_way_slot_check, TWO_WAY_MAX_YEARS, TWO_WAY_MAX_EXPERIENCE, _is_two_way_contract_entry,
    _check_two_way_terms, _roster_size_check, _rookie_min_salary, _SECOND_ROUND_SCALE_TIERS,
    _SECOND_ROUND_SCALE_TAGS, _second_round_scale_contract, _check_second_round_scale_terms, _min_salary_scale_tier,
    _contract_first_season, _contract_years_exp, _max_salary_pct, _max_salary,
    _BIRD_HOLD_PCT, _rfa_eligibility, _ROOKIE_QO_RAISE, _ROOKIE_QO_BUMP_FROM_CLASS,
    _ROOKIE_QO_BUMP, _finishes_rookie_scale, _last_contract_ns, _qo_years_exp,
    _qo_amount, _qo_record, _qo_status, _qo_target_season,
    _close_end, _offer_sheet_outcome_team, _offer_deadline, _offer_hold_amount,
    _YEAR_RE_TXN, _season_start_of, _signing_season_of, _OFFSEASON_START,
    _compute_fa_hold_amount, _minimum_contract_hold,
    _one_year_min_cap_hit, _empty_roster_charge, _real_empty_roster_charge, _FA_HOLD_TYPES,
    _hard_cap_check, _universal_hard_cap_check, _salary_match_amount, _salary_match_limit, _check_contract_raises,
    _tpe_bankable, _check_bae_eligibility, _mle_zone_from_salary, _resolve_mle_bucket,
    _check_bae_absorption, _check_exception_length, _contract_year_count, _tmle_used, _room_lock_problem, _exception_absorption_split, _cap_room_absorbed, _check_trailing_hold,
    _min_scale_for_season, _min_salary_floor, _minimum_year_ceiling, _prorate,
    _check_declared_experience, _min_salary_for, _check_max_salary, _check_early_bird_year1,
    _check_early_bird_length, _check_non_bird_year1, _release_contract_years,
    _released_counts, _is_exempt_minimum_contract, _trade_flows, _add_months,
    _option_window_check, _extension_contract_years, _extension_year1_ceiling, _extension_is_rookie_scale,
    _final_guaranteed_year, _extension_eligibility_check, _extension_in_final_year, _check_rookie_scale_terms, _qo_contract,
    _current_two_way_deal, _self_convert_twoway_contract, SELF_CONVERT_YEAR2_TERMS, _self_convert_twoway_holds,
    _self_convert_twoway_guarantee_dates,
)
from .txn.models import (  # noqa: F401
    CheckResult, ContractIn, SignDetails, ExtensionDetails,
    PickIn, PickDetails, TransactionIn, OptionDetails,
    GuaranteeDetails, ReleaseDetails, ReleaseValidateInput, RenounceDetails, RescindRenounceDetails,
    QualifyingOfferDetails, AcceptQualifyingOfferDetails, OfferSheetDetails, OfferSheetDecisionDetails,
    VoidPlayerDetails, StashDetails, SetHardCapDetails, ConvertTwoWayDetails,
    SignPickDetails, TradeAsset, TradeTransfer, TradeIn,
    TradeValidateInput, TransactionValidationResult, SigningBooks, TransactionPatch,
    SelfQualifyingOfferIn, SelfRenounceIn, SelfOptionIn, SelfReleaseIn,
    SelfConvertTwoWayIn, SelfSignPickIn, SelfStashIn,
)
from .txn.picks import (  # noqa: F401
    _register_trade_protection, _register_trade_swap, _register_pick_swap, _register_trade_ladder,
    _trade_ladder_protection, _ladder_keeper, _clear_structure_labels, _normalize_pick_bands, _lookup_pick,
    _lookup_conveyance_node, _check_retrade_allowed, _handle_pick_retrade, _load_conveyance_store_for_shadow_check,
    _flat_owns, _check_pick_ownership, _trade_leg_ownership_problems, _swap_assets,
    _pick_swap_problems, _pick_protection_problems, _describe_pick_claims, _check_pick_protections,
    _check_pick_terms, _pick_term_problems, _swap_counterparts, _claim_leaf, _shared_claim,
    _unrecorded_pick_problems,
    _check_pick_swaps, _STEPIEN_MAX_SCENARIOS, _check_stepien_rule, _check_pick_advance_limit,
    _trade_teams,
)

router = APIRouter()
logger = logging.getLogger(__name__)
# The Finals winner, for whether a season is over (`_season_is_over`).
BRACKETS_FILE = DERIVED_DIR / "standings" / "playoff-brackets.csv"


# ── CheckResult must come first — forward-referenced by validation helpers ────


# ── Transaction load/save ─────────────────────────────────────────────────────

# § 5.1 waiver claims are sealed (nbn-today/docs/waiver-wire-spec.md § 2) — a
# pending `waiver_claim` (and its `waiver_claim_withdraw`) must never surface
# through the general-purpose, unauthenticated ledger endpoints below.
# routers/waivers.py reads the raw ledger directly via `_load_transactions`,
# bypassing this redaction entirely, which is exactly where these belong.
_SEALED_TXN_TYPES = {"waiver_claim", "waiver_claim_withdraw"}


def _load_transactions() -> list[dict]:
    return _load_json(TRANSACTIONS_FILE, [])


def _refuse_unlock_over_txn(txn_id: Optional[str]):
    """A committee unlock (FA's after declare-winner, PO-EXT's after an
    agreed finalize) reopens a vote whose result was already written. While
    that transaction is on the ledger, reopening would leave the contract on
    the books with no vote behind it, and a second finalize would write it
    again. So unlock waits until the office has undone it."""
    if txn_id and any(t.get("id") == txn_id for t in _load_transactions()):
        raise HTTPException(409, f"This result was written to the ledger as transaction {txn_id}. "
                                 f"Take the contract off the player's bio and delete that entry "
                                 f"on /transactions first, then unlock.")


def _append_transaction(txn: dict):
    txns = _load_transactions()
    txns.append(txn)
    _save_json(TRANSACTIONS_FILE, txns)
    odds_refresh.schedule()


# ── Pydantic models ───────────────────────────────────────────────────────────


# Pre-simulator name, kept so existing callers/tests importing it still work.
TradeValidationResult = TransactionValidationResult


# ── Apply helpers ─────────────────────────────────────────────────────────────

def _apply_option(details: OptionDetails, info: dict) -> Optional[str]:
    """Applies an option decision. Returns the player's current team for storage."""
    if details.option_type not in ("PLAYER_OPT", "TEAM_OPT"):
        raise HTTPException(status_code=422, detail="option_type must be PLAYER_OPT or TEAM_OPT")
    if details.decision not in ("accept", "decline"):
        raise HTTPException(status_code=422, detail="decision must be 'accept' or 'decline'")
    if details.cap_hold_type not in (None, "UFA", "RFA"):
        raise HTTPException(status_code=422, detail="cap_hold_type must be UFA or RFA")

    bios = load_player_bios()
    if details.player not in bios:
        raise HTTPException(status_code=422, detail=f"Unknown player slug: {details.player!r}")
    if details.decision == "decline" and not details.cap_hold_type:
        # Written back so the ledger entry records the tag that was applied.
        details.cap_hold_type = _option_fa_tag(bios[details.player], details.year)[0] or "UFA"

    team_map = _build_team_map()
    team = team_map.get(details.player)
    if not team:
        raise HTTPException(status_code=422, detail=f"Player {details.player!r} is not on any roster")

    bio = bios[details.player]
    holds = bio.get("cap_holds") or {}

    if holds.get(details.year) != details.option_type:
        raise HTTPException(
            status_code=422,
            detail=f"Player {details.player!r} has no {details.option_type} for year {details.year!r}",
        )

    if details.decision == "accept":
        bio["cap_holds"] = {yr: typ for yr, typ in holds.items()
                            if yr != details.year}
        # A decline reversed by the league office: the limit it set goes too.
        if (bio.get("declined_rookie_option") or {}).get("season") == details.year:
            bio.pop("declined_rookie_option")
    else:
        key = _season_start(details.year)
        if details.option_type == "TEAM_OPT" and season_calendar.is_rookie_scale_option(bio, details.year):
            # § 3.1: what he can be paid by a team that held this deal. The
            # hold overwrites the option's salary below, so keep it here.
            bio["declined_rookie_option"] = {
                "season": details.year, "team": team, "date": league_today_str(),
                "amount": _parse_dollar((bio.get("salaries") or {}).get(details.year) or "") or None,
            }
        bio["salaries"] = {yr: amt for yr, amt in bio.get("salaries", {}).items()
                           if _season_start(yr) < key}
        # § 3.10: auto-compute the resulting hold's dollar figure when the
        # submitter didn't give one explicitly, from the last remaining real
        # salary and Bird tier (declared bird_tier, else derived from tenure).
        cap_hold_amount = details.cap_hold_amount
        if not cap_hold_amount:
            cap_levels = json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {}
            priced = _declined_option_hold(bio, team, details, cap_levels)
            if priced:
                amount, note = priced
                cap_hold_amount = f"${amount:,}"
                if note:
                    bio["cap_hold_notes"] = {**bio.get("cap_hold_notes", {}), details.year: note}
        if cap_hold_amount:
            bio["salaries"][details.year] = cap_hold_amount
        bio["cap_holds"] = {yr: typ for yr, typ in holds.items()
                            if yr != details.year and _season_start(yr) < key}
        bio["cap_holds"][details.year] = details.cap_hold_type
        if details.bird_tier:
            bio["bird_tiers"] = {**bio.get("bird_tiers", {}), details.year: details.bird_tier}

    save_player_bios(bios)
    log_write(info, f"TXN option — {details.player} {details.decision} {details.option_type} {details.year}")
    return team


def _declined_rookie_option(slug: str, bio: dict, season: str) -> Optional[dict]:
    """The declined rookie-scale option (§ 3.1) that `slug` reaches `season`'s
    free agency from, plus `teams`, everyone the limit binds: the team that
    signed the rookie deal and each team it was later traded to or claimed by.
    None when he has no such option or has signed another deal since.

    `_apply_release` drops the record, since a waived player's free agency
    comes from the waiver and not from the option."""
    rec = bio.get("declined_rookie_option") or {}
    if rec.get("season") != season:
        return None
    events = _player_acquisition_index().get(slug, [])
    if any(kind == "sign" and date > rec["date"] for date, kind, _ in events):
        return None
    signed = next((i for i, (_, kind, _t) in enumerate(events) if kind == "sign"), None)
    teams = {t for _, kind, t in events[signed or 0:] if kind in ("sign", "trade")}
    if signed is None and bio.get("draft_team"):
        teams.add(bio["draft_team"].upper())
    return {**rec, "teams": teams | {rec["team"], *rec.get("claimed_by", [])}}


def _check_declined_rookie_option(details: SignDetails, bios: dict, season: str) -> Optional[CheckResult]:
    """§ 3.1: a team that held a first-rounder's rookie-scale deal can't pay
    him more in Year 1 than the option on it that was declined, even with cap
    room. Any other team can."""
    team, bio = details.team.upper(), bios.get(details.player) or {}
    salaries = details.contract.salaries or {}
    rec = _declined_rookie_option(details.player, bio, season)
    if details.contract.type == "two-way" or season not in salaries or not rec or team not in rec["teams"]:
        return None
    year1, limit = _parse_dollar(salaries[season]), rec.get("amount")
    if not limit:
        return CheckResult(
            check="declined_rookie_option", passed=False, level="warning",
            message=(f"His {season} rookie-scale option was declined, so {team} can't pay him more than it "
                     f"was worth (§ 3.1), but the option's amount isn't on file. Check it by hand."),
        )
    ok = year1 <= limit
    return CheckResult(
        check="declined_rookie_option", passed=ok, level="error",
        message=(f"Year 1 salary (${year1:,}) is {'within' if ok else 'over'} ${limit:,}, what his declined "
                 f"{season} rookie-scale option was worth. {team} held that deal, so it can't pay him more "
                 f"than the option would have (§ 3.1)."),
    )


def _declined_option_hold(bio: dict, team: str, details: "OptionDetails",
                          cap_levels: dict) -> Optional[tuple[int, Optional[str]]]:
    """§ 3.10 "Declined option": the hold a declined option leaves, priced off
    the last real salary before the option year (not the option amount).
    None when there is no earlier salary to price from. Raises the same 422
    as `_compute_fa_hold_amount` when a Full Bird hold needs an EAPS that
    isn't set and `details.eaps_assumption` doesn't say which side it is."""
    key = _season_start(details.year)
    prev_entries = sorted(((yr, amt) for yr, amt in (bio.get("salaries") or {}).items()
                           if _season_start(yr) < key), key=lambda kv: _season_start(kv[0]))
    prev_salary = prev_entries[-1][1] if prev_entries else None
    if not prev_salary:
        return None
    tier = details.bird_tier or _derive_bird_tier(bio, team, details.year, details.player)
    min_amt = _rookie_min_salary(details.year, cap_levels) or None
    max_amt = _max_salary(bio, details.year, cap_levels)
    return _compute_fa_hold_amount(
        prev_salary, tier, details.year, cap_levels, details.eaps_assumption, min_amt, max_amt,
    )


def _eaps_estimate(bios: dict) -> Optional[int]:
    """A stand-in for an EAPS nobody has set yet: this season's average salary
    across signed standard contracts on rosters (free-agent holds left out).
    EAPS is the projected league-average salary (§ 1.1), so this season's
    actual average is the nearest figure the league already has. Used to
    suggest an above/below answer, and by the deadline sweep, which has no one
    to ask. Never stored as EAPS."""
    season = _current_league_year()
    amounts = []
    for slug in _build_team_map():
        bio = bios.get(slug) or {}
        if bio.get("type") != "player" or (bio.get("cap_holds") or {}).get(season) in _FA_HOLD_TYPES:
            continue
        amt = _parse_dollar((bio.get("salaries") or {}).get(season))
        if amt:
            amounts.append(amt)
    return round(sum(amounts) / len(amounts)) if amounts else None


def _option_hold_preview(details: "OptionDetails", ctx: dict) -> Optional[dict]:
    """What declining leaves on the books, for the dialog: the hold amount, or
    that it needs an above/below EAPS answer first (with a suggested one)."""
    bios = ctx["bios"]
    bio = bios.get(details.player) or {}
    team = _build_team_map().get(details.player)
    if not team or details.cap_hold_amount:
        return None
    try:
        priced = _declined_option_hold(bio, team, details, ctx["cap_levels"])
    except HTTPException as e:
        estimate = _eaps_estimate(bios)
        key = _season_start(details.year)
        prev = max(((yr, amt) for yr, amt in (bio.get("salaries") or {}).items()
                    if _season_start(yr) < key), key=lambda kv: _season_start(kv[0]))[1]
        prev_amt = _parse_dollar(prev)
        return {"needs_eaps": True, "detail": e.detail, "prev_salary": prev_amt,
                "eaps_estimate": estimate,
                "suggested": ("above" if prev_amt > estimate else "below") if estimate else None}
    if not priced:
        return None
    amount, note = priced
    return {"needs_eaps": False, "amount": amount, "note": note}


def _apply_guarantee(details: GuaranteeDetails, info: dict) -> Optional[str]:
    """Fully guarantees a single NON_GTD contract year. Sets the full salary as the
    guaranteed amount, clears the NON_GTD cap hold for that year, and drops any
    guarantee date / step schedule so the year reads as fully guaranteed thereafter.
    Returns the player's current team for storage."""
    bios = load_player_bios()
    if details.player not in bios:
        raise HTTPException(status_code=422, detail=f"Unknown player slug: {details.player!r}")

    team_map = _build_team_map()
    team = team_map.get(details.player)
    if not team:
        raise HTTPException(status_code=422, detail=f"Player {details.player!r} is not on any roster")

    bio = bios[details.player]
    holds = bio.get("cap_holds") or {}
    if holds.get(details.year) != "NON_GTD":
        raise HTTPException(
            status_code=422,
            detail=f"Player {details.player!r} has no NON_GTD year {details.year!r} to guarantee",
        )
    salary = (bio.get("salaries") or {}).get(details.year)
    if not salary:
        raise HTTPException(
            status_code=422,
            detail=f"Player {details.player!r} has no salary recorded for {details.year!r}",
        )

    bio["cap_holds"] = {yr: typ for yr, typ in holds.items() if yr != details.year}
    bio["guaranteed"] = {**bio.get("guaranteed", {}), details.year: salary}
    bio["guarantee_dates"] = {k: v for k, v in bio.get("guarantee_dates", {}).items()
                              if k != details.year}
    bio["guarantee_schedule"] = {k: v for k, v in bio.get("guarantee_schedule", {}).items()
                                 if k != details.year}
    save_player_bios(bios)
    log_write(info, f"TXN guarantee — {details.player} {details.year} ({team})")
    return team


def _release_dead_cap(bio: dict, cur_season: str, txn_date: str) -> dict[str, str]:
    """§ 5.2: what the team still owes a released player, by season, on the
    contract's own payment schedule."""
    holds_map = bio.get("cap_holds") or {}
    guaranteed = bio.get("guaranteed") or {}
    guarantee_dates = bio.get("guarantee_dates") or {}
    dead_cap: dict[str, str] = {}
    for season, salary in (bio.get("salaries") or {}).items():
        if season < cur_season:
            continue
        hold_type = holds_map.get(season)
        if hold_type in ("TEAM_OPT", "UFA", "RFA"):
            continue
        if hold_type == "NON_GTD":
            schedule = (bio.get("guarantee_schedule") or {}).get(season)
            if schedule:
                dead = _dead_cap_from_schedule(schedule, salary, txn_date)
                if dead:
                    dead_cap[season] = dead
            else:
                gtd_date = guarantee_dates.get(season)
                if gtd_date and txn_date >= gtd_date:
                    dead_cap[season] = salary
                elif guaranteed.get(season):
                    dead_cap[season] = guaranteed[season]
            continue
        dead_cap[season] = guaranteed.get(season, salary)
    # A two-way's $0 years leave no dead cap, and a $0 row in the deadcap CSV
    # would only be noise (§ 2.2).
    return {s: v for s, v in dead_cap.items() if _parse_dollar(v)}


def _stretch_length(dead_cap: dict[str, str]) -> int:
    """§ 5.1: double the remaining contract years, plus one. The years counted
    are the ones the team owes money on."""
    return 2 * len(dead_cap) + 1


def _stretched_dead_cap(dead_cap: dict[str, str], cur_season: str, years: int) -> dict[str, str]:
    """§ 5.1's stretch: the same total spread evenly over `years` seasons from
    the release season. The rounding remainder lands on the last one."""
    total = sum(_parse_dollar(v) for v in dead_cap.values())
    if total <= 0:
        return dead_cap
    per_year = total // years
    out: dict[str, str] = {}
    season = cur_season
    for i in range(years):
        out[season] = f"${total - per_year * (years - 1) if i == years - 1 else per_year:,}"
        season = _season_after(season)
    return out


def _release_fact_sheet(player: str, ctx: dict) -> dict:
    """Both § 5.1 payment schedules, season by season, for the release forms."""
    season = ctx["cur_season"]
    owed = _release_dead_cap(ctx["bios"].get(player) or {}, season, ctx["txn_date"])
    years = _stretch_length(owed)
    return {
        "season": season,
        "remaining_years": len(owed),
        "total": sum(_parse_dollar(v) for v in owed.values()),
        "original": {s: _parse_dollar(v) for s, v in sorted(owed.items())},
        "stretch_years": years if owed else None,
        "stretch": {s: _parse_dollar(v)
                    for s, v in _stretched_dead_cap(owed, season, years).items()} if owed else {},
    }


def _apply_release(details: ReleaseDetails, txn_date: str, info: dict) -> tuple[str, dict, str, dict]:
    """Removes player from roster, converts guaranteed salary to dead cap.
    Returns (team, dead_cap, terminated_salary, snapshot).

    `terminated_salary` is the release-season salary the terminated contract
    carried — captured here because it is the figure § 1.4 Row D compares
    against the NTMLE when the player later signs elsewhere. Dead cap is not a
    usable substitute: a non-guaranteed contract can terminate with a large
    salary and leave no dead cap at all.

    `snapshot` is the pre-release contract (same field set `_RENOUNCE_SNAPSHOT_FIELDS`
    already names, reused here) — the § 5.1 waiver wire's claim window needs it to
    hand the untouched contract to a claiming team; see routers/waivers.py."""
    bios = load_player_bios()
    if details.player not in bios:
        raise HTTPException(status_code=422, detail=f"Unknown player slug: {details.player!r}")

    team_map = _build_team_map()
    team = team_map.get(details.player)
    if not team:
        raise HTTPException(status_code=422, detail=f"Player {details.player!r} is not on any roster")

    cur_season = _season_for_date(txn_date)

    bio = bios[details.player]
    snapshot = {f: json.loads(json.dumps(bio.get(f))) for f in _RENOUNCE_SNAPSHOT_FIELDS if f in bio}
    # Waived, he no longer reaches free agency through the declined option. A
    # claiming team gets the record back with the contract.
    if "declined_rookie_option" in bio:
        snapshot["declined_rookie_option"] = bio.pop("declined_rookie_option")
    terminated_salary = str((bio.get("salaries") or {}).get(cur_season, "") or "")
    holds_map = bio.get("cap_holds") or {}
    guaranteed = bio.get("guaranteed", {})
    guarantee_dates = bio.get("guarantee_dates", {})

    dead_cap = _release_dead_cap(bio, cur_season, txn_date)
    if details.stretch_years is not None:
        if details.stretch_years < 1:
            raise HTTPException(status_code=422, detail="A stretch must cover at least one season.")
        dead_cap = _stretched_dead_cap(dead_cap, cur_season, details.stretch_years)

    # Preserve earnings history: keep every season already played (<= cur_season)
    # plus any future season that's guaranteed (the player still collects it, as
    # the dead-cap amount). Drop only unplayed, non-guaranteed future years.
    # Stretch years beyond the player's original contract horizon are added in
    # since they won't already be keys in bio["salaries"].
    def _kept(season: str) -> bool:
        return season <= cur_season or season in dead_cap
    bio["salaries"] = {
        season: (dead_cap[season] if season in dead_cap and season > cur_season else salary)
        for season, salary in bio.get("salaries", {}).items()
        if _kept(season)
    }
    for season, amount in dead_cap.items():
        if season > cur_season and season not in bio["salaries"]:
            bio["salaries"][season] = amount
    bio["cap_holds"] = {}
    bio["guaranteed"] = {k: v for k, v in guaranteed.items() if _kept(k)}
    bio["guarantee_dates"] = {k: v for k, v in guarantee_dates.items() if _kept(k)}
    bio["guarantee_schedule"] = {k: v for k, v in bio.get("guarantee_schedule", {}).items() if _kept(k)}
    bio["type"] = ""
    save_player_bios(bios)

    # Remove from roster CSV
    path = DATA_DIR / f"{team.lower()}-roster.csv"
    headers, rows = read_csv(path)
    rows = [r for r in rows if r.get("SLUG", "").strip() != details.player]
    write_csv(path, headers, rows)

    # Write dead cap to team's deadcap CSV
    if dead_cap:
        dc_path = DATA_DIR / f"{team.lower()}-deadcap.csv"
        with _deadcap_lock:
            if dc_path.exists():
                _, dc_rows = read_csv(dc_path)
            else:
                dc_rows = []
            # Added to what the team already owes him from an earlier release,
            # never written over it.
            owed = next((r for r in dc_rows if r.get("SLUG", "").strip() == details.player), None)
            if owed is None:
                dc_rows.append({"SLUG": details.player, **dead_cap})
            else:
                for season, amount in dead_cap.items():
                    prior = _parse_dollar(owed.get(season) or "")
                    owed[season] = f"${prior + _parse_dollar(amount):,}" if prior else amount
            season_keys = sorted({
                k for row in dc_rows for k in row
                if k != "SLUG" and re.fullmatch(r'\d{2}-\d{2}', k)
            })
            write_csv(dc_path, ["SLUG"] + season_keys, dc_rows)

    _scrub_trading_block({team: {details.player}}, bios)
    log_write(info, f"TXN release — {details.player} from {team}")
    return team, dead_cap, terminated_salary, snapshot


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


# Bio fields a renounce trims, and therefore exactly what a rescind restores.
_RENOUNCE_SNAPSHOT_FIELDS = (
    "salaries", "guaranteed", "guarantee_dates", "guarantee_schedule", "cap_holds", "type",
    "stash",
)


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


def _apply_offer_sheet(details: OfferSheetDetails, txn_date: str, info: dict,
                        txn_id: Optional[str] = None) -> tuple[str, str]:
    """Records and immediately applies an RFA offer sheet (§ 3.15) — matched
    means the retaining team signs the player to these exact terms, not
    matched means the offering team does. There's no independent decision
    left once `outcome` is known, so this is one atomic transaction rather
    than a two-step "record the offer, then submit a separate sign" flow: the
    earlier two-step design let an offer_sheet be submitted with no follow-up
    sign, silently leaving the player on nothing but the old RFA hold with no
    error (this bit a real transaction — Dyson Daniels' matched offer sheet
    went in but his LAL contract never updated). Reuses `_apply_sign`'s
    existing old_hold_team logic, which already handles both outcomes
    (same-team re-sign on match, cross-team sign clearing the old hold on a
    non-match) — this function just resolves `team` from `outcome` and calls
    it directly instead of requiring a second API call to do the same thing.
    """
    bios = load_player_bios()
    if details.player not in bios:
        raise HTTPException(status_code=422, detail=f"Unknown player slug: {details.player!r}")

    offering_team = details.offering_team.upper()
    if offering_team not in VALID_TEAMS:
        raise HTTPException(status_code=422, detail=f"Unknown team: {offering_team!r}")

    team_map = _build_team_map()
    retaining_team = team_map.get(details.player)
    if not retaining_team:
        raise HTTPException(status_code=422, detail=f"Player {details.player!r} is not on any roster")
    if retaining_team == offering_team:
        raise HTTPException(status_code=422, detail="offering_team cannot be the player's own team")

    cur_season = _season_for_date(txn_date)
    rfa_ok, rfa_why = _rfa_eligibility(details.player, bios, cur_season)
    if not rfa_ok:
        raise HTTPException(
            status_code=422,
            detail=(f"Player {details.player!r} is not a restricted free agent ({rfa_why}) — "
                    "offer sheets only apply to RFAs (§ 3.15)."),
        )

    # § 3.15: offer must be for at least 2 guaranteed years. `salaries` year
    # count is a proxy — this doesn't check that each year is actually
    # guaranteed (see `guaranteed`/NON_GTD), same manual-review caveat as the
    # minimum-contract cap-hit check above.
    holds = details.contract.cap_holds or {}
    if sum(1 for y in details.contract.salaries if holds.get(y) not in _FA_HOLD_TYPES) < 2:
        raise HTTPException(status_code=422, detail="Offer sheet must cover at least 2 guaranteed years (§ 3.15)")

    # Only one live offer per player: § 3.15 gives the incumbent 48 hours to
    # match *an* offer, and two open sheets would make "match" ambiguous while
    # double-charging nobody's books in particular.
    existing = next((o for o in _open_offer_sheets() if o["player"] == details.player), None)
    if existing:
        raise HTTPException(
            status_code=422,
            detail=(f"{details.player!r} already has an open offer sheet from "
                    f"{existing['offering_team']} ({existing['date']}). Resolve it first."),
        )

    log_write(info, (f"TXN offer_sheet — {offering_team} offered {details.player} "
                      f"({retaining_team} RFA); pending {retaining_team}'s decision"))
    return offering_team, retaining_team


def _apply_offer_sheet_decision(details: "OfferSheetDecisionDetails", txn_date: str,
                                 info: dict, txn_id: Optional[str] = None) -> dict:
    """Resolve an open offer sheet (§ 3.15) — the incumbent either matches and
    keeps the player, or passes and the player signs with the offering team.

    This is the step that actually signs anybody. Splitting it back out from the
    combined transaction reintroduces the failure that forced the merge in the
    first place — an offer recorded with no follow-up used to leave the player on
    nothing but their old RFA hold, silently and with no error (it bit Dyson
    Daniels' matched sheet in production). What makes it safe this time is that a
    bare offer is no longer indistinguishable from a finished one:
    `_open_offer_sheets` can enumerate every unresolved offer, the offering team
    is charged a cap hold the whole time it's open, and the UI surfaces it past
    its deadline. Pending is now a state the system knows it's in.
    """
    offer = next((o for o in _open_offer_sheets() if o["id"] == details.offer_id), None)
    if offer is None:
        # Distinguish "never existed" from "already resolved" — they need
        # different fixes and the submitter can't tell them apart otherwise.
        prior = next((t for t in _load_transactions() if t.get("id") == details.offer_id), None)
        if prior is None:
            raise HTTPException(status_code=422, detail=f"No offer sheet with id {details.offer_id!r}")
        if prior.get("type") != "offer_sheet":
            raise HTTPException(
                status_code=422,
                detail=f"Transaction {details.offer_id!r} is a {prior.get('type')!r}, not an offer sheet")
        raise HTTPException(status_code=422, detail=f"Offer sheet {details.offer_id!r} is already resolved")

    if details.outcome not in ("matched", "not_matched"):
        raise HTTPException(status_code=422, detail="outcome must be 'matched' or 'not_matched'")

    offering_team, retaining_team = offer["offering_team"], offer["retaining_team"]
    signing_team = retaining_team if details.outcome == "matched" else offering_team
    releases: list[str] = []
    if details.outcome == "not_matched":
        _, releases = _signing_release_checks(offering_team, offer.get("releases") or [], offer["player"],
                                              load_player_bios(), _season_for_date(txn_date))

    # The offer's method is the offering team's money. A match is the incumbent
    # keeping its own free agent, which Bird rights pay for (§ 3.15): charging
    # the offer's method took the exception off the wrong team.
    signing_method, bird_rights_type = offer.get("signing_method"), offer.get("bird_rights_type")
    if details.outcome == "matched":
        season = _season_for_date(txn_date)
        tier = _bird_tenure(offer["player"], retaining_team, season,
                            load_player_bios().get(offer["player"]) or {}).get("tier")
        signing_method = "bird_rights"
        bird_rights_type = tier if tier in _BIRD_TIER_RANK else None

    contract = ContractIn(**offer["contract"]) if isinstance(offer["contract"], dict) else offer["contract"]
    _apply_sign(
        SignDetails(
            player=offer["player"],
            team=signing_team,
            contract=contract,
            signing_method=signing_method,
            bird_rights_type=bird_rights_type,
        ),
        txn_date, info, txn_id=txn_id,
    )

    # _apply_sign's own contracts[-1].signing_method carries the real funding
    # mechanism (or None), so it drives mle_used/hard-cap the same way a plain
    # sign does. That means it doesn't also encode "this came from an offer
    # sheet" — tag that separately so contract history stays distinguishable
    # from an ordinary re-sign.
    bios_after = load_player_bios()
    contracts = bios_after.get(offer["player"], {}).get("contracts") or []
    if contracts:
        contracts[-1]["offer_sheet_outcome"] = details.outcome
        contracts[-1]["offer_sheet_id"] = details.offer_id
        bios_after[offer["player"]]["contracts"] = contracts
        save_player_bios(bios_after)

    log_write(info, (f"TXN offer_sheet_decision — {retaining_team} "
                      f"{'matched' if details.outcome == 'matched' else 'passed on'} "
                      f"{offering_team}'s offer for {offer['player']}; signed by {signing_team}"))
    return {
        "player": offer["player"],
        "teams": [offering_team, retaining_team],
        "offering_team": offering_team,
        "retaining_team": retaining_team,
        "signing_team": signing_team,
        "outcome": details.outcome,
        "offer_id": details.offer_id,
        "offer_date": offer["date"],
        "contract": offer["contract"],
        # Carried out by the caller once the ledger lock is released.
        "releases": releases,
    }


def _apply_stash(details: StashDetails, txn_date: str, info: dict,
                 txn_id: Optional[str] = None) -> str:
    """Records that a team is keeping a pick's unsigned draft rights past the
    § 7.1 signing deadline (a "stash"). Nothing about the player's status
    changes: they stay `draft-rights`, off the 15 and with no cap hold. What
    this adds is the record of *why*, so an unsigned pick the team chose to
    keep reads differently from one nobody got round to signing.

    The stash stands until the player is signed, renounced or voided (each of
    those drops it). It is not renewed yearly: a § 7.1 stash from an earlier
    league year is flagged for review on the team page instead. Returns the
    team."""
    bios = load_player_bios()
    if details.player not in bios:
        raise HTTPException(status_code=422, detail=f"Unknown player slug: {details.player!r}")
    bio = bios[details.player]
    if bio.get("type") != "draft-rights":
        raise HTTPException(
            status_code=422,
            detail=f"Player {details.player!r} does not hold unsigned draft rights — only a drafted, unsigned pick can be stashed",
        )
    team = _build_team_map().get(details.player)
    if not team:
        raise HTTPException(status_code=422, detail=f"Player {details.player!r} is not on any roster")

    bio["stash"] = {
        "basis": details.basis,
        "season": _season_for_date(txn_date),
        "date": txn_date,
        "note": details.note.strip(),
        "txn_id": txn_id,
    }
    save_player_bios(bios)
    log_write(info, f"TXN stash — {details.player} ({team}, § {details.basis})")
    return team


def _apply_void_player(details: VoidPlayerDetails, txn_date: str, info: dict,
                       txn_id: Optional[str] = None) -> str:
    """Removes a player from their roster with no dead cap and no remaining
    obligation (rulebook §5.1 void circumstances: real-life retirement, not
    present in the current game build, or an unwanted 2nd-rounder/UDFA before
    the July 31 deadline). Unlike release, no dead_cap CSV entry is written —
    the team owes nothing. Returns the player's former team.

    With `keep_rights` (§ 7.4, a new pick gone overseas) the player stays on
    the roster as stashed draft rights instead of leaving it."""
    bios = load_player_bios()
    if details.player not in bios:
        raise HTTPException(status_code=422, detail=f"Unknown player slug: {details.player!r}")

    team_map = _build_team_map()
    team = team_map.get(details.player)
    if not team:
        raise HTTPException(status_code=422, detail=f"Player {details.player!r} is not on any roster")

    cur_season = _season_for_date(txn_date)
    bio = bios[details.player]
    if details.keep_rights:
        # He never played a game of this contract, so none of it is earnings
        # history: everything from the current season on goes, guaranteed or not.
        keep = lambda s: s < cur_season
        for f in ("salaries", "guaranteed", "guarantee_dates", "guarantee_schedule"):
            bio[f] = {k: v for k, v in (bio.get(f) or {}).items() if keep(k)}
        bio["cap_holds"] = {}
        bio["type"] = "draft-rights"
        bio["stash"] = {
            "basis": "7.4",
            "season": cur_season,
            "date": txn_date,
            "note": details.reason.strip(),
            "txn_id": txn_id,
        }
        save_player_bios(bios)
        log_write(info, f"TXN void_player — {details.player} ({team}), rights kept (§ 7.4)")
        return team

    past, past_gtd, past_gtd_dates, past_gtd_sched = _retained_history(bio, cur_season)
    bio["salaries"] = past
    bio["guaranteed"] = past_gtd
    bio["guarantee_dates"] = past_gtd_dates
    bio["guarantee_schedule"] = past_gtd_sched
    bio["cap_holds"] = {}
    bio["type"] = ""
    bio.pop("stash", None)
    save_player_bios(bios)

    path = DATA_DIR / f"{team.lower()}-roster.csv"
    headers, rows = read_csv(path)
    rows = [r for r in rows if r.get("SLUG", "").strip() != details.player]
    write_csv(path, headers, rows)

    _scrub_trading_block({team: {details.player}}, bios)
    log_write(info, f"TXN void_player — {details.player} from {team} ({details.reason or 'no reason given'})")
    return team


def _reopen_fa_after_void(slug: str, info: dict) -> None:
    """If the voided contract was one the FA board awarded, put the player back
    up for offers (`free_agency.reopen_after_void`). The void doesn't touch
    `contracts`, so the last one is still the contract it just undid."""
    from .free_agency import reopen_after_void  # free_agency imports this module
    contracts = (load_player_bios().get(slug) or {}).get("contracts") or []
    if contracts:
        try:
            reopen_after_void(slug, contracts[-1].get("txn_id"), info)
        except Exception:
            # The void is already on the ledger; a failed reopen leaves the
            # head's manual one, which is what existed before.
            logger.exception("FA reopen after void failed for %s", slug)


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


def _apply_convert_twoway(details: ConvertTwoWayDetails, txn_date: str, info: dict, txn_id: Optional[str] = None) -> str:
    """Converts a two-way contract to a standard player contract. Returns the player's team."""
    bios = load_player_bios()
    if details.player not in bios:
        raise HTTPException(status_code=422, detail=f"Unknown player slug: {details.player!r}")

    bio = bios[details.player]
    if bio.get("type") != "two-way":
        raise HTTPException(status_code=422, detail=f"Player {details.player!r} is not on a two-way contract")

    team_map = _build_team_map()
    team = team_map.get(details.player)
    if not team:
        raise HTTPException(status_code=422, detail=f"Player {details.player!r} is not on any roster")

    bio["type"] = "player"
    cur_season = _season_for_date(txn_date)
    # Captured before the salary mutation just below, so a generic "mle" that
    # falls through to _mle_zone_from_salary resolves against the same
    # pre-conversion Team Salary the validator would score (§ 3.2).
    cap_levels = json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {}
    books = _signing_books(team, details.player, details.contract.salaries, bios, cur_season,
                           cap_levels)
    past, past_gtd, past_gtd_dates, past_gtd_sched = _retained_history(
        bio, cur_season, details.contract.salaries)
    bio["salaries"] = {**past, **details.contract.salaries}
    bio["cap_holds"] = details.contract.cap_holds
    bio["guaranteed"] = {**past_gtd, **details.contract.guaranteed}
    bio["guarantee_dates"] = {**past_gtd_dates, **details.contract.guarantee_dates}
    bio["guarantee_schedule"] = {**past_gtd_sched, **details.contract.guarantee_schedule}

    bio["contracts"] = (bio.get("contracts") or []) + [{
        "team": team,
        "date": txn_date,
        "signing_method": details.signing_method or "convert_twoway",
        "bird_rights_type": None,
        "salaries": details.contract.salaries,
        "guaranteed": details.contract.guaranteed,
        "guarantee_dates": details.contract.guarantee_dates,
        "guarantee_schedule": details.contract.guarantee_schedule,
        "cap_holds": details.contract.cap_holds,
        "years_experience": details.contract.years_experience,
        **_proration_record(details.contract.salaries, txn_date, details.contract.cap_holds),
        "txn_id": txn_id,
    }]

    hold_notes = _autofill_fa_hold_amounts(
        bio, team, details.contract.cap_holds, details.contract.salaries, cap_levels,
        bird_rights_type=details.bird_rights_type, eaps_assumption=details.eaps_assumption,
        slug=details.player,
    )
    if hold_notes:
        bio["cap_hold_notes"] = {**bio.get("cap_hold_notes", {}), **hold_notes}

    save_player_bios(bios)

    roster_path = DATA_DIR / f"{team.lower()}-roster.csv"
    if roster_path.exists():
        headers, rows = read_csv(roster_path)
        for row in rows:
            if row.get("SLUG") == details.player:
                row["TYPE"] = ""
                break
        write_csv(roster_path, headers, rows)

    # A two-way conversion adds real salary against a team's cap exactly like a
    # sign does (rulebook §847: "must have either cap space or a valid
    # exception") -- so it needs the same MLE/BAE bookkeeping and hard-cap
    # trigger as _apply_sign, keyed off the same self-declared signing_method.
    if details.signing_method in ("mle", "ntmle", "tmle", "room_exception", "bae", "cap_space"):
        with _state_lock:
            state = load_team_state()
            if team not in state:
                state[team] = {}
            ts = state[team].get(cur_season, dict(DEFAULT_SEASON_STATE))

            if details.signing_method == "cap_space":
                if not ts.get("mle_type"):
                    ts["mle_type"] = "room"

            elif details.signing_method in ("mle", "ntmle", "tmle", "room_exception"):
                yr1 = 0
                for yr in sorted(details.contract.salaries.keys()):
                    if yr >= cur_season:
                        yr1 = _parse_dollar(details.contract.salaries[yr])
                        break
                ts["mle_used"] = ts.get("mle_used", 0) + yr1

                resolved = details.signing_method
                if resolved == "mle":
                    cl = cap_levels.get(cur_season, {})
                    resolved = (ts.get("mle_type")
                                or _mle_zone_from_salary(books.funding_base, books.funding_base_ex_holds, cl)
                                or "ntmle")
                # team-state.json's schema (roster_picks.py's PUT validator)
                # only recognizes the short "room" form — never persist the
                # long "room_exception" form a declared `room_exception`
                # signing_method would otherwise stamp here.
                ts["mle_type"] = "room" if resolved == "room_exception" else resolved
                if resolved == "ntmle":
                    _maybe_set_hard_cap(ts, "first_apron", f"NTMLE two-way conversion: {details.player}", txn_id=txn_id)
                elif resolved == "tmle":
                    _maybe_set_hard_cap(ts, "second_apron", f"TMLE two-way conversion: {details.player}", txn_id=txn_id)

            elif details.signing_method == "bae":
                ts["bae_used"] = True
                _maybe_set_hard_cap(ts, "first_apron", f"BAE two-way conversion: {details.player}", txn_id=txn_id)

            state[team][cur_season] = ts
            save_team_state(state)

    log_write(info, f"TXN convert_twoway — {details.player} ({team}) [{details.signing_method or 'cap_space'}]")
    return team


def _apply_sign_pick(details: SignPickDetails, txn_date: str, info: dict, txn_id: Optional[str] = None) -> str:
    """Signs a held draft pick to their first contract: draft-rights → player/two-way. Returns the team."""
    bios = load_player_bios()
    if details.player not in bios:
        raise HTTPException(status_code=422, detail=f"Unknown player slug: {details.player!r}")

    bio = bios[details.player]
    if bio.get("type") != "draft-rights":
        raise HTTPException(
            status_code=422,
            detail=f"Player {details.player!r} does not hold draft rights — only drafted players can be signed this way",
        )

    team_map = _build_team_map()
    team = team_map.get(details.player)
    if not team:
        raise HTTPException(status_code=422, detail=f"Player {details.player!r} is not on any roster")

    new_type = "two-way" if details.contract.type == "two-way" else "player"
    bio["type"] = new_type
    bio.pop("stash", None)   # signed — the rights are no longer being held
    cur_season = _season_for_date(txn_date)
    past, past_gtd, past_gtd_dates, past_gtd_sched = _retained_history(
        bio, cur_season, details.contract.salaries)
    bio["salaries"] = {**past, **details.contract.salaries}
    bio["cap_holds"] = details.contract.cap_holds
    bio["guaranteed"] = {**past_gtd, **details.contract.guaranteed}
    bio["guarantee_dates"] = {**past_gtd_dates, **details.contract.guarantee_dates}
    bio["guarantee_schedule"] = {**past_gtd_sched, **details.contract.guarantee_schedule}

    bio["contracts"] = (bio.get("contracts") or []) + [{
        "team": team,
        "date": txn_date,
        "signing_method": "draft_pick",
        "bird_rights_type": None,
        "salaries": details.contract.salaries,
        "guaranteed": details.contract.guaranteed,
        "guarantee_dates": details.contract.guarantee_dates,
        "guarantee_schedule": details.contract.guarantee_schedule,
        "cap_holds": details.contract.cap_holds,
        "txn_id": txn_id,
    }]

    # Only fires if this rookie-scale contract's cap_holds jumps straight to a
    # UFA/RFA hold rather than the usual TEAM_OPT chain (§ 7.1-7.3) — the
    # final-rookie-year 250%/300% carve-out (§ 3.10) isn't implemented here,
    # so that case still needs a manually-entered cap_hold_amount via `option`.
    hold_cap_levels = json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {}
    hold_notes = _autofill_fa_hold_amounts(
        bio, team, details.contract.cap_holds, details.contract.salaries, hold_cap_levels,
        bird_rights_type=details.bird_rights_type, eaps_assumption=details.eaps_assumption,
        slug=details.player,
    )
    if hold_notes:
        bio["cap_hold_notes"] = {**bio.get("cap_hold_notes", {}), **hold_notes}

    save_player_bios(bios)

    roster_path = DATA_DIR / f"{team.lower()}-roster.csv"
    if roster_path.exists():
        headers, rows = read_csv(roster_path)
        for row in rows:
            if row.get("SLUG") == details.player:
                row["TYPE"] = "two-way" if new_type == "two-way" else ""
                break
        write_csv(roster_path, headers, rows)

    log_write(info, f"TXN sign_pick — {details.player} ({team}) → {new_type}")
    return team


def _apply_sign(details: SignDetails, txn_date: str, info: dict, txn_id: Optional[str] = None):
    bios = load_player_bios()
    if details.player not in bios:
        raise HTTPException(status_code=422, detail=f"Unknown player slug: {details.player!r}")

    team = details.team.upper()
    if team not in VALID_TEAMS:
        raise HTTPException(status_code=422, detail=f"Unknown team: {team!r}")

    # An empty contract used to sail through silently: no salary year gets
    # added, and `bio["cap_holds"] = details.contract.cap_holds` below
    # *replaces* whatever hold the player already carried, so a blank
    # submission could erase a real cap hold and leave the player on the
    # roster with no salary at all (nbn-today/BACKLOG.md, Battle/ATL
    # 2026-08-12). Offer sheets already refuse this (§ 3.15's 2-year floor);
    # a plain sign just needs at least one year for the contract to mean
    # anything.
    if not details.contract.salaries:
        raise HTTPException(
            status_code=422,
            detail="Sign contract must include at least one season of salary — an empty contract signs nothing.",
        )

    cur_season = _season_for_date(txn_date)
    # Captured before any roster/bio mutation below, so a generic "mle" that
    # falls through to _mle_zone_from_salary resolves against the same
    # pre-signing Team Salary the validator scored (§ 3.2).
    cap_levels = json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {}
    books = _signing_books(team, details.player, details.contract.salaries, bios, cur_season,
                           cap_levels, two_way=details.contract.type == "two-way")
    team_map = _build_team_map()
    old_hold_team = None
    if details.player in team_map:
        existing = team_map[details.player]
        if existing != team:
            existing_hold = (bios.get(details.player, {}).get("cap_holds") or {}).get(cur_season)
            if existing_hold not in _FA_HOLD_TYPES:
                raise HTTPException(status_code=409, detail=f"Player {details.player!r} is already on {existing}")
            # The old team only carries a free-agent cap hold (UFA/RFA), not an
            # active contract — signing elsewhere supersedes the hold, same as
            # an explicit renounce (rulebook § 3.10), so clean it up here rather
            # than requiring the old team to renounce first.
            old_hold_team = existing

    path = DATA_DIR / f"{team.lower()}-roster.csv"
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Roster file not found for {team}")
    headers, rows = read_csv(path)
    if "SLUG" not in headers:
        raise HTTPException(status_code=422, detail=f"Roster for {team} uses legacy format; migrate before using transactions")

    if old_hold_team:
        old_path = DATA_DIR / f"{old_hold_team.lower()}-roster.csv"
        if old_path.exists():
            old_headers, old_rows = read_csv(old_path)
            old_rows = [r for r in old_rows if r.get("SLUG", "").strip() != details.player]
            write_csv(old_path, old_headers, old_rows)
        _scrub_trading_block({old_hold_team: {details.player}}, bios)

    rows = [r for r in rows if r.get("SLUG", "").strip() != details.player]
    row_type = "two-way" if details.contract.type == "two-way" else ""
    rows.append({"SLUG": details.player, "TYPE": row_type})
    write_csv(path, headers, rows)

    bio = bios[details.player]
    # Captured before the new contract overwrites it: after a release the bio
    # keeps the terminated season's salary, so this is the § 1.4 Row D figure
    # for any release logged before `terminated_salary` was stored on the
    # transaction itself.
    prior_season_salary = str((bio.get("salaries") or {}).get(cur_season, "") or "")
    past, past_gtd, past_gtd_dates, past_gtd_sched = _retained_history(
        bio, cur_season, details.contract.salaries)
    bio["salaries"] = {**past, **details.contract.salaries}
    bio["cap_holds"] = details.contract.cap_holds
    bio["guaranteed"] = {**past_gtd, **details.contract.guaranteed}
    bio["guarantee_dates"] = {**past_gtd_dates, **details.contract.guarantee_dates}
    bio["guarantee_schedule"] = {**past_gtd_sched, **details.contract.guarantee_schedule}
    bio["type"] = details.contract.type

    # The new deal's hold tiers are written by _autofill_fa_hold_amounts below,
    # from tenure at the hold season (_hold_bird_tier), never the signing tier.
    bio["bird_tiers"] = {k: v for k, v in bio.get("bird_tiers", {}).items() if k <= cur_season}

    bio["contracts"] = (bio.get("contracts") or []) + [{
        "team": team,
        "date": txn_date,
        "signing_method": details.signing_method,
        "bird_rights_type": details.bird_rights_type,
        "salaries": details.contract.salaries,
        "guaranteed": details.contract.guaranteed,
        "guarantee_dates": details.contract.guarantee_dates,
        "guarantee_schedule": details.contract.guarantee_schedule,
        "cap_holds": details.contract.cap_holds,
        "years_experience": details.contract.years_experience,
        **_proration_record(details.contract.salaries, txn_date, details.contract.cap_holds),
        "txn_id": txn_id,
    }]

    # § 3.10: price any trailing UFA/RFA hold this contract implies (the
    # season right after it ends) that the submitter didn't already give a
    # real salary figure for. Runs after the contracts append above so Bird
    # tier can be derived from this contract's own years, not just prior ones.
    hold_notes = _autofill_fa_hold_amounts(
        bio, team, details.contract.cap_holds, details.contract.salaries, cap_levels,
        bird_rights_type=details.bird_rights_type, eaps_assumption=details.eaps_assumption,
        slug=details.player,
    )
    if hold_notes:
        bio["cap_hold_notes"] = {**bio.get("cap_hold_notes", {}), **hold_notes}

    save_player_bios(bios)

    if details.signing_method in ("mle", "ntmle", "tmle", "room_exception", "bae", "cap_space"):
        cur = cur_season
        with _state_lock:
            state = load_team_state()
            if team not in state:
                state[team] = {}
            ts = state[team].get(cur, dict(DEFAULT_SEASON_STATE))

            if details.signing_method == "cap_space":
                if not ts.get("mle_type"):
                    ts["mle_type"] = "room"

            elif details.signing_method in ("mle", "ntmle", "tmle", "room_exception"):
                yr1 = 0
                for yr in sorted(details.contract.salaries.keys()):
                    if yr >= cur:
                        yr1 = _parse_dollar(details.contract.salaries[yr])
                        break
                ts["mle_used"] = ts.get("mle_used", 0) + yr1

                resolved = details.signing_method
                if resolved == "mle":
                    cl = cap_levels.get(cur, {})
                    resolved = (ts.get("mle_type")
                                or _mle_zone_from_salary(books.funding_base, books.funding_base_ex_holds, cl)
                                or "ntmle")
                # team-state.json's schema (roster_picks.py's PUT validator)
                # only recognizes the short "room" form — never persist the
                # long "room_exception" form a declared `room_exception`
                # signing_method would otherwise stamp here.
                ts["mle_type"] = "room" if resolved == "room_exception" else resolved
                if resolved == "ntmle":
                    _maybe_set_hard_cap(ts, "first_apron", f"NTMLE signing: {details.player}", txn_id=txn_id)
                elif resolved == "tmle":
                    _maybe_set_hard_cap(ts, "second_apron", f"TMLE signing: {details.player}", txn_id=txn_id)

            elif details.signing_method == "bae":
                ts["bae_used"] = True
                _maybe_set_hard_cap(ts, "first_apron", f"BAE signing: {details.player}", txn_id=txn_id)

            state[team][cur] = ts
            save_team_state(state)

    # ── § 1.4 Row D: signing a player bought out above the NTMLE ─────────────
    # Fires regardless of how the signing was funded, so it sits outside the
    # signing_method block above — a minimum-salary deal for a player whose
    # terminated contract paid more than the NTMLE triggers the lock just the
    # same. § 1.5.2 separately bars an already-first-apron team from making
    # this signing at all; that gate lives in _validate_sign.
    _cap_levels_sign = json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {}
    buyout_salary = _buyout_salary_above_ntmle(
        details.player, txn_date, cur_season, _cap_levels_sign, prior_season_salary,
    )
    if buyout_salary:
        with _state_lock:
            state = load_team_state()
            if team not in state:
                state[team] = {}
            ts = state[team].get(cur_season, dict(DEFAULT_SEASON_STATE))
            _maybe_set_hard_cap(
                ts, "first_apron",
                f"Mid-season buyout signing above NTMLE: {details.player} "
                f"(terminated contract ${buyout_salary:,}, § 1.4 Row D)",
                txn_id=txn_id,
            )
            state[team][cur_season] = ts
            save_team_state(state)

    log_write(info, f"TXN sign — {details.player} → {team} [{details.signing_method or 'cap_space'}]")


def _apply_pick(details: PickDetails, txn_date: str, info: dict):
    bios = load_player_bios()
    if details.player not in bios:
        raise HTTPException(status_code=422, detail=f"Unknown player slug: {details.player!r}")

    team = details.team.upper()
    if team not in VALID_TEAMS:
        raise HTTPException(status_code=422, detail=f"Unknown team: {team!r}")

    team_map = _build_team_map()
    if details.player in team_map:
        existing = team_map[details.player]
        raise HTTPException(status_code=409, detail=f"Player {details.player!r} is already on {existing}")

    orig = details.pick.orig.upper()
    if orig not in VALID_TEAMS:
        raise HTTPException(status_code=422, detail=f"Unknown orig team: {orig!r}")
    if details.pick.round not in (1, 2):
        raise HTTPException(status_code=422, detail="Pick round must be 1 or 2")

    path = DATA_DIR / f"{team.lower()}-roster.csv"
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Roster file not found for {team}")
    headers, rows = read_csv(path)
    if "SLUG" not in headers:
        raise HTTPException(status_code=422, detail=f"Roster for {team} uses legacy format; migrate before using transactions")

    pick = details.pick
    updated_row = {
        "YEAR": str(pick.year), "ROUND": str(pick.round), "ORIG": orig,
        "OWNER": team,
        "PICK": str(pick.pick_number) if pick.pick_number is not None else "",
        "PLAYER": details.player,
        "PROTECTED": "", "SWAP_OWNER": "", "NOTES": "",
    }
    # The pick goes first: it's the one write here that can be refused, and
    # refusing it must leave the player untouched.
    new_row = False
    with _picks_lock:
        before = load_picks()
        picks = list(before)
        for i, p in enumerate(picks):
            if (p.get("YEAR") == str(pick.year) and p.get("ROUND") == str(pick.round)
                    and p.get("ORIG", "").upper() == orig):
                picks[i] = updated_row
                break
        else:
            new_row = True
            picks.append(updated_row)
            picks.sort(key=lambda p: (p["YEAR"], p["ROUND"], p["ORIG"]))
        save_picks_or_undo(picks, before)

    # A pick conveys draft rights only — the player lands on the roster with no
    # contract. The salary comes later via a separate `sign` step. (Roster CSVs
    # store SLUG,OVR only; the TYPE here is dropped on write — bio.type is the
    # source of truth, read back via the `row.TYPE || bio.type` fallback.)
    rows.append({"SLUG": details.player, "TYPE": "draft-rights"})
    write_csv(path, headers, rows)

    bio = bios[details.player]
    bio["type"] = "draft-rights"
    # Stamp the canonical draft record on the bio. draft_team is the source of
    # truth for "who drafted this player" across the whole site (team Draft
    # History, /draft); the slot fields are the authoritative draft position.
    bio["draft_team"] = team
    bio["draft_year"] = details.pick.year
    bio["draft_round"] = details.pick.round
    if details.pick.pick_number is not None:
        bio["draft_pick"] = details.pick.pick_number
    save_player_bios(bios)

    log_write(info, f"TXN pick — {details.player} → {team} ({pick.year} R{pick.round} {orig}"
                    f"{' — new row' if new_row else ''})")


def _normalize_trade_assets(details: TradeIn) -> tuple[set[str], set[tuple]]:
    """Uppercase every team on a trade and refuse one whose assets are
    malformed or listed twice. Returns the players and the picks it names."""
    if len(details.transfers) < 1:
        raise HTTPException(status_code=422, detail="A trade requires at least 1 transfer")

    for xfer in details.transfers:
        xfer.from_team = xfer.from_team.upper()
        xfer.to_team   = xfer.to_team.upper()
        if xfer.from_team not in VALID_TEAMS:
            raise HTTPException(status_code=422, detail=f"Unknown team: {xfer.from_team!r}")
        if xfer.to_team not in VALID_TEAMS:
            raise HTTPException(status_code=422, detail=f"Unknown team: {xfer.to_team!r}")
        for asset in xfer.assets:
            if asset.type not in ("player", "pick", "swap"):
                raise HTTPException(status_code=422, detail=f"Unknown asset type: {asset.type!r}")
            if asset.swap_with:
                asset.swap_with = asset.swap_with.upper()
                if asset.swap_with not in VALID_TEAMS:
                    raise HTTPException(status_code=422, detail=f"Unknown swap_with team: {asset.swap_with!r}")

    seen_players: set[str] = set()
    seen_picks: set[tuple] = set()
    for xfer in details.transfers:
        for asset in xfer.assets:
            if asset.type == "player":
                if not asset.slug:
                    raise HTTPException(status_code=422, detail="Player asset missing slug")
                if asset.slug in seen_players:
                    raise HTTPException(status_code=422, detail=f"Player {asset.slug!r} appears in multiple transfers")
                seen_players.add(asset.slug)
            elif asset.type == "swap":
                if not all([asset.year, asset.round, asset.orig, asset.swap_orig]):
                    raise HTTPException(status_code=422, detail="Pick swap missing year/round/orig/swap_orig")
                asset.orig = asset.orig.upper()
                asset.swap_orig = asset.swap_orig.upper()
                for orig in (asset.orig, asset.swap_orig):
                    key = (asset.year, asset.round, orig)
                    if key in seen_picks:
                        raise HTTPException(status_code=422, detail=f"Pick {asset.year} R{asset.round} {orig} appears more than once in this trade")
                    seen_picks.add(key)
            else:
                if not all([asset.year, asset.round, asset.orig]):
                    raise HTTPException(status_code=422, detail="Pick asset missing year/round/orig")
                asset.orig = asset.orig.upper()
                key = (asset.year, asset.round, asset.orig)
                if key in seen_picks:
                    raise HTTPException(status_code=422, detail=f"Pick {asset.year} R{asset.round} {asset.orig} appears more than once in this trade")
                seen_picks.add(key)
    return seen_players, seen_picks


def _trade_ownership_problems_now(details: TradeIn) -> list[str]:
    """`_trade_leg_ownership_problems` against the files as they stand."""
    return _trade_leg_ownership_problems(
        details, load_player_bios(), _build_team_map(),
        {(int(p["YEAR"]), int(p["ROUND"]), p["ORIG"].upper()): p for p in load_picks()},
        _load_conveyance_store_for_shadow_check())


@contextmanager
def _all_or_nothing(teams: set[str], *extra: Path):
    """Put every file a trade writes back if anything inside fails, so a trade
    is on the books whole or not at all. The caller holds `_txn_lock` and
    `_picks_lock`, and names any `extra` file it writes too. A file nothing
    changed is left alone."""
    from picks_conveyance import registry, seed_store
    files = [DATA_DIR / f"{t.lower()}-roster.csv" for t in sorted(teams)] + [
        PICKS_FILE, registry.REGISTRY_FILE, seed_store.DEFAULT_OUT, TRADING_BLOCK_FILE,
        TEAM_STATE_FILE, TRADE_EXCEPTIONS_FILE, TRANSACTIONS_FILE, *extra]
    before = {f: f.read_text() if f.exists() else None for f in files}
    try:
        yield
    except BaseException:
        with _state_lock, _trade_exc_lock:
            for f, text in before.items():
                try:
                    if (f.read_text() if f.exists() else None) == text:
                        continue
                    if text is None:
                        f.unlink()
                    else:
                        _atomic_write(f, text)
                except Exception:
                    # Keep going: one file that can't be put back mustn't
                    # stop the others.
                    logger.exception(f"trade rollback: could not restore {f.name}")
        raise


def _apply_trade(details: TradeIn, txn_date: str, info: dict,
                 txn_id: str | None = None) -> list[str]:
    """Write a trade. Not safe on its own if it fails partway: `apply_trade`
    holds the locks and puts the files back."""
    seen_players, seen_picks = _normalize_trade_assets(details)

    bios     = load_player_bios()
    team_map = _build_team_map()
    picks    = load_picks()
    pick_index = {(int(p["YEAR"]), int(p["ROUND"]), p["ORIG"].upper()): p for p in picks}
    conveyance_store = _load_conveyance_store_for_shadow_check()

    ownership_problems = _trade_leg_ownership_problems(
        details, bios, team_map, pick_index, conveyance_store)
    if ownership_problems:
        raise HTTPException(status_code=422, detail=ownership_problems[0])

    roster_moves: list[tuple[str, str, dict]] = []
    for xfer in details.transfers:
        for asset in xfer.assets:
            if asset.type == "player":
                path = DATA_DIR / f"{xfer.from_team.lower()}-roster.csv"
                headers, rows = read_csv(path)
                matching = [r for r in rows if r.get("SLUG", "").strip() == asset.slug]
                if matching:
                    roster_moves.append((xfer.from_team, xfer.to_team, headers, matching[0]))

    roster_cache: dict[str, tuple[list, list]] = {}
    for from_team, to_team, headers, row in roster_moves:
        if from_team not in roster_cache:
            path = DATA_DIR / f"{from_team.lower()}-roster.csv"
            roster_cache[from_team] = list(read_csv(path))
        if to_team not in roster_cache:
            path = DATA_DIR / f"{to_team.lower()}-roster.csv"
            roster_cache[to_team] = list(read_csv(path))

        src_hdrs, src_rows = roster_cache[from_team]
        dst_hdrs, dst_rows = roster_cache[to_team]
        roster_cache[from_team] = (src_hdrs, [r for r in src_rows if r.get("SLUG", "").strip() != row.get("SLUG")])
        dst_rows.append(row)
        roster_cache[to_team] = (dst_hdrs, dst_rows)

    # The § 2.1a charge each team carried going in: the hard-cap triggers below
    # judge where a team stood before the trade, and by then the rosters have
    # changed.
    charge_before = {
        t: _real_empty_roster_charge(
            _count_standard_roster(t, bios=bios), _season_for_date(txn_date),
            json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {})[1]
        for t in {m for x in details.transfers for m in (x.from_team, x.to_team)}}

    for team, (hdrs, rows) in roster_cache.items():
        write_csv(DATA_DIR / f"{team.lower()}-roster.csv", hdrs, rows)

    # The picks as they stood, for finding a swap partner's pick: OWNER changes
    # below as each asset is handled.
    picks_before = [dict(p) for p in picks]
    moved_claims: set[tuple] = set()
    lifted: set[tuple] = set()
    for xfer in details.transfers:
        for asset in xfer.assets:
            if asset.type == "pick":
                for p in picks:
                    if (int(p["YEAR"]) == asset.year and int(p["ROUND"]) == asset.round
                            and p["ORIG"].upper() == asset.orig):
                        pick_key = (asset.year, asset.round, asset.orig)
                        keeper = _ladder_keeper(asset, xfer.from_team, xfer.to_team)
                        if keeper is not None:
                            # The pick stays where it is; only its ladder changes.
                            lifted.add(pick_key)
                            _trade_ladder_protection(pick_key, xfer.from_team, xfer.to_team,
                                                     asset.protection, txn_id, txn_date)
                            if asset.protection is None:
                                p["PROTECTED"] = ""
                                p["OWNER"] = xfer.to_team
                                # The fallback picks go back to being plain picks.
                                fb = (keeper[0].get("fallback") or {}).get("picks") or []
                                _clear_structure_labels(picks, [pick_key] + [
                                    (f["year"], f["round"], f["orig"].upper()) for f in fb])
                            break
                        if asset.protection is not None:
                            p["PROTECTED"] = str(asset.protection)
                            _register_trade_protection(pick_key, xfer.from_team,
                                                       xfer.to_team, asset.protection,
                                                       txn_id=txn_id, txn_date=txn_date)
                        if asset.swap_with is not None:
                            p["SWAP_OWNER"] = asset.swap_with
                            _register_trade_swap(pick_key, xfer.to_team,
                                                 asset.swap_with, picks_before,
                                                 txn_id=txn_id, txn_date=txn_date)
                        # Two picks of one swap can be the same claim, which
                        # has already moved with the first.
                        claim = _shared_claim(asset, xfer.from_team, conveyance_store)
                        repeat = claim is not None and (xfer.from_team, claim) in moved_claims
                        moved_claims.add((xfer.from_team, claim))
                        if asset.protection is None and asset.swap_with is None and not repeat:
                            _handle_pick_retrade(pick_key, xfer.from_team,
                                                 xfer.to_team, conveyance_store,
                                                 leaf_id=asset.leaf_id,
                                                 txn_id=txn_id, txn_date=txn_date)
                        if asset.swap_with is None and _normalize_pick_bands(pick_key):
                            # One team now holds every band: no protection left.
                            p["PROTECTED"] = ""
                            _clear_structure_labels(picks, [pick_key], protection_only=True)
                        if asset.ladder_protect_top is not None:
                            fallback_tuples = [
                                (fb["year"], fb["round"], fb["orig"].upper())
                                for fb in (asset.ladder_fallback or [])
                            ]
                            _register_trade_ladder(pick_key, xfer.from_team,
                                                   xfer.to_team,
                                                   asset.ladder_protect_top,
                                                   fallback_tuples,
                                                   txn_id=txn_id, txn_date=txn_date)
                        p["OWNER"] = xfer.to_team
    for from_t, to_t, asset in _swap_assets(details):
        _register_pick_swap(asset, from_t, to_t, txn_id=txn_id, txn_date=txn_date)
    if seen_picks:
        unrecorded = _unrecorded_pick_problems(details, lifted, save_picks(picks))
        if unrecorded:
            logger.error(f"trade {txn_id}: picks not recorded: {unrecorded}")
            raise HTTPException(status_code=500, detail=(
                f"The trade's picks couldn't be recorded, so it wasn't applied: {unrecorded[0]}"))

    trade_removals: dict[str, set[str]] = {}
    for xfer in details.transfers:
        for asset in xfer.assets:
            if asset.type == "player":
                trade_removals.setdefault(xfer.from_team, set()).add(asset.slug)
    _scrub_trading_block(trade_removals, bios)

    # ── § 4.4 contagion: below-apron-2 aggregation hard-caps the team ──────────
    # Mirrors _validate_trade's aggregation check (per outgoing leg's salary
    # tested independently against total incoming) so the trigger condition
    # never drifts from what the validator already decided was legal.
    cur_season = _season_for_date(txn_date)
    _validation_bios = load_player_bios()
    _cap_levels = json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {}
    outgoing_sal, incoming_sal, out_players_map, in_players_map = _trade_flows(details, _validation_bios, cur_season)
    # § 4.2 minimum contract exception — mirrors _validate_trade's
    # matching_incoming dict so the contagion this actually sets in
    # team-state can never drift from what the validator judged legal.
    matching_incoming_sal = dict(incoming_sal)
    for _team, _slugs in in_players_map.items():
        for _slug in _slugs:
            if _is_exempt_minimum_contract(_slug, cur_season, _validation_bios):
                _sal = _parse_dollar((_validation_bios.get(_slug, {}).get("salaries") or {}).get(cur_season, ""))
                matching_incoming_sal[_team] = matching_incoming_sal.get(_team, 0) - _sal
    hard_cap_season = _trade_hard_cap_season(txn_date)
    contagion_teams = []
    for aggr_team, slugs in out_players_map.items():
        out = outgoing_sal.get(aggr_team, 0)
        inc = incoming_sal.get(aggr_team, 0)
        # Rosters were already written above, so these figures are post-trade,
        # and the match is judged on where the team stood before it. Back the
        # trade out, as the § 4.3 block below does. Until 2026-12-22 this block
        # didn't, so a team that crossed an apron or the cap in the trade was
        # tested against the wrong limit.
        before = _compute_team_salary(aggr_team, _validation_bios, cur_season) + out - inc
        before_ex_holds = (_compute_team_salary_ex_holds(aggr_team, _validation_bios, cur_season)
                           + out - inc + charge_before.get(aggr_team, 0))
        if _aggregating_legs(aggr_team, slugs, out, inc, matching_incoming_sal.get(aggr_team, 0),
                             before, before_ex_holds, _validation_bios, _cap_levels, cur_season):
            contagion_teams.append(aggr_team)

    if contagion_teams:
        with _state_lock:
            state = load_team_state()
            for aggr_team in contagion_teams:
                _set_state_hard_cap(state, aggr_team, hard_cap_season, "second_apron",
                                    f"Salary aggregation in trade (§ 4.4 contagion, {txn_date})", txn_id)
            save_team_state(state)

    # ── § 4.3 contagion: below-apron-1 trade with incoming > outgoing+$250K ──
    # Distinct from the § 4.4 block above, which only fires on salary
    # aggregation (2+ outgoing legs) and locks the looser Second Apron ceiling.
    # This is the general rule for ANY trade, including a straight one-for-one
    # swap: a team below the First Apron that takes on more than outgoing +
    # $250,000 is hard-capped at the First Apron for the rest of the season,
    # even though the trade is perfectly legal under standard § 4.2 tiered
    # matching. Salary an exception paid for is left out (NTMLE/TMLE/BAE have
    # their own trigger, a TPE has none; `_apron1_trigger_incoming`), and so are
    # teams whose incoming salary was genuinely absorbed via cap room (§ 4.2):
    # a plain cap-space acquisition never touches the apron in real NBA rules
    # either, so it gets the same carve-out as the named exceptions rather
    # than being treated as "ordinary matching that happened to clear."
    apron1 = _cap_levels.get(cur_season, {}).get("apron1")
    cap = _cap_levels.get(cur_season, {}).get("cap")
    apron1_contagion_teams = []
    if apron1 is not None:
        # Real incoming salary, not the matching figure: the § 4.2 minimum-
        # contract exemption is for matching only (same as _validate_trade).
        for team, inc in incoming_sal.items():
            out = outgoing_sal.get(team, 0)
            matched = _apron1_trigger_incoming(details, team, inc, in_players_map,
                                               _validation_bios, cur_season)
            if matched <= out + 250_000:
                continue
            # Rosters were already written above, so this figure is post-trade;
            # § 4.3 keys on where the team stood *before* it ("a team currently
            # below the First Apron"). Back the trade out to recover that.
            # Without this, the team the rule most targets — one that starts
            # below the apron and vaults over it by taking on salary — reads as
            # already-above and escapes the contagion lock entirely.
            post = _compute_team_salary_ex_holds(team, _validation_bios, cur_season)
            if post + out - inc + charge_before.get(team, 0) < apron1:
                post_with_holds = _compute_team_salary(team, _validation_bios, cur_season)
                before_with_holds = post_with_holds + out - inc
                if _cap_room_absorbed(before_with_holds, out, matched, cap):
                    continue
                apron1_contagion_teams.append(team)

    if apron1_contagion_teams:
        with _state_lock:
            state = load_team_state()
            for team in apron1_contagion_teams:
                _set_state_hard_cap(state, team, hard_cap_season, "first_apron",
                                    f"Trade incoming exceeds outgoing +$250K (§ 4.3 contagion, {txn_date})", txn_id)
            save_team_state(state)

    if details.exceptions or details.tpe_usage:
        cur_season = _season_for_date(txn_date)
        _, incoming, _, in_players = _trade_flows(details, bios, cur_season)

        if details.exceptions:
            with _state_lock:
                state = load_team_state()
                for team, exc_type in details.exceptions.items():
                    if not exc_type:
                        continue
                    team = team.upper()
                    inc = incoming.get(team, 0)
                    if inc <= 0:
                        continue
                    # Bill the exception only for what it actually absorbed —
                    # with exception_players set that's those players alone, not
                    # the team's whole incoming total (§ 4.2a). Same helper the
                    # validator used, so the checked amount is the billed amount.
                    inc, _matched, _err = _exception_absorption_split(
                        details, team, inc, in_players, bios, cur_season)
                    if inc <= 0:
                        continue
                    if team not in state:
                        state[team] = {}
                    ts = state[team].get(cur_season, dict(DEFAULT_SEASON_STATE))
                    # The usage is this season's; the hard cap can be next
                    # season's (§ 1.4), so it is set on its own below.
                    state[team][cur_season] = ts
                    if exc_type == "bae":
                        # Boolean-per-season, not a running balance like NTMLE/
                        # TMLE/Room — mirrors the BAE-signing bookkeeping in
                        # _apply_sign (§ 3.5), just triggered from a trade.
                        ts["bae_used"] = True
                        _set_state_hard_cap(state, team, hard_cap_season, "first_apron",
                                            f"BAE trade absorption ({txn_date})", txn_id)
                    else:
                        ts["mle_used"] = ts.get("mle_used", 0) + inc
                        # team_state stores the short form "room" — that's what
                        # _apply_sign writes and what PUT /api/team-state will
                        # accept (it rejects "room_exception" outright). Storing
                        # the raw payload key here left an unreadable value that
                        # every `== "room"` comparison then missed.
                        ts["mle_type"] = "room" if exc_type == "room_exception" else exc_type
                        if exc_type == "ntmle":
                            _set_state_hard_cap(state, team, hard_cap_season, "first_apron",
                                                f"NTMLE trade absorption ({txn_date})", txn_id)
                        elif exc_type == "tmle":
                            _set_state_hard_cap(state, team, hard_cap_season, "second_apron",
                                                f"TMLE trade absorption ({txn_date})", txn_id)
                save_team_state(state)

        if details.tpe_usage:
            with _trade_exc_lock:
                tpe_data = load_trade_exceptions()
                for team, tpe_id in details.tpe_usage.items():
                    if not tpe_id:
                        continue
                    team = team.upper()
                    inc = incoming.get(team, 0)
                    if inc <= 0:
                        continue
                    for e in tpe_data.get(team, []):
                        if e.get("id") == tpe_id:
                            e["remaining"] = max(0, e.get("remaining", 0) - inc)
                            break
                save_trade_exceptions(tpe_data)

    if details.is_sign_and_trade:
        if details.sign_and_trade_players:
            acquiring_teams = sorted({
                xfer.to_team for xfer in details.transfers
                if any(a.type == "player" and a.slug in details.sign_and_trade_players
                       for a in xfer.assets)
            })
        else:
            acquiring_teams = sorted({
                xfer.to_team for xfer in details.transfers
                if any(a.type == "player" for a in xfer.assets)
            })
        reason = (f"Sign-and-trade acquisition (txn {details.sign_and_trade_txn_id})"
                  if details.sign_and_trade_txn_id else f"Sign-and-trade acquisition ({txn_date})")
        with _state_lock:
            state = load_team_state()
            for team in acquiring_teams:
                _set_state_hard_cap(state, team, hard_cap_season, "first_apron", reason, txn_id)
            save_team_state(state)

    # ── § 4.1a: bank a Trade Exception for salary sent out and not matched ───
    # Follows the real CBA, where a TPE is a mechanism *for over-the-cap teams*.
    # A team with cap room absorbs the difference into that room instead (the
    # cap-room absorption path in _check_salary_matching), and sending salary
    # away simply gives it more room — banking an exception on top would let
    # the same space be spent twice. Cap position is measured exactly the way
    # cap-room absorption measures it: full team salary including FA holds,
    # against the plain Salary Cap. Rosters were already written above, so this
    # figure is the post-trade position, which is the one § 4.1a asks about.
    cap = _cap_levels.get(cur_season, {}).get("cap")
    if cap is not None:
        absorbed_teams = {t.upper() for t in (details.exceptions or {})} | {t.upper() for t in (details.tpe_usage or {})}
        banked: list[tuple[str, int]] = []
        for team in sorted(set(outgoing_sal) | set(incoming_sal)):
            out = outgoing_sal.get(team, 0)
            inc = incoming_sal.get(team, 0)
            # Cheap gate first so the roster/bio scan only runs for teams that
            # could actually bank something.
            if out <= inc or team in absorbed_teams:
                continue
            amount = _tpe_bankable(
                out, inc,
                _compute_team_salary(team, _validation_bios, cur_season),
                cap, used_exception=False,
            )
            if amount:
                banked.append((team, amount))
        if banked:
            try:
                acquired_dt = datetime.strptime(txn_date, "%Y-%m-%d")
            except ValueError:
                acquired_dt = datetime.now(timezone.utc)
            expires = (acquired_dt + timedelta(days=365)).strftime("%Y-%m-%d")
            with _trade_exc_lock:
                tpe_data = load_trade_exceptions()
                for team, amount in banked:
                    tpe_data.setdefault(team, []).append({
                        "id": uuid.uuid4().hex[:12],
                        "amount": amount,
                        "remaining": amount,
                        "acquired_date": txn_date,
                        "expires_date": expires,
                        "note": (f"Auto-banked from trade {txn_id}" if txn_id
                                 else f"Auto-banked from trade ({txn_date})"),
                        "txn_id": txn_id,
                    })
                save_trade_exceptions(tpe_data)
            log_write(info, "TXN trade — banked TPE: "
                            + ", ".join(f"{t} ${a:,}" for t, a in banked))

    teams = sorted({xfer.from_team for xfer in details.transfers} | {xfer.to_team for xfer in details.transfers})
    log_write(info, f"TXN trade — {' / '.join(teams)}: {len(seen_players)} players, {len(seen_picks)} picks")
    return teams


# ── Validation helpers ────────────────────────────────────────────────────────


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


TEAM_OPTION_NOTICES_FILE = DATA_DIR / "team-option-notices.json"


def _undecided_team_options(bios: dict) -> list[dict]:
    """Every team option on a roster still undecided, with its § 6.1 window:
    `{slug, team, year, kind, closes}`. `kind` is "rookie" or "other";
    `closes` is the last day it may be decided (None when unknown)."""
    team_map = _build_team_map()
    out = []
    for slug, bio in bios.items():
        if bio.get("retired"):
            continue
        team = team_map.get(slug)
        if not team:
            continue
        for year, tag in (bio.get("cap_holds") or {}).items():
            if tag != "TEAM_OPT":
                continue
            w = season_calendar.team_option_window(bio, year)
            out.append({"slug": slug, "team": team, "year": year, "kind": w["kind"], "closes": w["closes"]})
    return out


def sweep_team_options(now: Optional[datetime] = None) -> dict:
    """§ 6.1: team options not decided in their window are declined, across
    the board (league office, 2026-10-19). Run hourly by `sweep_team_options.py`.

    A rookie-scale option's window closes at the deadline (October 31, or the
    Monday after a weekend); every other team option's closes June 30.

    Reminders: one inbox message per team, at 48 hours and again at 24 hours
    before a window closes (league time), listing its undecided options. Each
    goes once per close date; `team-option-notices.json` remembers which went.
    After downtime, a run inside 24 hours sends only the 24-hour one.

    Declines: once a window has closed, every option in it still undecided is
    declined as a UFA hold and announced like an owner's own decline: ledger,
    the transactions embed relayed to #roster-log, #fa-news, and the team's
    inbox. Returns what it did, for the log."""
    now = now or datetime.now(LEAGUE_TZ)
    done = {"notices": [], "declined": []}
    undecided = _undecided_team_options(load_player_bios())

    # Reminders, per close date inside the next 48 hours.
    upcoming: dict[str, list[dict]] = {}
    for o in undecided:
        if o["closes"]:
            hours_left = (_close_end(o["closes"]) - now).total_seconds() / 3600
            if 0 < hours_left <= 48:
                upcoming.setdefault(o["closes"], []).append(o)
    if upcoming:
        sent = _load_json(TEAM_OPTION_NOTICES_FILE, {})
        bios = load_player_bios()
        for closes, opts in sorted(upcoming.items()):
            hours_left = (_close_end(closes) - now).total_seconds() / 3600
            mark = "24h" if hours_left <= 24 else "48h"
            mine = sent.setdefault(closes, {})
            if mark in mine:
                continue
            pretty = datetime.strptime(closes, "%Y-%m-%d").strftime("%A, %b %-d")
            left = "24 hours" if mark == "24h" else "48 hours"
            by_team: dict[str, list[dict]] = {}
            for o in opts:
                by_team.setdefault(o["team"], []).append(o)
            for team, mine_opts in sorted(by_team.items()):
                names = ", ".join(f"{_player_name(o['slug'], bios)} ({o['year']})"
                                  for o in sorted(mine_opts, key=lambda o: o["slug"]))
                inbox.notify_team(team, f"{left} left: team options are due by the end of {pretty}. "
                                        f"Still undecided: {names}. Anything not exercised by then is "
                                        f"declined automatically (§ 6.1).", link=f"/teams/{team}/")
                fo_hooks.team_options_due(team, left, pretty, mine_opts)
                done["notices"].append((mark, closes, team, len(mine_opts)))
            mine[mark] = now.isoformat()
            if mark == "24h":
                mine.setdefault("48h", mine["24h"])
        _save_json(TEAM_OPTION_NOTICES_FILE, sent)

    # Declines, for every window already closed.
    lapsed = [o for o in undecided if o["closes"] and now >= _close_end(o["closes"])]
    if not lapsed:
        return done
    info = {"name": "system"}
    txns = []
    cap_levels = json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {}
    with _txn_lock:
        bios = load_player_bios()
        for o in lapsed:
            if ((bios.get(o["slug"]) or {}).get("cap_holds") or {}).get(o["year"]) != "TEAM_OPT":
                continue  # decided since the list was read
            details = OptionDetails(player=o["slug"], decision="decline", option_type="TEAM_OPT",
                                    year=o["year"])
            # No one to ask whether he's above or below an EAPS nobody has
            # set, so answer from this season's average salary. The hold's
            # note records it as a placeholder.
            if _eaps_unset(o["year"], cap_levels):
                hold = _option_hold_preview(details, {"bios": bios, "cap_levels": cap_levels})
                if hold and hold["needs_eaps"] and hold["suggested"]:
                    details.eaps_assumption = hold["suggested"]
            try:
                applied = _apply_option(details, info)
            except HTTPException as e:
                # One player the sweep can't price mustn't hold up the rest;
                # he stays undecided and is retried next hour.
                done.setdefault("errors", []).append((o["slug"], o["year"], e.detail))
                continue
            what = "rookie-scale deadline" if o["kind"] == "rookie" else "June 30 close of its window"
            txn = {
                "id": secrets.token_hex(8),
                "type": "option",
                "date": league_today_str(),
                "created_by": "system",
                "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "description": f"Declined automatically: not exercised by the {o['closes']} {what} (§ 6.1)",
                "details": {**details.model_dump(), "team": applied, "_source": "auto_deadline"},
            }
            _append_transaction(txn)
            txns.append(txn)
            bios = load_player_bios()
    cur = _current_league_year()
    for txn in txns:
        d = txn["details"]
        notify_transaction(txn, relay_to_roster_log=True)
        announce_roster_move(txn)
        when = "now" if d["year"] == cur else "after this season"
        status = ("a free agent {when}, RFA-eligible: he becomes a restricted free agent only if you "
                  "extend a qualifying offer before July 1 (§ 3.1)" if d.get("cap_hold_type") == "RFA"
                  else "an unrestricted free agent {when} (§ 6.1)").format(when=when)
        inbox.notify_team(d["team"], f"{_player_name(d['player'], bios)}'s {d['year']} team option wasn't "
                                     f"exercised in its window, so it was declined. He becomes "
                                     f"{status}.", link=f"/teams/{d['team']}/")
        fo_hooks.team_option_declined(d["team"], d["player"], d["year"], status)
        done["declined"].append((d["team"], d["player"], d["year"]))
    return done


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


_BIRD_LEDGER_CACHE: dict = {"key": None, "index": {}}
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


# A backfilled match post: "have matched", "elect(ed) to match", "match the offer
# sheet". An offer post also says "match" ("have 48 hours to match the offer
# sheet", "a decision on whether to match") and must not hit.
_HISTORICAL_MATCH_RE = re.compile(
    r"\b(?:have|has)\s+matched\b|\belect(?:s|ed)?\s+to\s+match\b|"
    r"(?<!to )\bmatch(?:es)?\s+the\b[^.\n]*\boffer\b", re.I)
_HISTORICAL_MATCH_WINDOW_DAYS = 14


def _matched_historical_offer_ids(ledger: list[dict]) -> set[str]:
    """Ids of backfilled offer sheets another team matched.

    The backfill stores an offer sheet as a `sign` with the offering team, and
    the match as a second `sign` with the player's own team. The first one never
    happened: read as a signing it moves the player away and back, which
    restarts a § 3.8 clock that should have run on (Suggs, Bane, Cole Anthony
    and Aaron Wiggins all read too low until 2026-12-23).
    """
    signs: dict[str, list[tuple]] = {}
    for txn in ledger:
        details = txn.get("details") or {}
        if (txn.get("type") == "sign" and details.get("historical") and txn.get("date")
                and details.get("player") and details.get("team")):
            text = txn.get("description") or ""
            signs.setdefault(details["player"], []).append(
                (datetime.fromisoformat(txn["date"][:10]), details["team"].upper(), txn.get("id"),
                 bool(_HISTORICAL_MATCH_RE.search(text)), "offer sheet" in text.lower()))
    matched: set[str] = set()
    for entries in signs.values():
        for m_date, m_team, _, is_match, _ in entries:
            if not is_match:
                continue
            for o_date, o_team, o_id, o_is_match, is_offer in entries:
                if (is_offer and not o_is_match and o_team != m_team
                        and 0 <= (m_date - o_date).days <= _HISTORICAL_MATCH_WINDOW_DAYS):
                    matched.add(o_id)
    return matched


def _player_acquisition_index() -> dict[str, list[tuple]]:
    """Per-player acquisition timeline built from the transaction ledger, as
    ``{slug: [(date, kind, team), ...]}`` sorted by date, where `kind` is
    "sign" (starts a new tenure clock), "trade" (carries the clock to a new
    team), "release" (breaks it), "convert" (a two-way conversion: starts a
    new contract for `_contract_start`, never a Bird clock), "stash" (still
    unsigned, so no clock has started yet) or "extension" (§ 4.5 trade-freeze
    lookup only — see below).

    Cached against the ledger file's (mtime, size): the simulator revalidates
    on a 250ms debounce while the user types, and re-parsing a ~2MB
    transactions.json per keystroke is pure waste. Any write to the ledger
    changes mtime and invalidates this on the next read.

    `extension` entries are carried here *only* for
    `_check_extension_trade_restriction` (§ 4.5) to read — the spec's own
    recommendation is to extend this index rather than add a second ledger
    scan. This is safe for § 3.8 Bird tenure despite `extension` deliberately
    NOT being an acquisition event: `_bird_tenure`'s walk below branches only
    on "sign"/"draft"/"trade"/"release" and has no `else`, so an "extension"
    tuple sitting in the list is a complete no-op for it. Same for the D15
    attestation-contradiction scan in `_extension_frame`, which only matches
    "trade"/"release"/"sign". Verified by tests/test_bird_rights_tenure.py
    and tests/test_extensions.py, both green with this entry present.
    """
    try:
        st = TRANSACTIONS_FILE.stat()
        key = (st.st_mtime, st.st_size)
    except OSError:
        key = None
    if _BIRD_LEDGER_CACHE["key"] == key and key is not None:
        return _BIRD_LEDGER_CACHE["index"]

    index: dict[str, list[tuple]] = {}
    ledger = _load_transactions()
    # Offers indexed first so a decision can be resolved through its `offer_id`
    # rather than trusting the copies stored beside it.
    offers_by_id = {
        t["id"]: (t.get("details") or {})
        for t in ledger if t.get("type") == "offer_sheet" and t.get("id")
    }
    matched_offers = _matched_historical_offer_ids(ledger)
    for txn in ledger:
        date = txn.get("date")
        details = txn.get("details") or {}
        if not date or txn.get("id") in matched_offers:
            continue
        ttype = txn.get("type")
        if ttype in ("sign", "sign_pick"):
            # Historical (backfilled) signings count here. They carry player,
            # team and date — everything a tenure clock needs — even though
            # _append_historical deliberately never wrote them into the bio.
            if details.get("player") and details.get("team"):
                index.setdefault(details["player"], []).append((date, "sign", details["team"].upper()))
        elif ttype == "trade":
            for leg in details.get("transfers") or []:
                to_team = (leg.get("to_team") or "").upper()
                for asset in leg.get("assets") or []:
                    if asset.get("type") == "player" and asset.get("slug") and to_team:
                        index.setdefault(asset["slug"], []).append((date, "trade", to_team))
        elif ttype == "release":
            if details.get("player"):
                index.setdefault(details["player"], []).append((date, "release", (details.get("team") or "").upper()))
        elif ttype == "convert_twoway":
            # A new standard contract, so it starts `_contract_start`'s clock.
            # Never a "sign": the player doesn't change teams or reach free
            # agency, so § 3.8 tenure runs on and `_bird_tenure` skips it.
            if details.get("player") and details.get("team"):
                index.setdefault(details["player"], []).append((date, "convert", details["team"].upper()))
        elif ttype == "stash":
            if details.get("player"):
                index.setdefault(details["player"], []).append((date, "stash", (details.get("team") or "").upper()))
        elif ttype in ("offer_sheet", "offer_sheet_decision"):
            # A RESOLVED offer sheet is a signing, and § 3.8 has to see it. It
            # didn't until 2026-08-08, which silently stranded every player who
            # changed teams this way: Mark Williams read as terminal_team=MIN
            # (the team he left) with no rights on record for TOR, the team he
            # actually signed with on an unmatched offer. Only `not_matched`
            # moves a player, which is why the bug hid behind two matched sheets
            # that resolved correctly for unrelated reasons.
            #
            # A split decision is resolved through its `offer_id` rather than the
            # player/team copies stored alongside it — the offer is the record of
            # who was involved, and reading a denormalized copy is how these
            # things silently go stale (see the roster CSV's old OVR column).
            # A legacy combined entry carries `outcome` on itself; a bare offer
            # has none and is still pending, so it conveys nobody.
            src = details
            if ttype == "offer_sheet_decision" and details.get("offer_id"):
                src = {**(offers_by_id.get(details["offer_id"]) or {}),
                       "outcome": details.get("outcome")}
            player = src.get("player")
            if src.get("outcome") and player:
                signing_team = _offer_sheet_outcome_team(src)
                if signing_team:
                    # Matched: the incumbent re-signs their own free agent, which
                    # continues the clock (_bird_tenure treats a re-sign with the
                    # same terminal team as continuous). Not matched: a signing
                    # with a different team, which resets it. Both are "sign".
                    index.setdefault(player, []).append((date, "sign", signing_team))
        elif ttype == "extension":
            # Carried only for § 4.5's trade-freeze lookup (see this
            # function's docstring) — an "extension" kind is never a "sign",
            # so it cannot itself start, continue or reset a § 3.8 Bird
            # clock; every walker of this index still branches on
            # "sign"/"draft"/"trade"/"release" alone. `announced_date` is
            # what § 4.5's six-month clock actually runs from (not the
            # transaction date, which _apply_extension already treats as the
            # default when no separate announced_date was given).
            if details.get("player"):
                index.setdefault(details["player"], []).append(
                    (details.get("announced_date") or date, "extension", (details.get("team") or "").upper()))
        # `extension` deliberately never becomes a "sign"/"trade"/"release"
        # entry: it adds years to a live contract, the player never reaches
        # free agency, so § 3.8 tenure keeps accruing uninterrupted.
        # Committee-confirmed 2026-08-07. Treating it as one of those three
        # kinds "for completeness" would reset the Bird clock on every
        # extended player and silently downgrade their tier — see
        # docs/extensions.md. Same reasoning for `option`, `guarantee` and
        # `convert_twoway`: none of them break continuous service, and none
        # of them are carried in this index at all (only `extension` needed
        # a reason to be present here).

    for events in index.values():
        events.sort(key=lambda e: e[0])
    _BIRD_LEDGER_CACHE.update({"key": key, "index": index})
    return index


def _bird_tenure(slug: str, team: str, season: str, bio: dict) -> dict:
    """§ 3.8 continuous-service tenure with `team` as of `season`, derived from
    the transaction ledger.

    Returns ``{tier, seasons, basis, evidence, terminal_team}`` where `basis`
    is "ledger" (an acquisition event was found), "draft" (no event, but the
    bio names a drafting team and year) or "unknown" (neither).

    Rights accrue from the most recent **free-agent signing** and carry
    through trades — § 6.2 recognises holding "Bird Rights with the team via
    trade", matching the real CBA — so a trade moves the clock to the new
    team rather than restarting it. A release breaks the chain; the next
    signing starts a fresh one.

    **"unknown" is not Non-QVFA.** A player with no recorded acquisition is
    usually a long-tenured legacy player, i.e. the most likely QVFA of all;
    defaulting them to Non-Bird would invert the truth. Callers must treat
    unknown as "can't say", never as a low tier.
    """
    team = team.upper()
    events = list(_player_acquisition_index().get(slug, []))

    # The draft is an acquisition too, and for a player who has never reached
    # free agency it's the *only* one — so it seeds the timeline rather than
    # acting as a separate fallback. Merging it in (instead of consulting it
    # only when no events exist) is what lets a drafted-then-traded player
    # resolve to the team that actually holds them now.
    d_team, d_year = bio.get("draft_team"), bio.get("draft_year")
    if d_team and d_year:
        events.append((f"{int(d_year)}-{_OFFSEASON_START}", "draft", str(d_team).upper()))
    events.sort(key=lambda e: e[0])

    start_season: Optional[str] = None
    terminal: Optional[str] = None
    basis = "unknown"
    evidence = ""
    # Drafted but not under contract. § 3.8 counts service, so holding a
    # player's draft rights builds none: a stashed pick's clock starts at the
    # first signing, not the draft.
    unsigned = False
    for date, kind, ev_team in events:
        if kind == "stash":
            unsigned = True
        elif kind in ("sign", "draft"):
            if terminal == ev_team and start_season is not None and not unsigned:
                # Re-signing with your own team CONTINUES the clock. § 3.8 is
                # explicitly about "a team re-signing their own free agents",
                # and rights accrue while the player "remains with the same
                # team" — the disqualifier is "signing as a free agent" with
                # *someone else*. Treating every signing as a reset would mean
                # no player could ever use Bird rights twice, which is the
                # whole mechanism.
                evidence += f", re-signed with {ev_team} on {date}"
            else:
                start_season, terminal = _signing_season_of(date), ev_team
                basis = "ledger" if kind == "sign" else "draft"
                evidence = (f"signed with {ev_team} on {date}" if kind == "sign"
                            else f"drafted by {ev_team} in {date[:4]}")
                unsigned = False
        elif kind == "trade":
            if terminal is not None:
                terminal = ev_team      # clock start unchanged — rights travel (§ 6.2)
                evidence += f", traded to {ev_team} on {date}"
            else:
                # No origin event on file (the player's first signing predates
                # the ledger). The acquiring team still inherits whatever the
                # player had accrued, so time since the trade is a *lower
                # bound* on tenure, never the whole of it. Tracked as its own
                # basis because a floor can only ever support a warning —
                # erroring on it would fail a team for tenure we simply can't
                # see. See _check_bird_rights_declaration.
                start_season, terminal, basis = _season_start_of(date), ev_team, "trade_floor"
                evidence = f"acquired by trade on {date}; no earlier record on file"
        elif kind == "release":
            start_season, terminal = None, None
            evidence = f"released on {date}"

    if start_season is None:
        return {"tier": None, "seasons": None, "basis": "unknown",
                "evidence": evidence or "no signing, trade or draft record on file",
                "terminal_team": None}

    if terminal != team:
        return {"tier": None, "seasons": None, "basis": basis,
                "evidence": evidence or "no acquisition by this team on record",
                "terminal_team": terminal}

    seasons = max(0, _season_start(season) - _season_start(start_season))
    if unsigned or bio.get("type") == "draft-rights":
        seasons = 0
        evidence += ", not signed yet"
    tier = "QVFA" if seasons >= 3 else "EQVFA" if seasons >= 2 else "Non-QVFA"
    return {"tier": tier, "seasons": seasons, "basis": basis,
            "evidence": evidence, "terminal_team": terminal}


def _contract_start(slug: str, team: str, bio: dict) -> dict:
    """League year the player's current contract began, for § 6.2 rules 1-2
    (poext-extension-pipeline.md § 2.3): the latest signing, two-way
    conversion or draft, carried through trades. Same ledger index and draft
    seed as `_bird_tenure`, one difference: every signing starts a new
    contract, a re-signing with the same team included. An extension is not
    a signing; it extends the contract it sits on.

    Returns ``{season, basis, evidence}``; `basis` is "ledger", "draft",
    "trade_floor" (traded with no earlier record, so the start is a lower
    bound) or "unknown". `season` is None unless the walk ends on `team`.
    """
    team = team.upper()
    events = list(_player_acquisition_index().get(slug, []))
    d_team, d_year = bio.get("draft_team"), bio.get("draft_year")
    if d_team and d_year:
        events.append((f"{int(d_year)}-{_OFFSEASON_START}", "draft", str(d_team).upper()))
    events.sort(key=lambda e: e[0])

    start_season: Optional[str] = None
    terminal: Optional[str] = None
    basis = "unknown"
    evidence = ""
    for date, kind, ev_team in events:
        if kind in ("sign", "convert", "draft"):
            start_season, terminal = _signing_season_of(date), ev_team
            basis = "draft" if kind == "draft" else "ledger"
            evidence = {"sign": f"signed with {ev_team} on {date}",
                        "convert": f"converted to a standard deal by {ev_team} on {date}",
                        "draft": f"drafted by {ev_team} in {date[:4]}"}[kind]
        elif kind == "trade":
            if terminal is None:
                start_season, basis = _season_start_of(date), "trade_floor"
                evidence = f"acquired by trade on {date}; no earlier record on file"
            else:
                evidence += f", traded to {ev_team} on {date}"
            terminal = ev_team
        elif kind == "release":
            start_season, terminal, basis = None, None, "unknown"
            evidence = f"released on {date}"

    if bio.get("type") == "draft-rights":
        return {"season": None, "basis": "unknown",
                "evidence": evidence + ", not signed yet" if evidence else "not signed yet"}
    if start_season is None or terminal != team:
        return {"season": None, "basis": basis,
                "evidence": evidence or "no signing, trade or draft record on file"}
    return {"season": start_season, "basis": basis, "evidence": evidence}


_BIRD_TIER_RANK = {"Non-QVFA": 0, "EQVFA": 1, "QVFA": 2}


def _check_bird_rights_declaration(player: str, team: str, declared: Optional[str],
                                   season: str, bios: dict,
                                   method: Optional[str] = None) -> Optional[CheckResult]:
    """§ 3.8: the declared Bird tier must not claim more tenure than the
    ledger supports, and a Bird-funded signing must be of the team's *own*
    free agent.

    Only **over-declaration** is an error, and that asymmetry is deliberate:
    a gap in the backfilled ledger (a signing that was never entered) can only
    make derived tenure look *longer*, never shorter — the most recent signing
    we can see is an older one. So "declared above derived" can't be produced
    by missing data, which makes it safe to block on even though the ledger is
    known to be incomplete. Under-declaring is a team giving up rights it may
    hold; that's their business, not a violation.

    `method` is consulted so that signing_method="bird_rights" is covered even
    when no tier is declared. That combination previously bypassed validation
    entirely: `_check_signing_method_funding` returns early for any method
    outside the cap-space/MLE family, so Bird was an unchecked path to sign
    over the cap while also unlocking § 3.13's 8% raise ceiling.
    """
    bird_funded = (method == "bird_rights")
    if not declared and not bird_funded:
        return None
    check_name = "bird_rights_tenure"

    # An unrecognised tier is refused here rather than indexed into
    # _BIRD_TIER_RANK below, where it used to raise a bare KeyError and turn
    # the whole request into a 500 (`bird_rights_type` is an unconstrained
    # Optional[str] on four different request models, and is also read back off
    # stored FA offers, so no amount of model-level typing covers every path).
    # Refusing beats defaulting: silently treating an unknown string as "no
    # declaration" would let a typo skip the over-declaration check entirely,
    # which is the one thing this function exists to catch.
    if declared and declared not in _BIRD_TIER_RANK:
        return CheckResult(
            check=check_name, passed=False, level="error",
            message=(
                f"Unrecognised Bird tier {declared!r}. § 3.8 tiers are "
                f"{', '.join(sorted(_BIRD_TIER_RANK))} — Full Bird is QVFA (3+ seasons), "
                f"Early Bird is EQVFA (2), otherwise Non-QVFA."
            ),
        )

    t = _bird_tenure(player, team, season, bios.get(player, {}) or {})

    # Bird Rights re-sign a team's OWN free agent (§ 3.8). If the ledger
    # positively places the player elsewhere, that's not a Bird signing at
    # all — distinct from merely having no record, handled below.
    if bird_funded and t["tier"] is None and t["terminal_team"] and t["terminal_team"] != team.upper():
        return CheckResult(
            check=check_name, passed=False, level="error",
            message=(
                f"{team} cannot use Bird Rights for this player — Bird Rights re-sign a team's own "
                f"free agent, and the ledger has them with {t['terminal_team']} ({t['evidence']}). "
                f"Use cap space, an exception, or the minimum (§ 3.8)."
            ),
        )

    subject = declared or "Bird Rights funding"
    if t["tier"] is None:
        return CheckResult(
            check=check_name, passed=False, level="warning",
            message=(
                f"{subject} is self-declared and couldn't be verified for this player with "
                f"{team} ({t['evidence']}). § 3.8 tenure is unconfirmed — check it by hand."
            ),
        )
    if declared and _BIRD_TIER_RANK[declared] > _BIRD_TIER_RANK[t["tier"]]:
        # A trade-floor tenure is a lower bound, so exceeding it isn't proof of
        # anything — the unseen accrual it inherited could well justify the
        # declaration. Report the floor and let a human judge.
        if t["basis"] == "trade_floor":
            return CheckResult(
                check=check_name, passed=False, level="warning",
                message=(
                    f"{declared} can't be confirmed: {team} has at least {t['seasons']} season(s) "
                    f"with this player ({t['evidence']}), which alone supports only {t['tier']}. "
                    f"Tenure inherited through the trade may still justify {declared} — verify by hand."
                ),
            )
        return CheckResult(
            check=check_name, passed=False, level="error",
            message=(
                f"Declared {declared}, but {team} has only {t['seasons']} prior season(s) of "
                f"continuous service with this player ({t['evidence']}) — that is {t['tier']} "
                f"under § 3.8. Full Bird (QVFA) needs 3+, Early Bird (EQVFA) needs 2."
            ),
        )
    return CheckResult(
        check=check_name, passed=True,
        message=(
            f"{subject} is consistent with {t['seasons']} prior season(s) of continuous service "
            f"with {team} ({t['evidence']})."
        ),
    )


def _derive_bird_tier(bio: dict, team: str, hold_season: str, slug: Optional[str] = None) -> str:
    """§ 3.8 Bird tier, best-effort, as a default for when the submitter
    doesn't pass an explicit bird_rights_type/bird_tier. An explicit value
    always wins over this.

    Prefers the transaction ledger (`_bird_tenure`) when `slug` is known,
    since that sees backfilled history and trade continuity. Falls back to
    scanning the bio's own `contracts` entries — which only the apply path
    ever appends to, and which is empty for ~95% of players — so this is
    strictly more informed than the old bio-only scan, never less.
    """
    if slug:
        t = _bird_tenure(slug, team, hold_season, bio)
        if t["tier"]:
            return t["tier"]

    season_team: dict[str, str] = {}
    for c in bio.get("contracts") or []:
        c_team = c.get("team")
        for yr in (c.get("salaries") or {}).keys():
            season_team[yr] = c_team
    tenure = 0
    yr = hold_season
    while True:
        yr = _season_shift(yr, -1)
        if season_team.get(yr) == team:
            tenure += 1
        else:
            break
    if tenure >= 3:
        return "QVFA"
    if tenure >= 2:
        return "EQVFA"
    return "Non-QVFA"


def _hold_bird_tier(bio: dict, team: str, season: str, slug: Optional[str],
                    signing_tier: Optional[str]) -> str:
    """§ 3.8 tier a trailing § 3.10 hold carries in `season`, the offseason
    after the deal just signed ends.

    `signing_tier` is the tier the deal was *signed* with: the player's
    tenure at signing, not at the hold. Until 2026-10-26 it was copied
    straight onto the hold, so a player re-signed on Early Bird kept Early
    Bird after two more years with the team: Dadiet's and Bruce Brown's 28-29
    holds were priced at 130% instead of Full Bird's 190%.

    The tier is the higher of the tenure derived for `season` and the floor
    the signing tier implies: its minimum seasons (§ 3.8) plus the new deal's
    own years. The floor only matters where tenure can't be derived, since a
    declared tier above the derived one is blocked at submit.
    """
    derived = _derive_bird_tier(bio, team, season, slug)
    if not signing_tier:
        return derived
    deal = ((bio.get("contracts") or [None])[-1] or {}).get("salaries") or {}
    years = sum(1 for yr in deal if _season_start(yr) < _season_start(season))
    floor_seasons = {"QVFA": 3, "EQVFA": 2}.get(signing_tier, 0) + years
    floor = "QVFA" if floor_seasons >= 3 else "EQVFA" if floor_seasons >= 2 else "Non-QVFA"
    return max(derived, floor, key=lambda t: _BIRD_TIER_RANK.get(t, 0))


def _autofill_fa_hold_amounts(
    bio: dict,
    team: str,
    cap_holds: dict,
    explicit_salaries: dict,
    cap_levels: dict,
    bird_rights_type: Optional[str] = None,
    eaps_assumption: Optional[str] = None,
    slug: Optional[str] = None,
    signing_method: Optional[str] = None,
) -> dict:
    """Fills in a dollar figure in bio['salaries'] for any UFA/RFA season in
    `cap_holds` that `explicit_salaries` (the just-submitted contract's own
    salaries dict) didn't already price — the trailing free-agent hold a
    contract rolls into once it ends (§ 3.10). Mutates bio['salaries'] in
    place. Returns {season: note} for any season whose figure rests on an
    eaps_assumption placeholder, for the caller to mirror into
    bio['cap_hold_notes'].

    `signing_method` is the contract the hold follows. It defaults to the
    last entry in bio['contracts'], which every apply path appends before
    calling this. A minimum contract's hold is the minimum, not a Bird-tier
    percentage (§ 3.10's "Coming off a minimum contract" row) — until
    2026-09-24 it went through the percentage, which put Sam Hauser's
    28-29 hold at $6.1M instead of $2.7M.
    """
    notes = {}
    salaries = bio.get("salaries") or {}
    contracts = bio.get("contracts") or []
    if signing_method is None and contracts:
        signing_method = contracts[-1].get("signing_method")
    for season, hold_type in (cap_holds or {}).items():
        if hold_type not in ("UFA", "RFA"):
            continue
        tier = _hold_bird_tier(bio, team, season, slug, bird_rights_type)
        bio["bird_tiers"] = {**(bio.get("bird_tiers") or {}), season: tier}
        if season in explicit_salaries:
            continue
        prev_salary = salaries.get(_season_shift(season, -1))
        if not prev_salary:
            continue  # nothing to base a hold on — e.g. incomplete backfilled history
        if signing_method == "minimum":
            amount = _minimum_contract_hold(bio, season, cap_levels)
            if amount is None:
                salaries.pop(season, None)
                notes[season] = (f"coming off a minimum contract — priced once {season}'s "
                                 f"minimum salary scale is set (§ 3.10)")
            else:
                salaries[season] = f"${amount:,}"
            continue
        min_amt = _rookie_min_salary(season, cap_levels) or None
        max_amt = _max_salary(bio, season, cap_levels)
        amount, note = _compute_fa_hold_amount(
            prev_salary, tier, season, cap_levels, eaps_assumption, min_amt, max_amt,
        )
        salaries[season] = f"${amount:,}"
        if note:
            notes[season] = note
    bio["salaries"] = salaries
    return notes


def _preview_fa_hold(
    bio: dict,
    team: str,
    contract,
    cap_levels: dict,
    bird_rights_type: Optional[str] = None,
    eaps_assumption: Optional[str] = None,
    slug: Optional[str] = None,
    signing_method: Optional[str] = None,
) -> Optional[dict]:
    """Price the § 3.10 trailing free-agent hold a *proposed* contract rolls
    into, without applying anything — so a team building a deal can watch the
    figure move instead of being told the office will work it out later.

    Runs `_autofill_fa_hold_amounts` against a throwaway copy of the bio with
    the proposed salaries merged in, so the previewed number comes from the
    exact code path that will write it at signing time rather than a parallel
    reimplementation. Returns None when the contract carries no trailing hold.

    Never raises: `_compute_fa_hold_amount` 422s on a Full Bird hold whose
    season has no EAPS on file and no assumption supplied, which is a normal
    intermediate state in a form that revalidates on every keystroke. That
    becomes `needs_eaps`, not a failed request.

    `probe["contracts"]` gets the proposed deal appended before tier is
    derived — mirroring `_apply_sign`/`_apply_sign_pick`/`_apply_convert_twoway`,
    which append the just-signed contract to `bio["contracts"]` *before*
    calling `_autofill_fa_hold_amounts`, specifically so a multi-year deal's
    own years count toward the tenure its trailing hold prices (a player who
    signs a 3-year deal will, by the hold season, actually have played those
    3 years). Preview used to derive tier from the bio as it stood *before*
    the deal — under-counting tenure relative to what apply would see, so a
    signing could preview as e.g. Non-QVFA (no EAPS needed, field hidden,
    verdict green) and then 422 at submit demanding an eaps_assumption the
    form never asked for, because apply's `_derive_bird_tier` fallback saw
    the deal's own years and read QVFA. Only the fallback path (no ledger
    acquisition record) was ever exposed to this — `_bird_tenure` derives
    tenure from real elapsed calendar time and was never affected — but nothing
    about `slug`/ledger completeness is known to the caller building a preview,
    so this must mirror the apply-time bio unconditionally to guarantee parity.
    """
    explicit = contract.salaries or {}
    holds = {s: t for s, t in (contract.cap_holds or {}).items()
             if t in ("UFA", "RFA") and s not in explicit}
    if not holds:
        return None
    season = sorted(holds)[0]

    probe = {**bio, "salaries": {**(bio.get("salaries") or {}), **explicit},
              "contracts": (bio.get("contracts") or []) + [{
                  "team": team, "salaries": explicit, "signing_method": signing_method,
                  "cap_holds": contract.cap_holds or {},
                  "years_experience": getattr(contract, "years_experience", None)}]}
    tier = _hold_bird_tier(probe, team, season, slug, bird_rights_type)
    out = {"season": season, "type": holds[season], "bird_tier": tier,
           "amount": None, "needs_eaps": False, "note": None}

    out["prior_salary"] = _parse_dollar(probe["salaries"].get(_season_shift(season, -1), "")) or None
    if not out["prior_salary"]:
        out["note"] = (f"no {_season_shift(season, -1)} salary on file to base the hold on "
                       "— the office will price it by hand")
        return out
    try:
        notes = _autofill_fa_hold_amounts(
            probe, team, {season: holds[season]}, explicit, cap_levels,
            bird_rights_type=bird_rights_type, eaps_assumption=eaps_assumption, slug=slug,
            signing_method=signing_method,
        )
    except HTTPException:
        out["needs_eaps"] = True
        return out
    out["amount"] = _parse_dollar(probe["salaries"].get(season, "")) or None
    out["note"] = notes.get(season)
    return out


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


def _trade_hard_cap_season(txn_date: str) -> str:
    """The season a hard cap triggered by a trade on `txn_date` applies to
    (§ 1.4). After the last regular-season game and before the league year
    turns over, that is the following season. With no schedule on file it is
    the trade's own season."""
    season = _season_for_date(txn_date)
    bounds = season_calendar.regular_season_bounds(season)
    return _season_shift(season, 1) if bounds and txn_date > bounds[1] else season


def _set_state_hard_cap(state: dict, team: str, season: str, level: str, reason: str,
                        txn_id: Optional[str]) -> None:
    """Hard-cap `team` for `season` in a loaded team-state, never loosening it."""
    ts = state.setdefault(team, {}).setdefault(season, dict(DEFAULT_SEASON_STATE))
    _maybe_set_hard_cap(ts, level, reason, txn_id=txn_id)


def _aggregating_legs(team: str, out_slugs: list, outgoing: int, incoming: int, match_incoming: int,
                      salary_before: int, ex_holds_before: int, bios: dict,
                      cap_levels: dict, season: str) -> list[str]:
    """§ 4.4: the outgoing players whose own salary doesn't match the incoming
    total, when a team sends out two or more. Empty means no aggregation.

    The salary figures are the team's *before* the trade. `match_incoming`
    leaves out § 4.2's exempt minimum contracts; `incoming` is everything that
    lands. A trade absorbed with cap room matches nothing, so it aggregates
    nothing (§ 1.4). Shared by `_validate_trade` and `_apply_trade` so the
    hard cap that gets set is the one the check warned about."""
    if len(out_slugs) < 2 or match_incoming <= 0:
        return []
    if _cap_room_absorbed(salary_before, outgoing, incoming, cap_levels.get(season, {}).get("cap")):
        return []
    failing = []
    for slug in out_slugs:
        leg = _parse_dollar((bios.get(slug, {}).get("salaries") or {}).get(season, ""))
        result = _check_salary_matching(team, leg, match_incoming, salary_before, cap_levels, season,
                                        team_salary_ex_holds_before=ex_holds_before)
        if result is not None and not result.passed:
            failing.append(slug)
    return sorted(failing)


def _check_salary_matching(
    team: str,
    outgoing: int,
    incoming: int,
    team_salary_before: int,
    cap_levels: dict,
    season: str,
    exception_type: Optional[str] = None,
    team_state: Optional[dict] = None,
    team_salary_ex_holds_before: Optional[int] = None,
    bios: Optional[dict] = None,
) -> Optional[CheckResult]:
    cl = cap_levels.get(season, {})
    ex_holds = team_salary_ex_holds_before if team_salary_ex_holds_before is not None else team_salary_before

    if exception_type:
        return _check_exception_absorption(team, incoming, exception_type, team_salary_before,
                                            ex_holds, cl, team_state, season, bios=bios)

    if incoming <= outgoing:
        return None

    apron1 = cl.get("apron1")
    if apron1 is None:
        return None

    # ── Cap-room absorption ─────────────────────────────────────────────────
    # A team below the Salary Cap can absorb an incoming player using its own
    # cap room instead of matching salary — this is evaluated live, off the
    # team's actual room at the moment of the trade. Being under the cap is
    # also exactly why such a team banks no Trade Exception when it sends out
    # more than it takes back (§ 4.1a): the room already absorbs the
    # difference, so this path and a banked TPE are mutually exclusive.
    cap = cl.get("cap")
    if _cap_room_absorbed(team_salary_before, outgoing, incoming, cap):
        projected = team_salary_before - outgoing + incoming
        return CheckResult(
            check=f"salary_matching_{team.lower()}",
            passed=True,
            message=(
                f"{team} is below the Cap (${team_salary_before:,} < ${cap:,}) and stays "
                f"at/below it after the trade (${projected:,}) — absorbed via cap room, "
                "no salary match required."
            ),
        )

    if ex_holds >= apron1:
        limit = outgoing + 250_000
        if incoming > limit:
            over = incoming - limit
            return CheckResult(
                check=f"salary_matching_{team.lower()}",
                passed=False,
                level="error",
                message=(
                    f"{team} is at/above the First Apron (§ 4.3) — incoming salary "
                    f"${incoming:,} exceeds outgoing + $250K limit of ${limit:,} "
                    f"by ${over:,}."
                ),
            )
    else:
        limit = _salary_match_limit(outgoing, cap)
        if incoming > limit:
            over = incoming - limit
            return CheckResult(
                check=f"salary_matching_{team.lower()}",
                passed=False,
                level="error",
                message=(
                    f"{team} salary matching failed (§ 4.2) — incoming ${incoming:,} "
                    f"exceeds the tier limit of ${limit:,} "
                    f"for outgoing salary of ${outgoing:,}. Overage: ${over:,}."
                ),
            )
    return None


# ── Per-type validators ───────────────────────────────────────────────────────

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


def _signing_length_check(team: str, method: Optional[str], contract, books: SigningBooks,
                          season: str, ctx: dict) -> Optional[CheckResult]:
    """`_check_exception_length`, off the figures the funding check used."""
    return _check_exception_length(
        team, method, contract, get_season_state(ctx["team_state"] or {}, team, season),
        books.funding_base, books.funding_base_ex_holds, ctx["cap_levels"].get(season, {}))


def _check_rfa_outside_signing(player: str, team: str, bios: dict, season: str) -> Optional[CheckResult]:
    """§ 3.15: another team's restricted free agent can't be signed outright.
    It has to be an offer sheet, so his team gets its chance to match.

    Only the office's own sign path runs this (`ctx["office_sign"]`). An FA
    offer through the PDC is scored by `_validate_sign` too, and is legal: the
    PDC writes a rival's winning offer as an offer sheet. A sign-and-trade is
    his own team signing him."""
    holder = _build_team_map().get(player)
    if not holder or holder == team:
        return None
    if not _rfa_eligibility(player, bios, season)[0]:
        return None
    name = _display_name((bios.get(player) or {}).get("name") or player)
    return CheckResult(
        check="rfa_outside_signing", passed=False, level="error",
        message=(f"{name} is {holder}'s restricted free agent, so {team} can't sign him outright. "
                 f"Enter it as an offer sheet, which gives {holder} the right to match (§ 3.15)."),
    )


def _validate_sign(details: SignDetails, ctx: dict) -> list[CheckResult]:
    checks = []
    bios = ctx["bios"]; season = ctx["cur_season"]
    team = details.team.upper()

    # Surfaced in the office's live rubric before submit — _apply_sign hard-
    # rejects this too, but that's a 422 after the fact. An empty contract
    # used to score every other check as a vacuous pass (minimum_salary
    # included, since its loop has nothing to iterate), reading all-green for
    # a signing that added no salary year at all.
    if not details.contract.salaries:
        checks.append(CheckResult(
            check="contract_has_salary_years", passed=False, level="error",
            message="This contract has no salary years — nothing would actually be signed. Add at least one season.",
        ))

    books = _signing_books(team, details.player, details.contract.salaries, bios, season,
                           ctx["cap_levels"], two_way=details.contract.type == "two-way")
    apron_salary, new_sal = books.funding_base_ex_holds, books.new_sal
    projected_ex_holds = books.projected_ex_holds
    # Both the apron-triggered hard cap and the league-wide Hard Cap (§ 1.3)
    # are computed on the ex-holds figure — a free-agent hold isn't an active
    # player salary. A two-way sits outside Team Salary entirely (§ 2.2), so
    # with new_sal == 0 this would otherwise just report whatever hard-cap
    # breach already existed before the signing, worded as if the two-way
    # caused it.
    if details.contract.type != "two-way":
        r = _hard_cap_check(team, projected_ex_holds, season,
                            ctx["team_state"], ctx["cap_levels"])
        if r:
            checks.append(r)
        r = _universal_hard_cap_check(team, projected_ex_holds, season, ctx["cap_levels"])
        if r:
            checks.append(r)

    if details.signing_method == "bae":
        cl = ctx["cap_levels"].get(season, {})
        r = _check_bae_eligibility(team, apron_salary, cl, ctx["team_state"], season)
        if r:
            checks.append(r)

    # § 3.1–§ 3.6: the declared funding method must actually be available.
    # Cap room is measured with holds included (§ 3.10), net of the signee's own
    # hold — the contract replaces that hold rather than stacking on it.
    # `other_holds` (free-agent holds still on the books for other players) is
    # passed because the league sheet routinely runs ahead of this ledger, so a
    # team that has really renounced its way to cap room can read as
    # capped-out here — say so instead of only reporting no room (DET/Gordon
    # 2026-07-26: five renounces applied on the sheet, never entered, made a
    # legal cap-space signing look like it had no funding method at all).
    r = _check_signing_method_funding(
        team, details.signing_method, new_sal,
        books.funding_base,
        books.funding_base_ex_holds, season, ctx["cap_levels"], ctx["team_state"],
        unrenounced_holds=books.other_holds, bios=bios,
    )
    if r:
        checks.append(r)
    r = _signing_length_check(team, details.signing_method, details.contract, books, season, ctx)
    if r:
        checks.append(r)

    if ctx.get("office_sign"):
        r = _check_rfa_outside_signing(details.player, team, bios, season)
        if r:
            checks.append(r)

    # ── § 1.5.2: no mid-season buyout signings above the NTMLE ───────────────
    # Only bars teams already at or above the First Apron. Below it the signing
    # is legal and instead triggers the Row D hard cap, applied in _apply_sign.
    # Validation runs before the bio is rewritten, so the player's stored
    # season salary is still the terminated contract's figure.
    apron1_sign = ctx["cap_levels"].get(season, {}).get("apron1")
    if apron1_sign is not None and apron_salary >= apron1_sign:
        buyout_salary = _buyout_salary_above_ntmle(
            details.player, ctx.get("txn_date") or "9999-12-31", season, ctx["cap_levels"],
            str((bios.get(details.player, {}).get("salaries") or {}).get(season, "") or ""),
        )
        if buyout_salary:
            ntmle_amt = ctx["cap_levels"].get(season, {}).get("ntmle_amount", 0)
            checks.append(CheckResult(
                check=f"buyout_signing_{team.lower()}",
                passed=False,
                level="error",
                message=(
                    f"{team} is at/above the First Apron (${apron_salary:,} ≥ "
                    f"${apron1_sign:,}) and may not sign a player waived this season whose "
                    f"terminated contract paid ${buyout_salary:,}, above the full NTMLE of "
                    f"${ntmle_amt:,} (§ 1.5.2)."
                ),
            ))

    release_checks, releases = _signing_release_checks(team, details.releases, details.player, bios, season)
    checks.extend(release_checks)
    rel_std, rel_tw = _released_counts(releases, bios)
    if details.contract.type != "two-way":
        r = _roster_size_check(
            team, _count_standard_roster(team, excluding=details.player) + 1 - rel_std, "signing",
            ctx.get("txn_date"))
        if r:
            checks.append(r)
    else:
        # § 2.2. The standard check is skipped above because two-ways sit outside
        # the 15 — but "outside the 15" was being read as "outside every limit",
        # and their own three-slot cap went unenforced on both the offer path and
        # the office's submit path.
        r = _two_way_slot_check(
            team, _count_two_way_roster(team, excluding=details.player) + 1 - rel_tw, "signing")
        if r:
            checks.append(r)
        checks.extend(_check_two_way_terms(details.contract, details.player, team,
                                           bios.get(details.player) or {}, season))

    r = _check_signing_method_declared(team, details.signing_method, details.contract.type)
    if r:
        checks.append(r)

    # § 3.8. Runs before the raise check below, because declaring a Bird tier
    # is what unlocks the 8% raise ceiling — an unsupported declaration buys
    # both the funding path and the looser ladder.
    r = _check_bird_rights_declaration(details.player, team, details.bird_rights_type, season, bios,
                                       method=details.signing_method)
    if r:
        checks.append(r)

    bird_pct = details.bird_rights_type in ("QVFA", "EQVFA")
    r = _check_contract_raises(details.contract, bird_pct=bird_pct, cur_season=season,
                               bio=bios.get(details.player) or {}, cap_levels=ctx["cap_levels"])
    if r:
        checks.append(r)

    r = _check_signing_eligibility(details.player, team, season, bios)
    if r:
        checks.append(r)

    r = _check_reacquisition(details.player, team, season, bios)
    if r:
        checks.append(r)

    r = _check_minimum_salary(details.contract, details.player, bios, season, ctx["cap_levels"],
                              txn_date=ctx.get("txn_date"), signing_method=details.signing_method)
    if r:
        checks.append(r)

    r = _check_declared_experience(details.contract, details.player, bios)
    if r:
        checks.append(r)

    r = _check_minimum_contract_cap_hit(details, bios, season, ctx["cap_levels"],
                                        txn_date=ctx.get("txn_date"))
    if r:
        checks.append(r)

    r = _check_max_salary(details, bios, season, ctx["cap_levels"])
    if r:
        checks.append(r)

    r = _check_declined_rookie_option(details, bios, season)
    if r:
        checks.append(r)

    r = _check_early_bird_year1(details, bios, season, ctx["cap_levels"])
    if r:
        checks.append(r)

    r = _check_early_bird_length(details)
    if r:
        checks.append(r)

    r = _check_non_bird_year1(details, bios, season, ctx["cap_levels"])
    if r:
        checks.append(r)

    r = _check_trailing_hold(details.contract)
    if r:
        checks.append(r)

    return checks


def _check_signing_eligibility(player: str, team: str, season: str,
                               bios: dict) -> Optional[CheckResult]:
    """Who can be signed at all: not retired, and not already under contract.

    A player carrying a UFA/RFA cap hold is a free agent whose rights their
    team holds (§ 3.10), so re-signing them is exactly what a `sign` is for —
    only a real, non-hold contract blocks it. That includes a contract with
    the signing team: `_apply_sign` replaces the salaries on file, so a second
    `sign` would wipe out the live deal. On his own team a player needs a
    salary this season to count as under contract, since a roster entry with
    no salary and no hold is a free agent whose hold was never entered.
    """
    bio = bios.get(player) or {}
    if bio.get("retired"):
        return CheckResult(
            check="signing_eligibility", passed=False, level="error",
            message=f"{bio.get('name') or player} is retired and cannot be signed.",
        )
    holder = _build_team_map().get(player)
    if holder and holder.upper() != team.upper():
        hold = (bio.get("cap_holds") or {}).get(season)
        if hold not in _FA_HOLD_TYPES:
            return CheckResult(
                check="signing_eligibility", passed=False, level="error",
                message=(
                    f"{bio.get('name') or player} is under contract to {holder} and is not a free "
                    f"agent — acquire them by trade, or wait for the contract to expire (§ 3.1)."
                ),
            )
    elif (holder and bio.get("type") != "draft-rights"
          and (bio.get("salaries") or {}).get(season)
          and (bio.get("cap_holds") or {}).get(season) not in _FA_HOLD_TYPES):
        route = ("convert the two-way deal instead (§ 6.1)" if bio.get("type") == "two-way"
                 else "use an extension (§ 6.2), or wait for the contract to expire")
        return CheckResult(
            check="signing_eligibility", passed=False, level="error",
            message=(f"{bio.get('name') or player} is already under contract to {team} for {season}. "
                     f"A new signing would replace that deal (§ 3.1) — {route}."),
        )
    return None


_TRADED_AWAY_CACHE: dict = {"key": None, "index": {}}


def _traded_away_index() -> dict[str, list[tuple[str, str]]]:
    """``{slug: [(date, from_team), ...]}`` — every trade leg that sent a player
    away, for § 4.5's re-acquisition restriction. Historical trades count: the
    rule is about the trade having happened, not about how it was entered.

    Kept apart from `_player_acquisition_index`, whose consumers branch on its
    `kind` values; a "traded away" kind there would be a new event every one of
    them would have to learn to ignore. Cached on the ledger's (mtime, size)
    the same way, since the simulator revalidates on every keystroke.
    """
    try:
        st = TRANSACTIONS_FILE.stat()
        key = (st.st_mtime, st.st_size)
    except OSError:
        key = None
    if _TRADED_AWAY_CACHE["key"] == key and key is not None:
        return _TRADED_AWAY_CACHE["index"]
    index: dict[str, list[tuple[str, str]]] = {}
    for txn in _load_transactions():
        if txn.get("type") != "trade" or not txn.get("date"):
            continue
        for leg in (txn.get("details") or {}).get("transfers") or []:
            from_team = (leg.get("from_team") or "").upper()
            if not from_team:
                continue
            for asset in leg.get("assets") or []:
                if asset.get("type") == "player" and asset.get("slug"):
                    index.setdefault(asset["slug"], []).append((txn["date"], from_team))
    _TRADED_AWAY_CACHE.update({"key": key, "index": index})
    return index


def _check_reacquisition(player: str, team: str, season: str,
                         bios: dict) -> Optional[CheckResult]:
    """§ 4.5: a team may not re-acquire a player it traded away until the
    following free agency period.

    The free agency period opens with the league year (July 1 by default,
    `season_clock`), so "until the following one" is the same thing as "not in
    the league year of the trade": a trade on 2026-02-03 (25-26) frees the
    player for the team on 2026-07-01, and one on 2026-07-02 (26-27) not until
    2027-07-01. A team that already rosters the player has got him back some
    other way and is re-signing its own man, so it isn't blocked here.
    """
    team = team.upper()
    if (_build_team_map().get(player) or "").upper() == team:
        return None
    blocking = [d for d, from_team in _traded_away_index().get(player, [])
                if from_team == team and _season_for_date(d) == season]
    if not blocking:
        return None
    name = (bios.get(player) or {}).get("name") or player
    next_fa = _season_start_date(_season_shift(season, 1), _league_rollovers()).strftime("%Y-%m-%d")
    return CheckResult(
        check="reacquisition_restriction", passed=False, level="error",
        message=(
            f"{team} traded {name} away on {max(blocking)} and may not re-acquire him "
            f"until the next free agency period opens ({next_fa}) (§ 4.5)."
        ),
    )


def _signed_after_opening_night(txn_date: Optional[str]) -> bool:
    """Whether a signing on `txn_date` came after its league year's opening
    night, so a Year 1 salary could be prorated (§ 3.12).

    Opening night is read off that league year's schedule — the league year
    the *date* falls in, not the contract's first season, which can differ.
    A league year with no schedule on file falls back to the old month rule
    (Jul–Sep is the offseason), so a past season still gets an answer."""
    if not txn_date:
        return False
    bounds = season_calendar.regular_season_bounds(_season_for_date(txn_date))
    if bounds:
        return txn_date >= bounds[0]
    return int(txn_date[5:7]) not in (7, 8, 9)


def _minimum_proration(txn_date: Optional[str]) -> Optional[dict]:
    """§ 3.12: a minimum signed after opening night pays only the days left
    in the regular season — full-season minimum × days remaining ÷ days in
    the season, the signing day counted as remaining (the NBA's rule). Only
    Year 1 is prorated, and only when Year 1 is the season the signing falls
    in. Returns {season, days, of}, or None when nothing is prorated: an
    offseason or opening-night signing, or a season with no schedule (the
    days can't be counted, so `_check_minimum_salary` falls back to asking a
    person to confirm)."""
    if not txn_date:
        return None
    d = season_calendar.proration_days(txn_date)
    if not d or d[0] >= d[1]:
        return None
    return {"season": _season_for_date(txn_date), "days": d[0], "of": d[1]}


def _is_one_year_deal(salaries: dict, cap_holds: Optional[dict] = None) -> bool:
    """One contract year, not counting a trailing UFA/RFA hold season. Only a
    1-year deal is prorated in-season (§ 3.12): killerdawg7 ruled 2026-11-27
    that a multi-year deal pays a full Year 1, as Leaky Black's, Bradley
    Beal's and Chaney Johnson's in-season minimums already had."""
    holds = cap_holds or {}
    return len([s for s in (salaries or {}) if holds.get(s) not in ("UFA", "RFA")]) == 1


def _proration_record(salaries: dict, txn_date: Optional[str],
                      cap_holds: Optional[dict] = None) -> dict:
    """`{"proration": ...}` for a contract entry whose Year 1 is prorated,
    else `{}`. Recorded so `reprice_minimum_salaries.py` re-prices that year
    as the prorated figure, not a full season."""
    if not _is_one_year_deal(salaries, cap_holds):
        return {}
    p = _minimum_proration(txn_date)
    return {"proration": p} if p and p["season"] in (salaries or {}) else {}


# Rounding slack when comparing a submitted figure to a prorated one.
_PRORATION_SLACK = 1


def _prorate_minimum_year1(details: SignDetails, bios: dict, cap_levels: dict,
                           txn_date: Optional[str]) -> Optional[int]:
    """§ 3.12: set Year 1 of an in-season minimum signing to its prorated
    figure for the day it goes through. Returns the new figure, or None when
    nothing changed.

    The salary written on an offer is the full-season minimum, or a figure
    prorated on the day it was filed; either way it is wrong by the time a
    PDC head declares the winner days later. Ayton's LAC deal (2026-11-19)
    went through at the full $2,449,421 because the mismatch was only a
    warning, and a warning can be confirmed. Year 1 of a minimum is not a
    judgment call, so this writes it rather than asking.

    Only a figure between the prorated and the full minimum is rewritten. A
    figure above the full minimum isn't a minimum and is left for the
    checks; one below the prorated floor stays an error."""
    if details.signing_method != "minimum" or details.contract.type == "two-way":
        return None
    salaries = details.contract.salaries or {}
    if not _is_one_year_deal(salaries, details.contract.cap_holds):
        return None     # a multi-year deal pays a full Year 1
    proration = _minimum_proration(txn_date)
    if not proration or proration["season"] not in salaries:
        return None
    yr = proration["season"]
    bio = bios.get(details.player) or {}
    full = _one_year_min_cap_hit(bio, yr, cap_levels, details.contract)
    if not full:
        return None
    prorated = _prorate(full, proration)
    submitted = _parse_dollar(salaries[yr])
    if prorated == submitted or not (prorated < submitted <= full):
        return None
    details.contract.salaries = {**salaries, yr: f"${prorated:,}"}
    return prorated


def _check_minimum_salary(contract, player: str, bios: dict, season: str,
                          cap_levels: dict, txn_date: Optional[str] = None,
                          signing_method: Optional[str] = None) -> Optional[CheckResult]:
    """§ 3.12: no contract year may pay below that season's minimum salary.

    Proration is the wrinkle. A minimum signed after opening night pays only
    the days left in the regular season (§ 3.12, `_minimum_proration`), so
    Year 1 of an in-season signing is checked against the prorated floor.
    That applies to **Year 1 of a 1-year deal only**: every later year is a
    full season, and a multi-year deal pays a full Year 1 too (killerdawg7,
    2026-11-27; `_is_one_year_deal`), so the floor is hard there regardless.

    Hence the split:
      * Year 1, signed in-season   -> below the *prorated* floor is an error
      * Year 1, in-season but the days can't be counted (no schedule, or
        after the last game) -> below floor is a *warning* to confirm
      * Year 1, signed in the offseason or on opening night, or any later
        year -> below the full floor is an *error*
      * between the league floor and the player's own experience tier ->
        warning, since experience is inferred from `draft_year` rather than
        verified (same treatment § 3.11 gives it)

    A genuine 1-year `minimum` deal (a single salary year) is checked against
    the § 3.12 veteran-minimum hardship cap (`_one_year_min_cap_hit`) instead
    of the raw experience-tier figure. Without this, a correctly-priced 1-year
    veteran-minimum deal (e.g. a 5-years-experience player capped at the 2-year
    figure) failed this check while `_check_minimum_contract_cap_hit` passed
    the exact same submission — two checks contradicting each other on the
    one contract shape the hardship exception exists for. Caught live
    2026-08-13 on Nahshon Hyland's 1-yr minimum with GSW.

    Two-way contracts are exempt: they don't pay on the standard scale.
    """
    if contract.type == "two-way":
        return None
    check_name = "minimum_salary"
    holds = getattr(contract, "cap_holds", None) or {}
    one_year = _is_one_year_deal(contract.salaries, holds)
    is_one_year_min = signing_method == "minimum" and one_year
    proration = _minimum_proration(txn_date) if one_year else None
    # In-season, but the days can't be counted: no schedule for that league
    # year, or the signing came after its last game.
    bounds = (season_calendar.regular_season_bounds(_season_for_date(txn_date))
              if txn_date else None)
    in_season = (one_year and _signed_after_opening_night(txn_date)
                 and not (bounds and txn_date <= bounds[1]))

    for yr, raw in sorted((contract.salaries or {}).items()):
        if holds.get(yr) in _FA_HOLD_TYPES:
            continue        # the hold's amount, not a contract year
        full_floor = _min_salary_floor(yr, cap_levels)
        if not full_floor:
            continue        # no scale configured at or before this season
        amount = _parse_dollar(raw)
        prorated = proration if proration and proration["season"] == yr else None
        floor = _prorate(full_floor, prorated)
        if prorated and amount < floor - _PRORATION_SLACK:
            return CheckResult(
                check=check_name, passed=False, level="error",
                message=(
                    f"{yr} salary of ${amount:,} is below the prorated {yr} minimum of "
                    f"${floor:,} (§ 3.12): ${full_floor:,} × {prorated['days']} of "
                    f"{prorated['of']} regular-season days left on {txn_date}."
                ),
            )
        if not prorated and amount < floor:
            # In-season with no way to count the days: a person confirms it.
            prorateable = (yr == season and in_season)
            if prorateable:
                return CheckResult(
                    check=check_name, passed=False, level="warning",
                    message=(
                        f"{yr} salary of ${amount:,} is below the ${floor:,} full-season minimum "
                        f"(§ 3.12). That is legal only if it is a prorated in-season signing — "
                        f"confirm the proration is right, since the system can't verify it."
                    ),
                )
            when = ("signed before the season started, so no proration applies"
                    if yr == season and one_year else
                    "a multi-year deal, which pays a full Year 1" if yr == season else
                    "a full contract year, which is never prorated")
            return CheckResult(
                check=check_name, passed=False, level="error",
                message=(
                    f"{yr} salary of ${amount:,} is below the {yr} minimum salary of "
                    f"${floor:,} (§ 3.12) — {when}."
                ),
            )
        tier_floor = (_one_year_min_cap_hit(bios.get(player) or {}, yr, cap_levels, contract)
                     if is_one_year_min else
                     _min_salary_for(bios.get(player) or {}, yr, cap_levels, contract))
        if tier_floor:
            tier_floor = _prorate(tier_floor, prorated)
        if tier_floor and amount < tier_floor - (_PRORATION_SLACK if prorated else 0):
            declared = _contract_years_exp(contract, yr)
            basis = (f"{declared} years of experience in {yr}, per the contract"
                     if declared is not None else
                     "experience from their NBN years of service")
            return CheckResult(
                check=check_name, passed=False, level="warning",
                message=(
                    f"{yr} salary of ${amount:,} is below this player's ${tier_floor:,} "
                    f"minimum for their experience tier (§ 3.12), though above the league "
                    f"floor of ${floor:,} — {basis}. Double check before submitting."
                ),
            )

    # Experience unknown *and* the deal is priced in minimum territory: say so
    # rather than passing clean. This is the hole a flat multi-year minimum went
    # through — no draft_year meant no tier to compare against, so a 12-year
    # veteran signed at the rookie minimum for every year reported "meets the
    # § 3.12 minimum salary." Only fires when it could actually be a minimum
    # deal, so ordinary signings stay quiet.
    if _contract_years_exp(contract, season) is None and not (bios.get(player) or {}).get("draft_year"):
        first = min((contract.salaries or {}), key=_season_start, default=None)
        vet_min = _min_scale_for_season(first, cap_levels).get("10+", 0) if first else 0
        if first and vet_min and _parse_dollar(contract.salaries[first]) <= vet_min:
            return CheckResult(
                check=check_name, passed=False, level="warning",
                message=(
                    f"This is priced as a minimum contract, but {player}'s years of NBA "
                    f"experience can't be established — no draft year on file and none "
                    f"declared on the contract — so no year could be checked against its "
                    f"tier on the Minimum Salary Scale (§ 3.12). Set the contract's years "
                    f"of experience so each year is priced and validated on its own tier."
                ),
            )

    if proration and proration["season"] in (contract.salaries or {}):
        return CheckResult(
            check=check_name, passed=True,
            message=(f"Every contract year meets the § 3.12 minimum salary, {proration['season']} "
                     f"prorated to {proration['days']} of {proration['of']} regular-season days."),
        )
    return CheckResult(
        check=check_name, passed=True,
        message="Every contract year meets the § 3.12 minimum salary.",
    )


def _check_minimum_contract_cap_hit(details: SignDetails, bios: dict, season: str,
                                     cap_levels: dict,
                                     txn_date: Optional[str] = None) -> Optional[CheckResult]:
    """§ 3.12: a 1-year `minimum` signing's cap hit should equal the 2-year
    veteran minimum regardless of the player's actual experience tier. Only
    checked for genuinely 1-year minimum deals (a single salary year) signed
    via signing_method="minimum" — a multi-year minimum contract follows the
    scale per-year instead and isn't checked here. This is advisory (a
    warning, force-through-able) since § 3.12 is manual review, not
    system-enforced — the player's real NBA experience isn't independently
    verified, just inferred from draft_year.
    """
    if details.signing_method != "minimum":
        return None
    salaries = details.contract.salaries or {}
    if (not _is_one_year_deal(salaries, details.contract.cap_holds)
            or season not in salaries):
        return None
    expected = _one_year_min_cap_hit(bios.get(details.player, {}), season, cap_levels,
                                     details.contract)
    if expected is None:
        return None
    full = expected
    proration = _minimum_proration(txn_date)
    if proration and proration["season"] != season:
        proration = None
    expected = _prorate(expected, proration)
    submitted = _parse_dollar(salaries[season])
    # Say which rule produced the figure: a 2+ year veteran is capped at the
    # 2-year minimum, a 0/1-year player is priced at his own tier. And say
    # where his experience came from, since a declared figure is not inferred.
    two_yr_amt = ((cap_levels.get(season, {}) or {}).get("min_salary_scale") or {}).get("2", 0)
    if full == two_yr_amt:
        basis = (f"the 2-year veteran minimum (${full:,}), whatever his experience; "
                 f"the league covers any difference")
    else:
        basis = f"his own minimum tier (${full:,})"
    if proration:
        basis += (f", prorated to {proration['days']} of {proration['of']} "
                  f"regular-season days: ${expected:,}")
    if _contract_years_exp(details.contract, season) is not None:
        source = "stated on the contract"
    else:
        source = "from his NBN years of service"
    if abs(submitted - expected) <= (_PRORATION_SLACK if proration else 0):
        return CheckResult(
            check="minimum_contract_cap_hit", passed=True,
            message=f"1-yr minimum cap hit matches {basis} (§ 3.12).",
        )
    return CheckResult(
        check="minimum_contract_cap_hit",
        passed=False,
        level="warning",
        message=(f"Submitted salary (${submitted:,}) doesn't match the § 3.12 1-yr minimum. "
                 f"A 1-year minimum counts at {basis}. His experience was {source}."),
    )


def _trade_release_plan(details, bios: dict, txn_date: Optional[str] = None) -> list:
    """How each release a trade carries (`details.releases`) happens: a list
    of `[team, slug, kind]`, team upper-cased, in the order listed.

    - "before": a player the team has now and keeps out of the deal, released
      just before the trade. This is how a full team makes room (Killer,
      2026-12-18, TRC trade #9).
    - "after": a player the team receives here, released right after the
      trade. Only when the team has room for him first: its standard roster
      after the trade and its "before" releases, but before these, is within
      the limit (15 in-season, 20 offseason).
    - otherwise the reason it can't happen: "dup", "traded" (sends him away),
      "not_received" (not his team before or after), "no_room".
    """
    releases = getattr(details, "releases", None) or {}
    if not releases:
        return []
    team_map = _build_team_map()
    std = lambda slug: _is_standard_roster_slot((bios.get(slug) or {}).get("type", ""))
    sent: dict[str, set] = {}
    got: dict[str, set] = {}
    for tr in details.transfers:
        for a in tr.assets:
            if a.type == "player" and a.slug:
                sent.setdefault(tr.from_team.upper(), set()).add(a.slug)
                got.setdefault(tr.to_team.upper(), set()).add(a.slug)

    plan: list = []
    seen: set[str] = set()
    for team, slugs in releases.items():
        team = team.upper()
        for slug in slugs:
            if slug in seen:
                kind = "dup"
            elif slug in got.get(team, set()):
                kind = "after"
            elif team_map.get(slug) == team:
                kind = "traded" if slug in sent.get(team, set()) else "before"
            else:
                kind = "not_received"
            seen.add(slug)
            plan.append([team, slug, kind])

    in_season = season_calendar.is_regular_season(txn_date or league_today_str())
    limit = ROSTER_MAX if in_season else ROSTER_OFFSEASON_MAX
    for team in {t for t, _, k in plan if k == "after"}:
        room_after = (_count_standard_roster(team, bios=bios)
                      - sum(1 for s in sent.get(team, set()) if std(s))
                      + sum(1 for s in got.get(team, set()) if std(s))
                      - sum(1 for t, s, k in plan if t == team and k == "before" and std(s)))
        if room_after > limit:
            for entry in plan:
                if entry[0] == team and entry[2] == "after":
                    entry[2] = "no_room"
    return plan


def _valid_trade_releases(details, bios: dict, txn_date: Optional[str] = None) -> dict[str, list[str]]:
    """The releases a trade carries that can happen, by team (upper-cased)."""
    out: dict[str, list[str]] = {}
    for team, slug, kind in _trade_release_plan(details, bios, txn_date):
        if kind in ("before", "after"):
            out.setdefault(team, []).append(slug)
    return out


def _trade_release_checks(details, bios: dict, season: str,
                          txn_date: Optional[str] = None) -> list[CheckResult]:
    """§ 5.1 checks on the releases a trade carries (`details.releases`).

    A team can release a player it has and keeps out of the deal (just before
    the trade), or one it receives here if it has room for him first (right
    after); see `_trade_release_plan`. The contract test is
    `_validate_release`'s own. All are errors `apply_trade` refuses even when
    forced — there is no release to apply for a player who isn't there or has
    no contract.
    """
    plan = _trade_release_plan(details, bios, txn_date)
    in_season = season_calendar.is_regular_season(txn_date or league_today_str())
    limit = ROSTER_MAX if in_season else ROSTER_OFFSEASON_MAX
    checks: list[CheckResult] = []
    for team, slug, kind in plan:
        name = _player_name(slug, bios) or slug
        key = f"trade_release_{slug}"
        fail = None
        if kind == "dup":
            fail = f"{name} is listed for release more than once."
        elif kind == "traded":
            fail = f"{team} sends {name} away in this trade, so it can't also release them."
        elif kind == "not_received":
            fail = f"{name} isn't on {team} and {team} doesn't receive them in this trade, so {team} can't release them."
        elif kind == "no_room":
            fail = (f"{team} has no room to take {name} in first: it would be over the {limit}-man limit "
                    f"(§ 2.1) before the release. Release a player {team} already has instead.")
        if fail:
            checks.append(CheckResult(check=key, passed=False, level="error", message=fail))
            continue
        years = _release_contract_years(bios.get(slug) or {}, season)
        if not years:
            checks.append(CheckResult(check=key, passed=False, level="error",
                                      message=f"{name} has no real contract years left to release — renounce instead (§ 3.10)."))
            continue
        when = "just before" if kind == "before" else "right after"
        checks.append(CheckResult(check=key, passed=True,
                                  message=(f"{team} releases {name} {when} the trade (§ 5.1): "
                                           f"under contract through {max(years)}, dead cap on the "
                                           "original payment schedule.")))
    return checks


def _signing_release_checks(team: str, releases: list[str], signee: str,
                            bios: dict, season: str) -> tuple[list[CheckResult], list[str]]:
    """§ 5.1 checks on the players a signing (or a waiver claim, or an offer
    sheet) names to release if it goes through, and which of them to count.

    A team at the roster limit names its cut on the offer instead of making it
    first, so losing the FA lottery or the waiver priority costs it nobody.
    Same shape as `_trade_release_checks`, with one difference: a player who is
    no longer on the team is a warning, not an error, and isn't counted. An FA
    offer is judged again when it wins, days later, and by then the team may
    have traded that player away — which made the room anyway, so the roster
    check is left to decide. A player with no contract left, or the signee
    himself, is an error: there is nothing to release.

    Returns the checks and the slugs that count (and will be released)."""
    if not releases:
        return [], []
    team_map = _build_team_map()
    checks: list[CheckResult] = []
    valid: list[str] = []
    seen: set[str] = set()
    for slug in releases:
        name = _player_name(slug, bios) or slug
        key = f"signing_release_{slug}"
        if slug in seen:
            checks.append(CheckResult(check=key, passed=False, level="error",
                                      message=f"{name} is listed for release more than once."))
            continue
        seen.add(slug)
        if slug == signee:
            checks.append(CheckResult(check=key, passed=False, level="error",
                                      message=f"{team} can't release {name} to make room for {name}."))
            continue
        if team_map.get(slug) != team:
            checks.append(CheckResult(check=key, passed=False, level="warning",
                                      message=(f"{name} is no longer on {team}, so there is no one to "
                                               "release; the roster is counted without them.")))
            continue
        years = _release_contract_years(bios.get(slug) or {}, season)
        if not years:
            checks.append(CheckResult(check=key, passed=False, level="error",
                                      message=f"{name} has no real contract years left to release — renounce instead (§ 3.10)."))
            continue
        valid.append(slug)
        checks.append(CheckResult(check=key, passed=True,
                                  message=(f"{team} releases {name} only if this goes through (§ 5.1): "
                                           f"under contract through {max(years)}, dead cap on the "
                                           "original payment schedule.")))
    return checks, valid


def _apply_signing_releases(slugs: list[str], txn_date: str, info: dict, *,
                            description: str, relay_to_roster_log: bool = False) -> list[dict]:
    """The releases a signing named, each its own ordinary release — own ledger
    entry, dead cap, waiver wire — exactly as `apply_trade` does a trade's.
    Warnings (a roster left short) don't block: they were on the signing's own
    checks, and the signing is done. Takes `_txn_lock`, so call it after the
    signing's own lock is released."""
    return [apply_release(ReleaseDetails(player=slug), txn_date, info, description=description,
                          force_warnings_only=True, relay_to_roster_log=relay_to_roster_log)
            for slug in slugs]


def _validate_release(details: ReleaseDetails, ctx: dict) -> list[CheckResult]:
    """§ 5.1 release checks. Real content mirrors renounce's shape: an
    eligibility test (error) plus the same roster-count consequence
    (warning) — release removes a player from the active roster exactly
    like renounce does, just for someone actually under contract.

    Only two of § 5.1's three payment methods exist in `_apply_release`:
    the original payment schedule (the default) and the stretch provision
    (`stretch_years`). The buyout-with-cap-space method has no
    implementation anywhere in the API — there is nothing for this
    validator to check it against, so it is not offered here or anywhere
    else. No hard-cap check either: dead cap is always derived from
    salary/guarantee amounts already on the books, so a release can only
    hold a team's cap number flat or lower it, never raise it.
    """
    checks: list[CheckResult] = []
    bios = ctx["bios"]
    bio = bios.get(details.player) or {}
    name = bio.get("name") or details.player

    team = _build_team_map().get(details.player)
    if not team:
        checks.append(CheckResult(
            check="release_eligible", passed=False, level="error",
            message=f"{name} is not on any roster.",
        ))
        return checks

    cur_season = ctx["cur_season"]
    real_contract_years = _release_contract_years(bio, cur_season)
    if not real_contract_years:
        checks.append(CheckResult(
            check="release_eligible", passed=False, level="error",
            message=f"{name} has no real contract years left to release — renounce instead (§ 3.10).",
        ))
        return checks
    checks.append(CheckResult(
        check="release_eligible", passed=True,
        message=f"{name} is under contract through {max(real_contract_years)} — releasable under § 5.1.",
    ))

    if details.stretch_years is not None:
        owed = _release_dead_cap(bio, cur_season, ctx["txn_date"])
        allowed = _stretch_length(owed)
        if not owed:
            checks.append(CheckResult(
                check="stretch_length", passed=False, level="error",
                message=f"{name} is owed nothing after a release, so there is nothing to stretch (§ 5.1).",
            ))
        elif details.stretch_years != allowed:
            checks.append(CheckResult(
                check="stretch_length", passed=False, level="error",
                message=(f"A stretch of {name}'s deal must run {allowed} seasons, not {details.stretch_years}: "
                         f"{len(owed)} remaining, doubled, plus one (§ 5.1)."),
            ))
        else:
            checks.append(CheckResult(
                check="stretch_length", passed=True,
                message=f"{len(owed)} remaining, doubled, plus one: a {allowed}-season stretch (§ 5.1).",
            ))

    after = _standard_count_after_departure(team, bios.get(details.player) or {})
    if after < ROSTER_CHARGE_MIN:
        short = ROSTER_CHARGE_MIN - after
        per = _rookie_min_salary(cur_season, ctx["cap_levels"])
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
    return checks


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


def _offer_sheet_signing_team(details: OfferSheetDetails) -> Optional[tuple[str, str]]:
    """``(signing_team, retaining_team)`` for an offer being *extended*.

    At offer time the incumbent hasn't decided yet, so the team whose books this
    has to clear is the **offering** team — they're the one committing the money
    and carrying the § 3.15 hold. If the incumbent matches, their side is judged
    separately by `_validate_offer_sheet_decision`.
    """
    retaining_team = _build_team_map().get(details.player)
    if not retaining_team:
        return None
    team = details.offering_team.upper()
    if team not in VALID_TEAMS:
        return None
    return team, retaining_team


def _validate_offer_sheet(details: OfferSheetDetails, ctx: dict) -> list[CheckResult]:
    """§ 3.15 checks at the moment an offer sheet is *extended*.

    Judged against the offering team: they commit the money and carry the cap
    hold for as long as the offer is open, whatever the incumbent later decides.
    Mirrors `_validate_sign`'s hard-cap and funding checks so a declared
    `signing_method` can't skip the funding gate just because it arrived via an
    offer sheet. Everything else about § 3.15 legality (good-faith fit, Gilbert
    Arenas eligibility) stays manual review per the rulebook.
    """
    checks: list[CheckResult] = []
    bios = ctx["bios"]; season = ctx["cur_season"]

    resolved = _offer_sheet_signing_team(details)
    if resolved is None:
        # The hard-fail checks in _apply_offer_sheet cover these; nothing
        # useful to validate here without a resolvable signing team.
        return checks
    team, retaining = resolved

    if team == retaining:
        checks.append(CheckResult(
            check="offer_sheet_own_player", passed=False, level="error",
            message=(f"{team} already holds this player's RFA rights — a team can't "
                     f"offer-sheet its own restricted free agent (§ 3.15). Re-sign them instead."),
        ))

    # One live offer per player: § 3.15 gives the incumbent 48 hours to match
    # *an* offer, and two open sheets make "match" ambiguous.
    existing = next((o for o in _open_offer_sheets() if o["player"] == details.player), None)
    if existing:
        checks.append(CheckResult(
            check="offer_sheet_already_open", passed=False, level="error",
            message=(f"{(bios.get(details.player) or {}).get('name') or details.player} already has an "
                     f"open offer sheet from {existing['offering_team']} dated {existing['date']} — "
                     f"resolve that one before extending another."),
        ))

    books = _signing_books(team, details.player, details.contract.salaries, bios, season,
                           ctx["cap_levels"], two_way=details.contract.type == "two-way")

    # A blank method skips the funding gate below, so it has to be named.
    r = _check_signing_method_declared(team, details.signing_method, details.contract.type)
    if r:
        checks.append(r)
    r = _hard_cap_check(team, books.projected_ex_holds, season, ctx["team_state"], ctx["cap_levels"])
    if r:
        checks.append(r)
    r = _universal_hard_cap_check(team, books.projected_ex_holds, season, ctx["cap_levels"])
    if r:
        checks.append(r)

    r = _check_signing_method_funding(
        team, details.signing_method, books.new_sal,
        books.funding_base,
        books.funding_base_ex_holds, season, ctx["cap_levels"], ctx["team_state"],
        unrenounced_holds=books.other_holds, bios=bios,
    )
    if r:
        checks.append(r)
    r = _signing_length_check(team, details.signing_method, details.contract, books, season, ctx)
    if r:
        checks.append(r)
    if details.signing_method == "bae":
        r = _check_bae_eligibility(team, books.funding_base_ex_holds, ctx["cap_levels"].get(season, {}),
                                   ctx["team_state"], season)
        if r:
            checks.append(r)

    r = _check_bird_rights_declaration(details.player, team, details.bird_rights_type, season, bios,
                                       method=details.signing_method)
    if r:
        checks.append(r)

    # § 3.13 / § 3.11, as a signing. The 8% ladder needs Bird rights, which the
    # offering team never holds, so an offer sheet always gets 5%.
    r = _check_contract_raises(details.contract, bird_pct=False, cur_season=season,
                               bio=bios.get(details.player) or {}, cap_levels=ctx["cap_levels"])
    if r:
        checks.append(r)
    r = _check_max_salary(details, bios, season, ctx["cap_levels"])
    if r:
        checks.append(r)

    # § 3.15: an offer sheet is a restricted-free-agency instrument. A player
    # who isn't an RFA can't receive one at all — they're either under contract
    # (acquire by trade) or unrestricted (sign them outright, no match right).
    rfa_ok, rfa_why = _rfa_eligibility(details.player, bios, season)
    if not rfa_ok:
        checks.append(CheckResult(
            check="offer_sheet_rfa", passed=False, level="error",
            message=(
                f"{(bios.get(details.player) or {}).get('name') or details.player} is not a "
                f"Restricted Free Agent ({rfa_why}) — only an RFA can receive an "
                f"offer sheet (§ 3.15)."
            ),
        ))

    r = _check_minimum_salary(details.contract, details.player, bios, season, ctx["cap_levels"],
                              txn_date=ctx.get("txn_date"), signing_method=details.signing_method)
    if r:
        checks.append(r)

    r = _check_declared_experience(details.contract, details.player, bios)
    if r:
        checks.append(r)

    release_checks, releases = _signing_release_checks(team, details.releases, details.player, bios, season)
    checks.extend(release_checks)
    if details.contract.type != "two-way":
        # If the incumbent passes, this adds a body to the offering team. Judged
        # now rather than at decision time: a team shouldn't extend an offer it
        # has no room to honour, and the incumbent's choice can't create room.
        # The releases it names happen only then too, so they count here.
        r = _roster_size_check(team, _count_standard_roster(team) + 1 - _released_counts(releases, bios)[0],
                               "extending an offer sheet they'd have to honour", ctx.get("txn_date"))
        if r:
            checks.append(r)

    r = _check_trailing_hold(details.contract)
    if r:
        checks.append(r)

    return checks


def _validate_offer_sheet_decision(details: OfferSheetDecisionDetails, ctx: dict) -> list[CheckResult]:
    """§ 3.15 checks at the moment an offer sheet is *resolved*.

    The offer itself was already validated against the offering team. What's new
    here is the incumbent's side: matching is how a team keeps its own free agent
    and is allowed over the cap, but a **hard cap is still a hard cap** (§ 1.3),
    so a match that would breach it has to be caught. Nothing checked that before
    the split, because the combined transaction only ever scored the team that
    ended up signing — which on a match was the incumbent, but with terms already
    treated as a fait accompli.
    """
    checks: list[CheckResult] = []
    bios = ctx["bios"]; season = ctx["cur_season"]

    offer = next((o for o in _open_offer_sheets() if o["id"] == details.offer_id), None)
    if offer is None:
        # _apply_offer_sheet_decision hard-fails an unknown or already-resolved
        # offer. Scoring anything here would report a verdict on a transaction
        # that was never evaluated.
        return checks
    if details.outcome not in ("matched", "not_matched"):
        return checks

    team = offer["retaining_team"] if details.outcome == "matched" else offer["offering_team"]
    contract = offer["contract"] or {}
    books = _signing_books(team, offer["player"], contract.get("salaries"), bios, season,
                           ctx["cap_levels"], two_way=contract.get("type") == "two-way")
    new_sal, projected_ex_holds = books.new_sal, books.projected_ex_holds

    for check_fn in (
        lambda: _hard_cap_check(team, projected_ex_holds, season, ctx["team_state"], ctx["cap_levels"]),
        lambda: _universal_hard_cap_check(team, projected_ex_holds, season, ctx["cap_levels"]),
    ):
        r = check_fn()
        if r:
            checks.append(r)

    if details.outcome == "not_matched":
        # The money has to be there on the day the offer becomes a contract,
        # not just the day it was made: the team may have spent it since. The
        # offer's own hold is on its books already, so it is backed out.
        method = offer.get("signing_method")
        own_hold = offer["hold"] if season == _current_league_year() else 0
        r = _check_signing_method_funding(
            team, method, new_sal, books.funding_base - own_hold, books.funding_base_ex_holds,
            season, ctx["cap_levels"], ctx["team_state"],
            unrenounced_holds=max(books.other_holds - own_hold, 0), bios=bios,
        )
        if r:
            checks.append(r)
        if method == "bae":
            r = _check_bae_eligibility(team, books.funding_base_ex_holds, ctx["cap_levels"].get(season, {}),
                                       ctx["team_state"], season)
            if r:
                checks.append(r)

        release_checks, releases = _signing_release_checks(
            team, offer.get("releases") or [], offer["player"], bios, season)
        checks.extend(release_checks)
        if contract.get("type") != "two-way":
            r = _roster_size_check(team, _count_standard_roster(team) + 1 - _released_counts(releases, bios)[0],
                                   "adding this player", ctx.get("txn_date"))
            if r:
                checks.append(r)

    if all(c.passed for c in checks):
        who = (bios.get(offer["player"]) or {}).get("name") or offer["player"]
        checks.append(CheckResult(
            check="offer_sheet_decision", passed=True,
            message=(f"{team} can absorb {who} at ${new_sal:,} for {season} "
                     f"({'match' if details.outcome == 'matched' else 'signing the unmatched offer'})."),
        ))
    return checks


def _validate_guarantee(details: GuaranteeDetails, ctx: dict) -> list[CheckResult]:
    # Nothing to rule on. Guaranteeing a NON_GTD year moves no money: the
    # year's salary already counts against the cap, and only its dead-cap
    # exposure on a release changes. Whether there is such a year to
    # guarantee is a fact, not a rule, and _apply_guarantee refuses (422)
    # when there isn't, so the simulator and the submit path agree.
    return []


def _extension_freeze(slug: str, index: dict) -> Optional[tuple[str, datetime]]:
    """(announced date, freeze end) of `slug`'s latest extension, or None.
    § 4.5 / § 6.2 rule 11's six months run from the announcement. Shared by
    the trade check below and GET /api/trade-locks, so the two can't differ."""
    ext_dates = [d for d, kind, _ in index.get(slug, []) if kind == "extension" and d]
    if not ext_dates:
        return None
    last = max(ext_dates)
    try:
        announced = datetime.strptime(last, "%Y-%m-%d")
    except ValueError:
        return None
    return last, _add_months(announced, 6)


def _check_extension_trade_restriction(details: TradeIn, ctx: dict) -> list[CheckResult]:
    """§ 4.5 / § 6.2 rule 11: a player may not be traded for six months from
    the announcement date of an extension they signed. A trade-side check by
    design (extensions.md § 6) — it belongs here, not in `_validate_extension`,
    because it validates the *trade*, not the extension that came before it.

    Reads the "extension" entries `_player_acquisition_index` carries
    specifically for this (see that function's docstring) rather than a
    second ledger scan. Only the *latest* extension per player matters — an
    older, already-cleared one can't re-freeze a player a second extension
    already superseded.
    """
    checks: list[CheckResult] = []
    txn_date_str = ctx.get("txn_date") or league_today_str()
    try:
        trade_date = datetime.strptime(txn_date_str, "%Y-%m-%d")
    except ValueError:
        trade_date = datetime.now(timezone.utc)
    index = _player_acquisition_index()
    players = sorted({a.slug for xfer in details.transfers for a in xfer.assets
                      if a.type == "player" and a.slug})
    for slug in players:
        freeze = _extension_freeze(slug, index)
        if not freeze:
            continue
        last, freeze_until = freeze
        check_id = f"extension_trade_freeze_{slug}"
        if trade_date < freeze_until:
            checks.append(CheckResult(
                check=check_id, passed=False, level="error",
                message=(f"{slug} extended on {last} — may not be traded until "
                         f"{freeze_until.date().isoformat()} (§ 4.5 / § 6.2 rule 11, six months)."),
            ))
        else:
            checks.append(CheckResult(
                check=check_id, passed=True,
                message=f"{slug}'s extension ({last}) is more than six months old — clear to trade under § 4.5.",
            ))
    return checks


def _fa_signing_dates() -> dict[str, list[str]]:
    """{slug: [date, ...]} of every free-agent signing on the ledger, for
    § 4.5's newly-signed restriction. Settled 2026-09-30: every free-agent
    signing starts the clock, including re-signing a team's own free agent,
    accepting a qualifying offer, and either outcome of an offer sheet. Not a sign-and-trade (the player is
    signed *to be* traded), not a draft-pick signing, not a waiver claim.

    Built in the same pass as `_player_acquisition_index`'s cache would be,
    but kept apart from it: that index's "sign" kind lumps draft-pick
    signings and sign-and-trades in with free agency, which § 3.8 wants and
    this rule doesn't."""
    try:
        st = TRANSACTIONS_FILE.stat()
        key = (st.st_mtime, st.st_size)
    except OSError:
        key = None
    if key is not None and _FA_SIGN_CACHE["key"] == key:
        return _FA_SIGN_CACHE["dates"]
    ledger = _load_transactions()
    offers_by_id = {t["id"]: (t.get("details") or {})
                    for t in ledger if t.get("type") == "offer_sheet" and t.get("id")}
    dates: dict[str, list[str]] = {}
    for txn in ledger:
        d = txn.get("details") or {}
        date = txn.get("date")
        if not date:
            continue
        if txn.get("type") == "sign":
            method = d.get("signing_method") or (d.get("contract") or {}).get("signing_method")
            if method == "sign_and_trade" or not d.get("player"):
                continue
            dates.setdefault(d["player"], []).append(date)
        elif txn.get("type") == "accept_qo" and d.get("player"):
            dates.setdefault(d["player"], []).append(date)
        elif txn.get("type") in ("offer_sheet", "offer_sheet_decision"):
            src = d
            if txn.get("type") == "offer_sheet_decision" and d.get("offer_id"):
                src = {**(offers_by_id.get(d["offer_id"]) or {}), "outcome": d.get("outcome")}
            if src.get("outcome") and src.get("player"):
                dates.setdefault(src["player"], []).append(date)
    for v in dates.values():
        v.sort()
    _FA_SIGN_CACHE.update({"key": key, "dates": dates})
    return dates


_FA_SIGN_CACHE: dict = {"key": None, "dates": {}}


def _fa_signing_window(slug: str, trade_date: str,
                      signings: dict[str, list[str]]) -> Optional[tuple[str, str, str, str]]:
    """(signed, day 90, Dec 15, eligible) for `slug`'s latest free-agent
    signing on or before `trade_date`, or None if there is none. Shared by
    the trade check below and GET /api/trade-locks."""
    prior = [d for d in signings.get(slug, []) if d <= trade_date]
    if not prior:
        return None
    signed = prior[-1]
    ninety = (datetime.strptime(signed, "%Y-%m-%d") + timedelta(days=90)).strftime("%Y-%m-%d")
    # "The trade window opens on whichever date is later" — Dec 15
    # itself, as in the NBA, and day 90 itself.
    dec15 = f"{_season_start(_season_for_date(signed)) + 2000}-12-15"
    return signed, ninety, dec15, max(ninety, dec15)


def _check_fa_signing_trade_restriction(details: TradeIn, ctx: dict) -> list[CheckResult]:
    """§ 4.5: a player signed as a free agent can't be traded until both 90
    days have passed since the signing and December 15 of that season has
    passed. The window opens on the later of the two dates.

    Only a player being traded out is checked, and only against his latest
    free-agent signing. A player with no signing on the ledger passes: the
    ledger has real backfill gaps for old deals, and those are long past both
    dates anyway."""
    checks: list[CheckResult] = []
    trade_date = ctx.get("txn_date") or league_today_str()
    signings = _fa_signing_dates()
    seen = set()
    for tr in details.transfers:
        for asset in tr.assets:
            slug = asset.slug if asset.type == "player" else None
            if not slug or slug in seen:
                continue
            seen.add(slug)
            window = _fa_signing_window(slug, trade_date, signings)
            if not window:
                continue
            signed, ninety, dec15, eligible = window
            name = _display_name((ctx.get("bios") or {}).get(slug, {}).get("name", "")) or slug
            if trade_date < eligible:
                checks.append(CheckResult(
                    check=f"fa_signing_trade_freeze_{slug}", passed=False, level="error",
                    message=(f"{name} signed as a free agent on {signed} and can't be traded until "
                             f"{eligible} (§ 4.5: the later of 90 days after signing, {ninety}, "
                             f"and December 15, {dec15})."),
                ))
            else:
                checks.append(CheckResult(
                    check=f"fa_signing_trade_freeze_{slug}", passed=True,
                    message=f"{name} signed on {signed}; tradeable since {eligible} (§ 4.5).",
                ))
    return checks


def _conversion_dates() -> dict[str, list[str]]:
    """{slug: [date, ...]} of every two-way conversion on the ledger."""
    dates: dict[str, list[str]] = {}
    for txn in _load_transactions():
        slug = (txn.get("details") or {}).get("player")
        if txn.get("type") == "convert_twoway" and slug and txn.get("date"):
            dates.setdefault(slug, []).append(txn["date"])
    for v in dates.values():
        v.sort()
    return dates


def _conversion_window(slug: str, trade_date: str,
                       conversions: dict[str, list[str]]) -> Optional[tuple[str, str]]:
    """(converted, eligible) for `slug`'s latest two-way conversion on or
    before `trade_date`, or None. § 2.2: three months or December 15,
    whichever is earlier, so a conversion on or after Dec 15 freezes nobody.
    Shared by the trade check below and GET /api/trade-locks."""
    prior = [d for d in conversions.get(slug, []) if d <= trade_date]
    if not prior:
        return None
    converted = prior[-1]
    months = _add_months(datetime.strptime(converted, "%Y-%m-%d"), 3).strftime("%Y-%m-%d")
    dec15 = f"{_season_start(_season_for_date(converted)) + 2000}-12-15"
    return converted, max(converted, min(months, dec15))


def _check_conversion_trade_restriction(details: TradeIn, ctx: dict) -> list[CheckResult]:
    """§ 2.2: a player converted from a two-way deal can't be traded for three
    months or until December 15, whichever comes first."""
    checks: list[CheckResult] = []
    trade_date = ctx.get("txn_date") or league_today_str()
    conversions = _conversion_dates()
    for slug in sorted({a.slug for tr in details.transfers for a in tr.assets
                        if a.type == "player" and a.slug}):
        window = _conversion_window(slug, trade_date, conversions)
        if not window or trade_date >= window[1]:
            continue
        name = _display_name((ctx.get("bios") or {}).get(slug, {}).get("name", "")) or slug
        checks.append(CheckResult(
            check=f"conversion_trade_freeze_{slug}", passed=False, level="error",
            message=(f"{name} was converted from a two-way contract on {window[0]} and can't be "
                     f"traded until {window[1]} (§ 2.2: three months or December 15, whichever "
                     f"is earlier)."),
        ))
    return checks


_TRADE_NUMBER_RE = re.compile(r"^\s*Trade\s+(\d+)\b")

# Ledger entries that are a numbered league trade but whose description doesn't
# say so, by transaction id. Without this the entry counts as its own trade
# beside the "Trade N completion/revision" entries that do carry the number.
# The better fix for a new case is to edit the entry's description
# (PATCH /api/transactions/{id}) so it starts "Trade N".
_TRADE_NUMBER_BY_TXN = {
    "a5389b095048afa5": "42",   # 2026-07-22 BKN/DEN/HOU, the original Trade 42 entry
}


def _trade_limit_counts(season: str, draft_days: set[str],
                        deadline: Optional[str]) -> tuple[dict[str, list[str]], dict[str, int]]:
    """Per team, the trades that count toward § 4.5's limit in `season`, and
    how many trades each team has already made on deadline day.

    Returns ({team: [label, ...]}, {team: deadline_day_trades}).

    A trade is one league trade, not one ledger entry. The office sometimes
    enters a correction as a second entry ("Trade 42 completion", "Trade 42
    revision"), so entries sharing a "Trade N" number in the same league year
    are one trade. An entry with no number counts on its own. Draft-day
    trades don't count at all. On deadline day each team's first trade is
    exempt, and any after it count."""
    counted: dict[str, list[str]] = {}
    deadline_day: dict[str, int] = {}
    seen_numbers: set[tuple[str, str]] = set()
    ledger = sorted((t for t in _load_transactions() if t.get("type") == "trade" and t.get("date")),
                    key=lambda t: (t["date"], t.get("created_at") or ""))
    # Read once: without it _season_for_date rereads league-state.json per trade.
    rollovers = _league_rollovers()
    for txn in ledger:
        date = txn["date"]
        if _season_for_date(date, rollovers) != season or date in draft_days:
            continue
        m = _TRADE_NUMBER_RE.match(txn.get("description") or "")
        number = m.group(1) if m else _TRADE_NUMBER_BY_TXN.get(txn.get("id") or "")
        label = f"Trade {number}" if number else f"{date} trade"
        for team in _trade_teams(txn.get("details") or {}):
            if number:
                if (team, number) in seen_numbers:
                    continue
                seen_numbers.add((team, number))
            if date == deadline:
                deadline_day[team] = deadline_day.get(team, 0) + 1
                if deadline_day[team] == 1:
                    continue
            counted.setdefault(team, []).append(label)
    return counted, deadline_day


def _season_is_over(season: str, on_date: str) -> bool:
    """The Finals have a winner, or the draft has begun."""
    draft_days = season_calendar.draft_days(season)
    if draft_days and on_date >= min(draft_days):
        return True
    if not BRACKETS_FILE.exists():
        return False
    return any(r.get("SEASON") == season and str(r.get("ROUND")) == "4" and (r.get("WINNER") or "").strip()
               for r in read_csv(BRACKETS_FILE)[1])


def _check_trade_deadline(details: TradeIn, ctx: dict) -> list[CheckResult]:
    """§ 4.5: no trades from the day after the trade deadline until the season
    is over (ruled 2026-12-24). A trade every team had agreed to by the
    deadline can still be completed after it: TRC's finalize passes that day
    as `agreed_date`. A season with no deadline set has no check."""
    trade_date = ctx.get("txn_date") or league_today_str()
    season = _season_for_date(trade_date)
    deadline = season_calendar.trade_deadline(season)
    if not deadline or trade_date <= deadline or _season_is_over(season, trade_date):
        return []
    agreed = ctx.get("agreed_date")
    if agreed and agreed <= deadline:
        return [CheckResult(check="trade_deadline", passed=True,
                            message=f"Every team agreed on {agreed}, before the {deadline} trade deadline (§ 4.5).")]
    return [CheckResult(check="trade_deadline", passed=False, level="error",
                        message=f"The {season} trade deadline was {deadline}. Trades reopen when the season ends (§ 4.5).")]


def _check_sign_and_trade_timing(details: TradeIn, ctx: dict) -> list[CheckResult]:
    """§ 3.14: a sign-and-trade must be completed before the regular season
    starts. It's the day of the trade that counts, not the day it was agreed.
    Closed from opening night to the end of the league year; a season with no
    schedule on file has no check."""
    if not details.is_sign_and_trade:
        return []
    trade_date = ctx.get("txn_date") or league_today_str()
    season = _season_for_date(trade_date)
    opening = season_calendar.opening_night(season)
    if not opening:
        return []
    if trade_date < opening:
        return [CheckResult(check="sat_before_season", passed=True,
                            message=f"Completed before the {season} regular season starts on {opening} (§ 3.14).")]
    return [CheckResult(check="sat_before_season", passed=False, level="error",
                        message=(f"A sign-and-trade must be completed before the regular season starts. "
                                 f"{season} opened on {opening} (§ 3.14)."))]


def _check_traded_holds(details: TradeIn, ctx: dict) -> list[CheckResult]:
    """§ 4.5: a team that has only a free-agent hold on a player has no
    contract to trade (ruled 2026-12-24). A sign-and-trade is how he moves.
    Draft rights are tradeable and aren't a free-agent hold."""
    signed = {s.player for s in (details.sign_and_trade_signings or [])}
    if details.is_sign_and_trade:
        if not details.sign_and_trade_players and not signed:
            return []
        signed |= set(details.sign_and_trade_players or [])
    checks = []
    for xfer in details.transfers:
        for asset in xfer.assets:
            if asset.type != "player" or not asset.slug or asset.slug in signed:
                continue
            bio = ctx["bios"].get(asset.slug) or {}
            hold = (bio.get("cap_holds") or {}).get(ctx["cur_season"])
            if hold in _FA_HOLD_TYPES and bio.get("type") != "draft-rights":
                checks.append(CheckResult(
                    check="traded_hold", passed=False, level="error",
                    message=(f"{bio.get('name') or asset.slug} is a free agent. {xfer.from_team.upper()} has only a "
                             f"{hold} hold on this player, not a contract, so there's nothing to trade "
                             "without a sign-and-trade (§ 4.5).")))
    return checks


def _check_trade_limit(details: TradeIn, ctx: dict) -> list[CheckResult]:
    """§ 4.5: each team may make at most TRADE_LIMIT (15) trades per league
    year, effective 2026-27. Draft-day trades and one trade made on
    trade-deadline day are exempt.

    The league year is July 1 – June 30, the same boundary as everything else
    (settled 2026-09-30), not the draft-to-draft run of the league's own trade
    numbering. The draft days and the deadline come from
    `season_calendar`; with neither set, every trade counts."""
    trade_date = ctx.get("txn_date") or league_today_str()
    season = _season_for_date(trade_date)
    if _season_start(season) < _season_start(TRADE_LIMIT_FROM):
        return []
    teams = sorted(_trade_teams({"transfers": [t.model_dump() for t in details.transfers]}))
    draft_days = set(season_calendar.draft_days(season))
    deadline = season_calendar.trade_deadline(season)
    if trade_date in draft_days:
        return [CheckResult(check="trade_limit", passed=True,
                            message=f"Draft-day trade — doesn't count toward the {TRADE_LIMIT}-trade limit (§ 4.5).")]
    counted, deadline_day = _trade_limit_counts(season, draft_days, deadline)
    checks: list[CheckResult] = []
    for team in teams:
        key = f"trade_limit_{team.lower()}"
        n = len(counted.get(team, []))
        if trade_date == deadline and not deadline_day.get(team):
            checks.append(CheckResult(
                check=key, passed=True,
                message=(f"{team}'s first trade on deadline day — exempt from the {TRADE_LIMIT}-trade "
                         f"limit (§ 4.5). {n} counted so far in {season}."),
            ))
        elif n >= TRADE_LIMIT:
            checks.append(CheckResult(
                check=key, passed=False, level="error",
                message=(f"{team} has already made {n} trades in {season}, the § 4.5 limit of {TRADE_LIMIT}"
                         + (f" (only a first deadline-day trade on {deadline} is still exempt)" if deadline else "")
                         + f". Counted: {', '.join(counted[team])}."),
            ))
        else:
            checks.append(CheckResult(
                check=key, passed=True,
                message=f"{team}: this would be trade {n + 1} of {TRADE_LIMIT} in {season} (§ 4.5).",
            ))
    return checks


def _apron1_trigger_incoming(details, team: str, incoming_total: int, in_players: dict,
                             bios: dict, season: str) -> int:
    """The part of a team's real incoming salary that § 4.3's +$250K trigger
    applies to: everything no exception paid for.

    A named exception carries its own trigger (§ 4.2a) and a TPE carries none
    (§ 4.1a), but in a split trade the matched remainder is still an ordinary
    match. Until 2026-12-25 naming any exception skipped the whole team. Shared
    by the validator and `_apply_trade`, so the warning and the lock agree."""
    def named(d):
        return any(v and t.upper() == team.upper() for t, v in (d or {}).items())
    if named(details.tpe_usage):
        return 0
    if not named(details.exceptions):
        return incoming_total
    _, matched, err = _exception_absorption_split(details, team, incoming_total, in_players, bios, season)
    return 0 if err else matched


def _validate_trade(details: TradeIn, ctx: dict) -> list[CheckResult]:
    """Canonical trade validation, shared verbatim by the submit endpoint
    (``POST /api/transactions``) and the simulator (``POST /api/validate/trade``).

    Every rule appends an explicit pass *or* fail CheckResult so the result reads
    as a complete rubric — both the simulator and the transaction trade flow render
    the whole scorecard live, and the submit UI only blocks on ``passed == False``
    errors (warnings are force-through-able). The rules, in order:

      • Leg count          — § 4.1 (warning only; single legs are allowed for splits)
      • Salary matching    — § 4.2 (tiered, below apron) / § 4.3 (apron + $250K), or
                              MLE trade absorption if `exceptions[team]` is set (§ 4.2a),
                              or Trade Exception absorption if `tpe_usage[team]` is set (§ 4.1a)
      • 2nd-apron aggreg.  — § 4.4 (apron-2 teams may not combine outgoing salaries to
                              match incoming; each outgoing leg must independently clear
                              the match — error if the team is at/above the 2nd apron,
                              contagion warning if aggregating below it)
      • Hard cap           — team apron hard cap (team-state) + league-wide hard cap,
                              inclusive of any Empty Roster Charge (below)
      • Roster size        — Article II: 15 in-season, 20 offseason ceiling
      • Empty Roster Charge — § 2.1a: trade legality is judged against the full 14-player
                              minimum (wider than the 12-player floor for a *real*, persisted
                              charge) — a team left below 14 has that gap assumed filled at
                              that season's rookie minimum for hard-cap comparison purposes,
                              folded into the hard-cap figures above, not just reported standalone
      • Sign-and-trade     — § 3.14 contract rules + § 4.3 receiving-team apron limit,
                              only when `is_sign_and_trade` is set
      • Stepien Rule       — § 7.2 (no first-round pick in 2+ consecutive draft years,
                              own or acquired; unconditional pick retrades only — protected/
                              swap/ladder legs are left to manual review)
      • 7-year advance limit — § 7.2 (a pick may not be traded more than 7 years ahead
                              of the current league year; any round)
      • Extension trade freeze — § 4.5 / § 6.2 rule 11 (a player may not be traded
                              for six months from the announcement date of an
                              extension they signed)
    """
    checks = []
    bios = ctx["bios"]; season = ctx["cur_season"]

    # Sign-and-trade: the player's bio doesn't yet reflect the NEW contract
    # being proposed — that's a separate `sign` transaction in the real
    # two-step submission flow (see .claude/commands/enter-transaction.md),
    # which may not have happened yet at validation time. Overlay the
    # proposed contract's current-season salary/cap_holds onto a local copy of
    # `bios` so salary-matching computes against the real proposed terms
    # (mirrors what `_apply_sign` itself would write), not a stale cap-hold
    # placeholder or an expired old contract. ctx["bios"] itself is untouched.
    signings_by_slug = {s.player: s for s in (details.sign_and_trade_signings or [])}
    if signings_by_slug:
        bios = dict(bios)
        for slug, signing in signings_by_slug.items():
            base_bio = dict(bios.get(slug, {}))
            base_bio["salaries"] = {**base_bio.get("salaries", {}), season: signing.contract.salaries.get(season, "")}
            base_bio["cap_holds"] = {k: v for k, v in base_bio.get("cap_holds", {}).items() if k != season}
            bios[slug] = base_bio

    # ── Leg count (§ 4.1) ──────────────────────────────────────────────────────
    legs = len(details.transfers)
    if legs < 2:
        checks.append(CheckResult(
            check="trade_min_legs",
            passed=False,
            level="warning",
            message=(f"Trade has only {legs} leg(s); a normal trade has 2 or more. "
                     "Submit anyway to record a single-sided leg (e.g. remaining leg after a draft-show split)."),
        ))
    else:
        checks.append(CheckResult(
            check="trade_min_legs", passed=True,
            message=f"{legs} legs exchanged — valid two-or-more-team structure (§ 4.1).",
        ))

    outgoing, incoming, out_players, in_players = _trade_flows(details, bios, season)
    teams = sorted(set(outgoing) | set(incoming) | set(out_players) | set(in_players))

    # ── Roster-after counts + Empty Roster Charge (§ 2.1a) ─────────────────────
    # Computed up front so the hard-cap projections below can already account
    # for a charge — a trade can't duck a hard cap by shedding headcount, since
    # any slot left below the 14-player minimum still costs at least that
    # season's rookie minimum to fill. Reused verbatim by the roster-size
    # section further down so the two never compute "after" differently.
    # A team's releases on the trade (§ 5.1) count here too, so a team that
    # cuts to make room reads as what it ends up with.
    # Only the roster moves: a release on the original payment schedule leaves
    # the same money on the books as dead cap, so the cap figures don't change.
    valid_releases = _valid_trade_releases(details, bios, ctx.get("txn_date"))
    roster_teams = sorted(set(out_players) | set(in_players) | set(valid_releases))
    roster_after: dict[str, int] = {}
    released_std: dict[str, int] = {}
    erc_deficiency: dict[str, int] = {}
    erc_charge: dict[str, int] = {}
    for team in roster_teams:
        before = _count_standard_roster(team)
        out_std = sum(1 for s in out_players.get(team, [])
                      if _is_standard_roster_slot(bios.get(s, {}).get("type", "")))
        in_std  = sum(1 for s in in_players.get(team, [])
                      if _is_standard_roster_slot(bios.get(s, {}).get("type", "")))
        released_std[team] = sum(1 for s in valid_releases.get(team, [])
                                 if _is_standard_roster_slot(bios.get(s, {}).get("type", "")))
        after = before - out_std + in_std - released_std[team]
        roster_after[team] = after
        erc_deficiency[team], erc_charge[team] = _empty_roster_charge(after, season, ctx["cap_levels"])

    # ── Base Year Compensation (§ 4.2, sign-and-trade only) ────────────────────
    # For a sign-and-trade player meeting all four BYC criteria, the SENDING
    # team's outgoing figure for salary-MATCHING purposes only is the greater
    # of the player's previous salary or 50% of the new salary — real
    # cap/hard-cap accounting above still uses the true new salary, since
    # that's what actually leaves the sender's books. Kept as a separate dict
    # (not a mutation of `outgoing`) so the two uses never get conflated.
    # Scope note: only applied to the primary § 4.2 tiered-matching check
    # below, not the § 4.4 aggregation-independence test — the rulebook
    # doesn't specify that interaction and it has no real precedent yet.
    matching_outgoing = dict(outgoing)
    if details.is_sign_and_trade:
        for slug, signing in signings_by_slug.items():
            from_team = next(
                (xfer.from_team.upper() for xfer in details.transfers
                 for a in xfer.assets if a.type == "player" and a.slug == slug),
                None,
            )
            if not from_team:
                continue
            new_sal = _parse_dollar(signing.contract.salaries.get(season, ""))
            orig_bio = ctx["bios"].get(slug, {})
            prior_seasons = sorted(s for s in (orig_bio.get("salaries") or {}) if s < season)
            prev_sal = _parse_dollar(orig_bio["salaries"][prior_seasons[-1]]) if prior_seasons else 0
            bird_ok = signing.bird_rights_type in ("QVFA", "EQVFA")
            raise_pct = ((new_sal - prev_sal) / prev_sal) if prev_sal else 0
            team_salary_after = _compute_team_salary(from_team, bios, season)
            cap = ctx["cap_levels"].get(season, {}).get("cap")
            at_or_above_cap = cap is not None and team_salary_after >= cap
            if bird_ok and new_sal > 0 and prev_sal > 0 and raise_pct > 0.20 and at_or_above_cap:
                byc_credit = max(prev_sal, round(0.5 * new_sal))
                if byc_credit < new_sal:
                    matching_outgoing[from_team] = matching_outgoing.get(from_team, 0) - (new_sal - byc_credit)
                    checks.append(CheckResult(
                        check=f"byc_{slug}", passed=True,
                        message=(f"{from_team}: Base Year Compensation applies to {slug} (§ 4.2) — "
                                  f"outgoing credit for salary matching is ${byc_credit:,} (greater of "
                                  f"previous salary ${prev_sal:,} or 50% of new salary ${round(0.5*new_sal):,}), "
                                  f"not the full new salary ${new_sal:,}."),
                    ))

    # ── Minimum contract exception (§ 4.2) ──────────────────────────────────────
    # A player on a minimum contract of 2 seasons or fewer doesn't count as
    # incoming salary for matching purposes — real cap/hard-cap accounting
    # below (the `inc` used for the hard-cap delta) still uses the true
    # salary, since that's what actually lands on the acquiring team's books.
    # Kept as a separate dict, same pattern as `matching_outgoing` (BYC)
    # above, so the two uses never get conflated.
    matching_incoming = dict(incoming)
    for team, slugs in in_players.items():
        for slug in slugs:
            if _is_exempt_minimum_contract(slug, season, bios):
                sal = _parse_dollar((bios.get(slug, {}).get("salaries") or {}).get(season, ""))
                if sal:
                    matching_incoming[team] = matching_incoming.get(team, 0) - sal
                    checks.append(CheckResult(
                        check=f"min_contract_exempt_{slug}", passed=True,
                        message=(f"{team}: {slug}'s minimum contract (≤ 2 seasons) doesn't count "
                                 f"as incoming salary for matching purposes (§ 4.2) — ${sal:,} excluded."),
                    ))

    # ── Salary matching (§ 4.2 / § 4.3) + hard cap ─────────────────────────────
    charge_decisive: dict[str, bool] = {}
    draft_holds = _trade_draft_holds(details, bios, season)
    hard_cap_season = _trade_hard_cap_season(ctx.get("txn_date") or league_today_str())
    cap_span = "the rest of the season" if hard_cap_season == season else f"the {hard_cap_season} season"
    for team in teams:
        out = outgoing.get(team, 0)
        match_out = matching_outgoing.get(team, 0)
        inc = incoming.get(team, 0)
        match_inc = matching_incoming.get(team, 0)
        # Any § 7.1 hold moving in the trade takes up (or frees) cap room, so
        # it counts here as if already moved. `_apply_trade` reads the rosters
        # after the trade and gets the same figure.
        current = _compute_team_salary(team, bios, season) + draft_holds.get(team, 0)
        current_ex_holds = _compute_team_salary_ex_holds(team, bios, season)
        apron_now = _apron_salary_now(team, bios, season, ctx["cap_levels"])
        delta = inc - out
        charge = erc_charge.get(team, 0)

        if delta > 0 or charge > 0:
            # Empty Roster Charge (§ 2.1a) folds straight into the projected
            # figure — it's guaranteed money the team is on the hook for the
            # moment the roster dips below 14, so it counts toward both the
            # apron-triggered hard cap and the league-wide Hard Cap exactly
            # like a real contract would.
            projected_ex_holds = current_ex_holds + delta + charge
            # Both the apron-triggered hard cap and the league-wide Hard Cap
            # (§ 1.3: "active player salaries plus dead cap") are computed on
            # the ex-holds figure — a free-agent hold isn't an active salary.
            hc = _hard_cap_check(team, projected_ex_holds, season,
                                 ctx["team_state"], ctx["cap_levels"])
            checks.append(hc or CheckResult(
                check=f"hard_cap_{team.lower()}", passed=True,
                message=f"{team}: projected salary ${projected_ex_holds:,} within hard-cap limits.",
            ))
            lhc = _universal_hard_cap_check(team, projected_ex_holds, season, ctx["cap_levels"])
            if lhc:
                checks.append(lhc)

            # Was the charge actually decisive — would this team have cleared
            # the hard cap without it? Drives whether the empty_roster_charge_
            # check below reads as a mere assumption or the reason the trade
            # fails (§ 2.1a) — surfaced so the UI doesn't show a plain "passed"
            # checkmark next to the very thing that sank the trade.
            if charge > 0 and (hc is not None or lhc is not None):
                projected_without_charge = current_ex_holds + delta
                hc_wo = _hard_cap_check(team, projected_without_charge, season,
                                        ctx["team_state"], ctx["cap_levels"])
                lhc_wo = _universal_hard_cap_check(team, projected_without_charge, season, ctx["cap_levels"])
                charge_decisive[team] = hc_wo is None and lhc_wo is None

        if inc > 0:
            exc_type = (details.exceptions or {}).get(team)
            tpe_id = (details.tpe_usage or {}).get(team)
            if exc_type and tpe_id:
                checks.append(CheckResult(
                    check=f"salary_matching_{team.lower()}", passed=False, level="error",
                    message=(f"{team}: cannot combine a Trade Exception with another exception "
                              "in the same trade (§ 4.1a)."),
                ))
            elif tpe_id:
                checks.append(_check_tpe_absorption(team, match_inc, out, tpe_id,
                                                    ctx.get("trade_exceptions", {}), season,
                                                    ctx.get("txn_date")))
            else:
                sm = None
                absorbed, matched_inc, split_err = _exception_absorption_split(
                    details, team, match_inc, in_players, bios, season)
                if split_err:
                    checks.append(CheckResult(
                        check=f"salary_matching_{team.lower()}", passed=False,
                        level="error", message=split_err,
                    ))
                elif exc_type and matched_inc > 0:
                    # Hybrid (§ 4.2a): the named players are funded by the
                    # exception, the remainder still has to match on its own.
                    # Reported as two checks so it's visible which rule each
                    # half of the trade cleared.
                    checks.append(_check_exception_absorption(
                        team, absorbed, exc_type, current, apron_now,
                        ctx["cap_levels"].get(season, {}), ctx.get("team_state"), season, bios=bios))
                    sm = _check_salary_matching(team, match_out, matched_inc, current,
                                                 ctx["cap_levels"], season,
                                                 exception_type=None, team_state=ctx.get("team_state"),
                                                 team_salary_ex_holds_before=apron_now)
                    checks.append(sm or CheckResult(
                        check=f"salary_matching_{team.lower()}", passed=True,
                        message=(f"{team}: remaining incoming ${matched_inc:,} matches outgoing "
                                 f"${match_out:,} (§ 4.2/4.3); ${absorbed:,} absorbed separately."),
                    ))
                else:
                    sm = _check_salary_matching(team, match_out, match_inc, current, ctx["cap_levels"], season,
                                                 exception_type=exc_type, team_state=ctx.get("team_state"),
                                                 team_salary_ex_holds_before=apron_now, bios=bios)
                    checks.append(sm or CheckResult(
                        check=f"salary_matching_{team.lower()}", passed=True,
                        message=f"{team}: incoming ${match_inc:,} matches outgoing ${match_out:,} (§ 4.2/4.3).",
                    ))

                # § 4.3 contagion (below First Apron, any trade — not just
                # aggregation): legal under § 4.2 tiered matching, but still
                # locks the team to the First Apron for the rest of the
                # season once submitted. Mirrors the § 4.4 aggregation
                # warning below, one apron tier up and without the 2+-leg
                # requirement. Salary an exception funded doesn't count here —
                # that path has its own dedicated trigger — nor does it apply
                # when the incoming salary was genuinely absorbed via cap room
                # (§ 4.2): real NBA cap-room acquisitions never touch the
                # apron either, so a clean room-based trade gets the same
                # carve-out as the named exceptions.
                # The test is on the real salaries that move, not the
                # matching figures: the § 4.2 minimum-contract exemption is
                # "for matching purposes" only, so a minimum player still
                # counts toward incoming here (Killer, 2026-12-18).
                trig_inc = _apron1_trigger_incoming(details, team, inc, in_players, bios, season)
                if not split_err and (sm is None or sm.passed):
                    apron1 = ctx["cap_levels"].get(season, {}).get("apron1")
                    cap = ctx["cap_levels"].get(season, {}).get("cap")
                    if (apron1 is not None and apron_now < apron1 and trig_inc > out + 250_000
                            and not _cap_room_absorbed(current, out, trig_inc, cap)):
                        over = trig_inc - out - 250_000
                        already = ((ctx.get("team_state") or {}).get(team, {}).get(hard_cap_season, {}).get("hard_cap")
                                   == "first_apron")
                        checks.append(CheckResult(
                            check=f"apron1_contagion_{team.lower()}", passed=False, level="warning",
                            message=(f"{team} is below the First Apron (${apron_now:,} < ${apron1:,}) "
                                     f"but {'matched ' if trig_inc != inc else ''}incoming ${trig_inc:,} exceeds "
                                     f"outgoing + $250K (${out + 250_000:,}) by ${over:,} — legal under standard tiered "
                                     f"matching (§ 4.2), but triggers a First Apron hard cap for {cap_span} "
                                     "(§ 1.4, § 4.3 contagion) once submitted."
                                     + (f" {team} is already hard-capped at the First Apron for {hard_cap_season}."
                                        if already else "")),
                        ))

        # ── 2nd-apron aggregation (§ 4.4) ──────────────────────────────────────
        # A team may not aggregate (combine) two or more outgoing salaries to
        # match a single incoming salary while at/above the second apron — each
        # outgoing leg's salary must independently satisfy the match against the
        # same incoming total. Since an apron-2 team is always also above the
        # first apron, that per-leg test is exactly the § 4.3 flat-limit branch
        # of _check_salary_matching, called once per player instead of once with
        # the summed outgoing total — so this reuses the real matching logic
        # rather than a second copy of it. A team below the second apron that
        # needs the sum (i.e. no single leg independently clears the match) is
        # legal now but triggers a Second Apron hard cap for the rest of the
        # season (§ 1.4, § 4.4 contagion) — flagged as a warning here.
        out_slugs = out_players.get(team, [])
        if match_inc > 0 and len(out_slugs) >= 2:
            failing = _aggregating_legs(team, out_slugs, out, inc, match_inc, current,
                                        apron_now, bios, ctx["cap_levels"], season)
            apron2 = ctx["cap_levels"].get(season, {}).get("apron2")
            at_apron2 = apron2 is not None and apron_now >= apron2

            if failing and at_apron2:
                checks.append(CheckResult(
                    check=f"apron2_aggregation_{team.lower()}", passed=False, level="error",
                    message=(f"{team} is at/above the 2nd apron (${apron_now:,} ≥ ${apron2:,}) and is "
                             f"aggregating {len(out_slugs)} outgoing salaries to match ${match_inc:,} incoming "
                             f"(§ 4.4) — combining salaries is prohibited above the 2nd apron, and "
                             f"{', '.join(failing)} would not independently clear the match."),
                ))
            elif failing:
                checks.append(CheckResult(
                    check=f"apron2_aggregation_{team.lower()}", passed=False, level="warning",
                    message=(f"{team} is aggregating {len(out_slugs)} outgoing salaries to match ${match_inc:,} "
                             "incoming — legal below the 2nd apron, but triggers a Second Apron hard cap "
                             f"for {cap_span} (§ 1.4, § 4.4 contagion) once submitted."),
                ))
            else:
                checks.append(CheckResult(
                    check=f"apron2_aggregation_{team.lower()}", passed=True,
                    message=(f"{team} is trading {len(out_slugs)} players — each outgoing salary "
                             "independently satisfies the match, no aggregation needed (§ 4.4)."),
                ))

    # ── Roster size (Article II) ───────────────────────────────────────────────
    # In-season the standard-roster limit is ROSTER_MAX (15), a hard block: the
    # receiving team names its release in the trade itself (`releases`), which
    # is what `roster_after` already counts. In the offseason it rises to
    # ROSTER_OFFSEASON_MAX (20); teams must trim back to 15 before the season.
    # So out of season: ≤15 passes, 16–20 is a warning (a net gain into that
    # band is flagged; a balanced swap that leaves an already-over roster
    # unchanged is a quiet note), and anything above 20 is a hard block.
    in_season = season_calendar.is_regular_season(ctx.get("txn_date") or league_today_str())
    for team in roster_teams:
        before = _count_standard_roster(team)
        after = roster_after[team]
        key = f"roster_size_{team.lower()}"
        k = released_std[team]
        counting = f" (counting {k} release{'s' if k != 1 else ''})" if k else ""
        if in_season and after > ROSTER_MAX:
            checks.append(CheckResult(
                check=key, passed=False, level="error",
                message=(f"{team} would carry {after} standard players{counting}, over the "
                         f"{ROSTER_MAX}-man regular-season limit (§ 2.1) — add a release to the trade."),
            ))
        elif after > ROSTER_OFFSEASON_MAX:
            checks.append(CheckResult(
                check=key, passed=False, level="error",
                message=(f"{team} would carry {after} standard players{counting}, over the "
                         f"{ROSTER_OFFSEASON_MAX}-player offseason maximum — release a player first."),
            ))
        elif after > ROSTER_MAX and after > before:
            checks.append(CheckResult(
                check=key, passed=False, level="warning",
                message=(f"{team} would go from {before} to {after} standard players{counting} — over the "
                         f"{ROSTER_MAX}-man regular-season limit (offseason ceiling {ROSTER_OFFSEASON_MAX}); "
                         f"trim to {ROSTER_MAX} before the season."),
            ))
        elif after > ROSTER_MAX:
            checks.append(CheckResult(
                check=key, passed=True,
                message=(f"{team}: {after} standard players after trade{counting} — over the {ROSTER_MAX}-man "
                         f"regular-season limit but within the offseason ceiling of {ROSTER_OFFSEASON_MAX} "
                         "(unchanged by this trade); trim before the season."),
            ))
        else:
            checks.append(CheckResult(
                check=key, passed=True,
                message=f"{team}: {after} standard players after trade{counting} (max {ROSTER_MAX}).",
            ))

        deficiency, charge = erc_deficiency[team], erc_charge[team]
        if deficiency > 0:
            rookie_min = _rookie_min_salary(season, ctx["cap_levels"])
            real_deficiency = max(0, ROSTER_CHARGE_MIN - after)
            if real_deficiency > 0:
                real_note = (f" {real_deficiency} of those slot(s) fall below the {ROSTER_CHARGE_MIN}-player "
                              "real-charge floor, so that portion also lands on the roster as an actual "
                              "Empty Roster Charge (real guaranteed salary), not just a trade-legality assumption.")
            else:
                real_note = (f" {after} is at/above the {ROSTER_CHARGE_MIN}-player real-charge floor, so nothing "
                              "actually posts to the roster — this is a trade-legality assumption only.")
            decisive = charge_decisive.get(team, False)
            if decisive:
                checks.append(CheckResult(
                    check=f"empty_roster_charge_{team.lower()}", passed=False, level="error",
                    message=(f"{team}: {after} standard players after trade — {deficiency} slot(s) below the "
                             f"{ROSTER_MIN}-player trade-legality floor (§ 2.1a). This is the reason the hard-cap "
                             f"check above fails: without this ${charge:,} assumed charge "
                             f"(${rookie_min:,} × {deficiency}), {team} would clear their hard cap; with it, "
                             f"they don't.{real_note}"),
                ))
            else:
                checks.append(CheckResult(
                    check=f"empty_roster_charge_{team.lower()}", passed=True, level="warning",
                    message=(f"{team}: {after} standard players after trade — {deficiency} slot(s) below the "
                             f"{ROSTER_MIN}-player trade-legality floor (§ 2.1a). For hard-cap comparison purposes "
                             f"only, the trade math assumes those slots get filled at the rookie minimum — a "
                             f"hypothetical ${charge:,} (${rookie_min:,} × {deficiency}), already folded into the "
                             f"hard-cap figures above.{real_note}"),
                ))

    # ── Sign-and-trade (§ 3.14 contract rules + § 4.3 receiving restriction) ───
    # Only runs when the submitter declares is_sign_and_trade — nothing here is
    # inferred. `sign_and_trade_signings` is optional even then (the real
    # two-step submission flow may not have collected contract terms at
    # validate-time); the contract-specific checks below simply don't fire for
    # a signing with no entry, but the receiving-team apron restriction below
    # still runs off `sign_and_trade_players`/`is_sign_and_trade` alone.
    if details.is_sign_and_trade:
        for slug, signing in signings_by_slug.items():
            signing_team = signing.team.upper()
            ts_signer = get_season_state(ctx["team_state"], signing_team, season)

            bird_ok = signing.bird_rights_type in ("QVFA", "EQVFA")
            if bird_ok:
                checks.append(CheckResult(
                    check=f"sat_bird_rights_{slug}", passed=True,
                    message=f"{slug}: has at least Early Bird Rights (EQVFA) with {signing_team} (§ 3.14).",
                ))
            else:
                checks.append(CheckResult(
                    check=f"sat_bird_rights_{slug}", passed=False, level="error",
                    message=(f"{slug}: sign-and-trade requires at least Early Bird Rights (EQVFA) with "
                              f"{signing_team} — declared bird_rights_type is {signing.bird_rights_type!r} (§ 3.14)."),
                ))

            mle_funded = signing.signing_method in ("mle", "ntmle", "tmle")
            if mle_funded:
                checks.append(CheckResult(
                    check=f"sat_no_mle_{slug}", passed=False, level="error",
                    message=(f"{slug}: the MLE may not fund any part of a sign-and-trade contract — "
                              f"signing_method is {signing.signing_method!r} (§ 3.14)."),
                ))
            else:
                checks.append(CheckResult(
                    check=f"sat_no_mle_{slug}", passed=True,
                    message=f"{slug}: contract is not funded by the MLE (§ 3.14).",
                ))

            tmle_locked_out = ts_signer.get("mle_type") == "tmle" and ts_signer.get("mle_used", 0) > 0
            if tmle_locked_out:
                checks.append(CheckResult(
                    check=f"sat_tmle_exclusion_{slug}", passed=False, level="error",
                    message=(f"{signing_team}: has already used the Taxpayer MLE this season — may not "
                              "participate in a sign-and-trade (§ 3.14)."),
                ))
            else:
                checks.append(CheckResult(
                    check=f"sat_tmle_exclusion_{slug}", passed=True,
                    message=f"{signing_team}: has not used the Taxpayer MLE this season, eligible to sign-and-trade (§ 3.14).",
                ))

            hold_types = {"UFA", "RFA", "PLAYER_OPT", "TEAM_OPT"}
            real_years = sorted(
                yr for yr in signing.contract.salaries
                if yr >= season and (signing.contract.cap_holds or {}).get(yr) not in hold_types
            )
            length_ok = len(real_years) in (3, 4)
            if length_ok:
                checks.append(CheckResult(
                    check=f"sat_contract_length_{slug}", passed=True,
                    message=f"{slug}: {len(real_years)}-year contract — valid sign-and-trade length (§ 3.14).",
                ))
            else:
                checks.append(CheckResult(
                    check=f"sat_contract_length_{slug}", passed=False, level="error",
                    message=(f"{slug}: sign-and-trade contracts must be 3 or 4 years — this one is "
                              f"{len(real_years)} years ({', '.join(real_years) or 'none'}) (§ 3.14)."),
                ))

            r = _check_contract_raises(signing.contract, bird_pct=False, cur_season=season,
                                       bio=bios.get(slug) or {}, cap_levels=ctx["cap_levels"])
            if r:
                r.check = f"sat_raise_limit_{slug}"
                checks.append(r)

            for sr in _validate_sign(signing, ctx):
                sr.check = f"sat_{sr.check}_{slug}"
                checks.append(sr)

        apron1 = ctx["cap_levels"].get(season, {}).get("apron1")
        if apron1 is not None:
            if details.sign_and_trade_players:
                receiving_teams = sorted({
                    xfer.to_team.upper() for xfer in details.transfers
                    if any(a.type == "player" and a.slug in details.sign_and_trade_players for a in xfer.assets)
                })
            else:
                receiving_teams = sorted({
                    xfer.to_team.upper() for xfer in details.transfers
                    if any(a.type == "player" for a in xfer.assets)
                })
            for team in receiving_teams:
                current_ex_holds = _compute_team_salary_ex_holds(team, bios, season)
                projected = current_ex_holds - outgoing.get(team, 0) + incoming.get(team, 0)
                ok = projected < apron1
                if ok:
                    checks.append(CheckResult(
                        check=f"sat_receiving_apron_{team.lower()}", passed=True,
                        message=(f"{team}: projected salary ${projected:,} is below the First Apron "
                                  f"(${apron1:,}) after the sign-and-trade (§ 4.3)."),
                    ))
                else:
                    checks.append(CheckResult(
                        check=f"sat_receiving_apron_{team.lower()}", passed=False, level="error",
                        message=(f"{team}: sign-and-trade acquisition would leave them at ${projected:,}, "
                                  f"at/above the First Apron (${apron1:,}) — a team may only receive via "
                                  "sign-and-trade if outgoing salary brings them under the threshold (§ 4.3)."),
                    ))

    # ── Stepien Rule (§ 7.2) ────────────────────────────────────────────────────
    checks.extend(_check_stepien_rule(details))

    # ── 7-year advance limit (§ 7.2) ────────────────────────────────────────────
    checks.extend(_check_pick_advance_limit(details, season))

    # ── Pick swaps: each side must hold its pick outright ─────────────────────
    checks.extend(_check_pick_swaps(details))
    checks.extend(_check_pick_terms(details))

    # ── Extension trade freeze (§ 4.5 / § 6.2 rule 11) ──────────────────────────
    checks.extend(_check_extension_trade_restriction(details, ctx))

    # ── Newly signed free agents: 90 days and December 15 (§ 4.5) ──────────────
    checks.extend(_check_fa_signing_trade_restriction(details, ctx))
    checks.extend(_check_conversion_trade_restriction(details, ctx))

    # ── Trade limit: 15 per team per league year (§ 4.5) ────────────────────────
    checks.extend(_check_trade_limit(details, ctx))

    # ── The trade deadline, and players on only a free-agent hold (§ 4.5) ──────
    checks.extend(_check_trade_deadline(details, ctx))
    checks.extend(_check_sign_and_trade_timing(details, ctx))
    checks.extend(_check_traded_holds(details, ctx))

    # ── Releases on the trade (§ 5.1) ──────────────────────────────────────────
    checks.extend(_trade_release_checks(details, ctx["bios"], season, ctx.get("txn_date")))

    return checks


def _validate_option(details: OptionDetails, ctx: dict) -> list[CheckResult]:
    """§ 6.1 option decisions. Real content is TEAM_OPT-only — a PLAYER_OPT
    decision is PDC's own judgment call (the team never even initiates it;
    see docs/pdc-free-agency-spec.md), so this stays a no-op for that branch
    rather than inventing a rule for a process this validator has no
    visibility into. `_apply_option` still independently enforces the exact
    `cap_holds[year] == option_type` match for both types regardless of what
    runs here.

    TEAM_OPT accept has nothing to check: § 1.3's callout is explicit that a
    TEAM_OPT year's salary already counts toward Team Salary before it's
    exercised, so accepting doesn't add a dollar or a roster spot — it only
    clears the option tag. Decline sends the player to free agency, which is
    exactly renounce's roster-count shape (mirrors `_validate_renounce`)."""
    if details.option_type != "TEAM_OPT":
        return []

    checks: list[CheckResult] = []
    bios = ctx["bios"]
    bio = bios.get(details.player) or {}
    holds = bio.get("cap_holds") or {}
    name = bio.get("name") or details.player

    if holds.get(details.year) != "TEAM_OPT":
        checks.append(CheckResult(
            check="option_eligible", passed=False, level="error",
            message=f"{name} has no TEAM_OPT on file for {details.year!r}.",
        ))
        return checks
    checks.append(CheckResult(
        check="option_eligible", passed=True,
        message=f"{name} carries a TEAM_OPT for {details.year} — eligible to exercise or decline.",
    ))
    checks.append(_option_window_check(bio, details.year, ctx.get("txn_date") or league_today_str(), name))

    if details.decision != "decline":
        return checks

    tag, why = _option_fa_tag(bio, details.year)
    cite = "" if "§" in why else " (§ 3.1)"
    if tag is None:
        checks.append(CheckResult(
            check="option_fa_status", passed=False, level="warning",
            message=(f"{why[0].upper() + why[1:]}, so § 3.1 can't say whether he is RFA-eligible. "
                     f"He is recorded as {details.cap_hold_type or 'UFA'} unless you say otherwise."),
        ))
    elif details.cap_hold_type and details.cap_hold_type != tag:
        checks.append(CheckResult(
            check="option_fa_status", passed=False, level="error",
            message=f"{name} can't be a {details.cap_hold_type} hold: {why}, so he is a {tag}{cite}.",
        ))
    elif tag == "RFA":
        checks.append(CheckResult(
            check="option_fa_status", passed=True,
            message=(f"He is RFA-eligible ({why}). He becomes a restricted free agent only if you "
                     f"extend a qualifying offer before July 1, from this menu (§ 3.1)."),
        ))
    else:
        checks.append(CheckResult(
            check="option_fa_status", passed=True,
            message=f"He becomes an unrestricted free agent: {why}{cite}.",
        ))

    hold = _option_hold_preview(details, ctx)
    if hold and hold["needs_eaps"]:
        est = hold["eaps_estimate"]
        hint = (f" This season's average salary is ${est:,}, so his ${hold['prev_salary']:,} is "
                f"probably {hold['suggested']} it." if est else "")
        checks.append(CheckResult(
            check="eaps_assumption", passed=False, level="error",
            message=(f"{details.year} has no EAPS set yet, so the Full Bird hold (§ 3.10) needs an "
                     f"answer: is his ${hold['prev_salary']:,} salary above EAPS (150%) or at or "
                     f"below it (190%)?{hint}"),
        ))
    elif hold:
        checks.append(CheckResult(
            check="eaps_assumption", passed=True,
            message=(f"He leaves a {details.year} free-agent hold of ${hold['amount']:,} (§ 3.10)"
                     + (f" ({hold['note']})." if hold["note"] else ".")),
        ))

    team = _build_team_map().get(details.player)
    if not team:
        return checks
    # Declining a future year's option leaves the player under contract
    # through this season, so the roster doesn't change now. Counting him as
    # gone warned CHA about a shortfall that would never happen (Holmes and
    # Dillingham's 27-28 options, 2026-10-17). Only an option for the current
    # season makes him a free agent today.
    cur = ctx.get("cur_season")
    if cur and _season_start(details.year) > _season_start(cur):
        checks.append(CheckResult(
            check="roster_minimum", passed=True,
            message=(f"{name} stays under contract through {cur}, so declining his {details.year} "
                     f"option doesn't change {team}'s roster now."),
        ))
        return checks
    after = _standard_count_after_departure(team, bios.get(details.player) or {})
    if after < ROSTER_CHARGE_MIN:
        short = ROSTER_CHARGE_MIN - after
        per = _rookie_min_salary(details.year, ctx["cap_levels"])
        checks.append(CheckResult(
            check="roster_minimum", passed=False, level="warning",
            message=(f"Declining leaves {team} with {after} standard players, below the {ROSTER_CHARGE_MIN}-player "
                     f"floor — an Empty Roster Charge of ${per:,} per open slot "
                     f"(${per * short:,} total) applies immediately and counts toward hard cap "
                     f"and apron comparisons (§ 2.1a)."),
        ))
    elif after < ROSTER_MIN:
        checks.append(CheckResult(
            check="roster_minimum", passed=False, level="warning",
            message=(f"Declining leaves {team} with {after} standard players, below the {ROSTER_MIN}-player "
                     f"minimum. No dollar charge applies above {ROSTER_CHARGE_MIN}, but every FO member "
                     f"takes an activity strike if the shortfall lasts a week (§ 2.1)."),
        ))
    else:
        checks.append(CheckResult(
            check="roster_minimum", passed=True,
            message=f"Declining leaves {team} with {after} standard players, at or above the {ROSTER_MIN}-player minimum.",
        ))
    return checks


def _validate_pick(details: PickDetails, ctx: dict) -> list[CheckResult]:
    # A draft pick conveys draft rights only — no contract, no salary ($0 cap
    # impact), and the player lands as "draft-rights" rather than a standard
    # roster player. Cap and roster-size checks belong to the later `sign_pick`
    # step, not here. `details.contract` is None for picks (see PickDetails).
    return []


def _check_conversion_length(details: ConvertTwoWayDetails, bio: dict) -> Optional[CheckResult]:
    """§ 2.2: a two-way converted on the minimum keeps the length of the
    two-way deal it replaces. A longer deal needs cap room or an exception.
    None when the two-way's own length can't be read off the bio."""
    if details.signing_method != "minimum":
        return None
    prior = _current_two_way_deal(bio)
    if not prior:
        return None
    was = _contract_year_count(SimpleNamespace(**prior))
    now = _contract_year_count(details.contract)
    if was not in (1, 2) or was == now:
        return None
    return CheckResult(
        check="conversion_length", passed=False, level="error",
        message=(f"This two-way deal runs {was} year{'s' if was != 1 else ''}, so a minimum "
                 f"conversion has to as well; this contract runs {now} (§ 2.2)."),
    )


def _validate_convert_twoway(details: ConvertTwoWayDetails, ctx: dict) -> list[CheckResult]:
    checks = []
    bios = ctx["bios"]; season = ctx["cur_season"]

    team_map = _build_team_map()
    team = team_map.get(details.player)

    old_sal = _parse_dollar((bios.get(details.player, {}).get("salaries") or {}).get(season, ""))
    new_sal = _parse_dollar(details.contract.salaries.get(season, ""))
    delta = new_sal - old_sal

    if team:
        books = _signing_books(team, details.player, details.contract.salaries, bios, season,
                               ctx["cap_levels"])
    if delta > 0 and team:
        r = _hard_cap_check(team, books.projected_ex_holds, season,
                            ctx["team_state"], ctx["cap_levels"])
        if r:
            checks.append(r)
        r = _universal_hard_cap_check(team, books.projected_ex_holds, season, ctx["cap_levels"])
        if r:
            checks.append(r)

    if team and details.signing_method == "bae":
        cl = ctx["cap_levels"].get(season, {})
        r = _check_bae_eligibility(team, books.funding_base_ex_holds, cl, ctx["team_state"], season)
        if r:
            checks.append(r)

    if team:
        r = _roster_size_check(team, _count_standard_roster(team) + 1,
                               "converting this two-way contract", ctx.get("txn_date"))
        if r:
            checks.append(r)

        # § 2.2: the new deal is a standard contract and needs funding like
        # any other signing. Ryan's, Martin's and Bradley's all came through
        # with nothing checking the exception's room, length or amount.
        for r in (
            _check_signing_method_declared(team, details.signing_method, "player"),
            _check_signing_method_funding(
                team, details.signing_method, new_sal, books.funding_base,
                books.funding_base_ex_holds, season, ctx["cap_levels"], ctx["team_state"],
                unrenounced_holds=books.other_holds, bios=bios),
            _signing_length_check(team, details.signing_method, details.contract, books, season, ctx),
        ):
            if r:
                checks.append(r)

    r = _check_conversion_length(details, bios.get(details.player) or {})
    if r:
        checks.append(r)
    r = _check_max_salary(details, bios, season, ctx["cap_levels"])
    if r:
        checks.append(r)

    r = _check_contract_raises(details.contract, bird_pct=False, cur_season=season,
                               bio=bios.get(details.player) or {}, cap_levels=ctx["cap_levels"])
    if r:
        checks.append(r)

    # Missing until now — _validate_sign/_validate_offer_sheet/_validate_extension
    # all run this, but the new standard contract a two-way conversion produces
    # never got the same § 3.12 floor check. `contract.type` here is "player"
    # (the standard deal being signed into), not "two-way", so the function's
    # own two-way exemption doesn't apply — this genuinely checks the new deal.
    r = _check_minimum_salary(details.contract, details.player, bios, season, ctx["cap_levels"],
                              txn_date=ctx.get("txn_date"), signing_method=details.signing_method)
    if r:
        checks.append(r)

    r = _check_declared_experience(details.contract, details.player, bios)
    if r:
        checks.append(r)

    return checks


def _player_awards(slug: str) -> dict[str, set]:
    """{season: {award, ...}} from the build's players/player_awards.csv."""
    path = DERIVED_DIR / "players" / "player_awards.csv"
    out: dict[str, set] = {}
    if not path.exists():
        return out
    with path.open(newline="") as f:
        for row in csv.DictReader(f):
            if row.get("SLUG") == slug:
                out.setdefault(row.get("SEASON", ""), set()).add(row.get("AWARD", ""))
    return out


_ALL_NBN = {"All-NBN First Team", "All-NBN Second Team", "All-NBN Third Team"}


def _rose_rule(slug: str, first_season: str, cur_season: str, awards: Optional[dict] = None) -> dict:
    """§ 6.2's rookie-scale exception (the NBA's "Rose rule"): up to 30% of
    the cap, not 25%, for a player who was MVP in any of the three seasons
    before the extension starts, or All-NBN or Defensive Player of the Year
    in the season just before it or in two of those three. `possible` is
    True while the season just before it hasn't had its awards yet."""
    awards = _player_awards(slug) if awards is None else awards
    prior = [_season_shift(first_season, -i) for i in (1, 2, 3)]
    got = [awards.get(sz, set()) for sz in prior]
    mvp = any("Most Valuable Player" in a for a in got)
    nbn = [bool(a & _ALL_NBN) for a in got]
    dpoy = ["Defensive Player of the Year" in a for a in got]
    met = mvp or nbn[0] or sum(nbn) >= 2 or dpoy[0] or sum(dpoy) >= 2
    return {"met": met, "possible": not met and _season_start(prior[0]) >= _season_start(cur_season),
            "decides": prior[0]}


def _extension_max_salary(slug: str, bio: dict, first_season: Optional[str], cur_season: str,
                          cap_levels: dict, rookie_scale: bool) -> dict:
    """§ 3.11's maximum for Year 1 of an extension: the first extended
    season's cap and the player's experience entering it. While that cap is
    unset, the current season's stands in (as § 1.4 projects an unset
    season), which only understates it — so a breach then is a warning."""
    none = {"amount": None, "rose": None, "rose_amount": None}
    if not first_season:
        return {**none, "why": "the first extended season is unknown"}
    cl = cap_levels.get(first_season) or {}
    cap, cap_basis = cl.get("cap"), ("estimate" if cl.get("is_estimate") else "real")
    if not cap:
        cap, cap_basis = (cap_levels.get(cur_season) or {}).get("cap"), "stand-in"
    if not cap:
        return {**none, "why": f"no Salary Cap is set for {first_season} or {cur_season}"}
    exp = _qo_years_exp(bio, first_season)
    if exp is None:
        return {**none, "why": "the player's years of experience aren't on file"}
    pct = _max_salary_pct(exp)
    rose = _rose_rule(slug, first_season, cur_season) if rookie_scale else None
    if rose and rose["met"]:
        pct = max(pct, 0.30)
    return {
        "amount": int(cap * pct),
        "label": (f"{round(pct * 100)}% of the cap, {exp} years of experience"
                  + (", meets the § 6.2 rookie-scale criteria" if rose and rose["met"] else "")),
        "basis_note": {"real": "", "estimate": f" — on the ESTIMATED {first_season} cap",
                       "stand-in": f" — on the {cur_season} cap, standing in until {first_season}'s is set"}[cap_basis],
        "cap_basis": cap_basis, "rose": rose,
        "rose_amount": int(cap * 0.30) if rose else None,
    }


def _extension_frame(slug: str, team: str, bio: dict, cur_season: str,
                     attested_contract_start: Optional[str] = None) -> dict:
    """The derived facts every extension check and the fact sheet are built
    from — computed once so a check and the sheet beside it can never
    disagree (nbn-today/docs/poext-extension-pipeline.md § 5.2).

    Returns {contract_start, start_basis, start_evidence, contract_end,
    contract_length, position_in_deal, final_gtd_year, first_extended_season,
    prior_salary, attestation_contradicted, rookie_scale}.

    Contract start comes from `_contract_start`, not `_bird_tenure`: the two
    walk the same ledger but disagree on a re-signing, which continues a
    Bird clock and starts a new contract. Reading the Bird clock here dated
    Markkanen's 23-24 re-signing with SAC back to 20-21 and called Year 4 of
    5 "Year 7 of 8" (2026-12-03).
    """
    team = team.upper()
    start = _contract_start(slug, team, bio)
    start_season = start["season"]
    start_basis = start["basis"]
    start_evidence = start["evidence"]
    attestation_contradicted = False
    if start_season is None and attested_contract_start:
        # D15: an attestation is never trusted as a definite basis, but it IS
        # checked against whatever partial ledger history the player has (a
        # trade, a release) that bounds when the current spell could have
        # begun — that's the one case promoted to error.
        events = _player_acquisition_index().get(slug, [])
        bound = None
        for date, kind, ev_team in sorted(events, key=lambda e: e[0]):
            if kind in ("trade", "release") or (kind == "sign" and ev_team != team):
                bound = _signing_season_of(date) if kind == "sign" else _season_start_of(date)
        if bound and _season_start(attested_contract_start) < _season_start(bound):
            attestation_contradicted = True
        start_season = attested_contract_start
        start_basis = "attested"
        start_evidence = f"submitting team attests the deal began {attested_contract_start}"

    contract_years = _extension_contract_years(bio)
    contract_end = contract_years[-1] if contract_years else None
    contract_length = None
    position_in_deal = None
    if start_season and contract_end:
        contract_length = _season_start(contract_end) - _season_start(start_season) + 1
        position_in_deal = _season_start(cur_season) - _season_start(start_season) + 1

    final_gtd_year = _final_guaranteed_year(bio)
    first_extended_season = _season_shift(final_gtd_year, 1) if final_gtd_year else None
    # The last year he will actually be paid under the old deal. An option past
    # it is declined by the extension, so its salary is never paid (Durant's
    # $44.6M 27-28 option put his ceiling $4.7M too high, 2026-12-25).
    last_paid = final_gtd_year or contract_end
    prior_salary = _parse_dollar((bio.get("salaries") or {}).get(last_paid, "")) if last_paid else 0

    frame = {
        "contract_start": start_season,
        "start_basis": start_basis,
        "start_evidence": start_evidence,
        "attestation_contradicted": attestation_contradicted,
        "contract_end": contract_end,
        "contract_length": contract_length,
        "position_in_deal": position_in_deal,
        "final_gtd_year": final_gtd_year,
        "first_extended_season": first_extended_season,
        "prior_salary": prior_salary,
    }
    frame["rookie_scale"] = _extension_is_rookie_scale(bio, frame)
    return frame


def _extension_season(details: ExtensionDetails, ctx: dict) -> str:
    """The league year an extension is judged in: the one it was submitted
    in, when it came through PO-EXT, else the context's current one."""
    if details.submitted_date:
        return _season_for_date(details.submitted_date)
    return ctx["cur_season"]


def _extend_and_trade_limits(details: ExtensionDetails, ctx: dict, rookie_scale: bool) -> Optional[dict]:
    """§ 6.2's extend-and-trade limits, or None when they don't apply:
    `{why, until, last_season, year1_pct, raise_pct}`.

    They cover an extend-and-trade, and a veteran extension within six months
    of his team trading for him, which would otherwise be a way around them.
    `last_season` counts four seasons from the one the extension is signed in.
    `year1_pct` is None for a rookie-scale extension, which has no ceiling."""
    last_season = _season_shift(_extension_season(details, ctx), 3)
    if details.kind == "extend_and_trade":
        return {"why": "This is an extend-and-trade", "until": None, "last_season": last_season,
                "year1_pct": None if rookie_scale else 120, "raise_pct": 0.05}
    if rookie_scale:
        return None
    team = details.team.upper()
    signed = details.submitted_date or ctx.get("txn_date") or league_today_str()
    trades = [d for d, kind, t in _player_acquisition_index().get(details.player, [])
              if kind == "trade" and t == team and d <= signed]
    if not trades:
        return None
    until = _add_months(datetime.strptime(max(trades), "%Y-%m-%d"), 6).date().isoformat()
    if signed >= until:
        return None
    return {"why": f"{team} traded for him on {max(trades)}, so the extend-and-trade limits apply until {until}",
            "until": until, "last_season": last_season, "year1_pct": 120, "raise_pct": 0.05}


def _extension_other_salary(team: str, player: str, bios: dict, season: str) -> int:
    """Everyone else's salary in the first extended season, on the Hard Cap
    measure (§ 1.3: no free-agent or draft-rights holds).

    The player's own figure for that season is the option year or the hold the
    extension replaces, so leaving it in counted him twice (2026-12-25)."""
    return _compute_team_salary_ex_holds(team, bios, season) - _salary_ex_hold(player, bios, season)


def _salary_ex_hold(slug: str, bios: dict, season: str) -> int:
    """One player's part of `_compute_team_salary_ex_holds`."""
    bio = bios.get(slug) or {}
    if (bio.get("cap_holds") or {}).get(season) in _FA_HOLD_TYPES:
        return 0
    return _parse_dollar((bio.get("salaries") or {}).get(season, ""))


def _extension_payer(details: ExtensionDetails, ctx: dict, season: str) -> tuple[str, int]:
    """(team, everyone else's salary) for the team that will pay the extended
    term in `season`. Normally the team extending him. For an extend-and-trade
    (`ctx["with_trade"]`) it's the team he is traded to, after the trade."""
    bios, team = ctx["bios"], details.team.upper()
    trade = ctx.get("with_trade")
    if not trade:
        return team, _extension_other_salary(team, details.player, bios, season)
    _, _, out_players, in_players = _trade_flows(trade, bios, season)
    payer = next((t for t, slugs in in_players.items() if details.player in slugs), team)
    arriving = [s for s in in_players.get(payer, []) if s != details.player]
    return payer, (_compute_team_salary_ex_holds(payer, bios, season)
                   + sum(_salary_ex_hold(s, bios, season) for s in arriving)
                   - sum(_salary_ex_hold(s, bios, season) for s in out_players.get(payer, [])))


def _validate_extension(details: ExtensionDetails, ctx: dict) -> list[CheckResult]:
    """§ 6.2 / § 6.3. See nbn-today/docs/poext-extension-pipeline.md § 5 for
    the full information flow this mirrors.

    Deliberately does NOT reuse `_validate_sign`: an extension adds years to
    a live contract rather than replacing a current-season figure, and every
    cap figure in `_validate_sign` is built around replacement (measured
    against production 2026-08-07: that shape reported a team $18.9M
    *cheaper* for extending a player). No roster-count check and no
    existing-hold backout — this consumes neither (§ 2.10)."""
    checks: list[CheckResult] = []
    bios = ctx["bios"]
    team = details.team.upper()
    player = details.player
    bio = bios.get(player) or {}
    cur_season = _extension_season(details, ctx)
    cap_levels = ctx["cap_levels"]

    # § 2.4: only the incumbent may extend — checked here too, not just in
    # _apply_extension, so a team mismatch shows up in the live rubric before
    # submit rather than as a 422 surprise after. See _apply_extension's
    # docstring for why this is a match check (team is real client input for
    # this type) rather than the sign_pick/convert_twoway pattern of never
    # accepting one.
    holder = _build_team_map().get(player)
    if holder != team:
        checks.append(CheckResult(
            check="extension_team_match", passed=False, level="error",
            message=f"{player} is on {holder or 'no roster'}, not {team} — an extension can only "
                    f"be entered for the player's actual current team.",
        ))
        return checks

    if not details.contract.salaries:
        checks.append(CheckResult(
            check="contract_has_salary_years", passed=False, level="error",
            message="This extension has no salary years — nothing would actually be signed. Add at least one season.",
        ))
        return checks

    frame = _extension_frame(player, team, bio, cur_season, details.attested_contract_start)
    checks.append(_extension_eligibility_check(player, frame, cur_season, details.attested_contract_start))

    # ── extension_kind (§ 6.3) ──────────────────────────────────────────────
    # The kind decides the window, so it can't be the team's word: a rookie
    # declared "veteran" in his final year would get the expiring-veteran
    # June 30 deadline instead of the day before opening night.
    rookie_scale = _extension_is_rookie_scale(bio, frame)
    name = _display_name(bio.get("name") or player)
    if details.kind == "rookie_scale" and not rookie_scale:
        checks.append(CheckResult(
            check="extension_kind", passed=False, level="error",
            message=(f"{name} isn't finishing a first-round rookie-scale deal, so this can't be a "
                     f"rookie-scale extension (§ 6.3). Enter it as a veteran extension."),
        ))
    elif details.kind == "veteran" and rookie_scale:
        checks.append(CheckResult(
            check="extension_kind", passed=False, level="error",
            message=(f"{name} is finishing his first-round rookie-scale deal, so this is a rookie-scale "
                     f"extension (§ 6.3), with its window closing the day before opening night."),
        ))
    elif rookie_scale:
        checks.append(CheckResult(
            check="extension_kind", passed=True,
            message=f"{name} is finishing his first-round rookie-scale deal — a rookie-scale extension (§ 6.3)."))

    # ── extension_rfa_hold (§ 3.1) ──────────────────────────────────────────
    # A trailing RFA tag needs the player to still be RFA-eligible when the
    # extension ends. After a multi-year extension he almost never is.
    for hold_season, tag in sorted((details.contract.cap_holds or {}).items(), key=lambda kv: _season_start(kv[0])):
        if tag != "RFA" or _finishes_rookie_scale(bio, hold_season):
            continue
        exp = _qo_years_exp(bio, hold_season)
        if exp is None:
            checks.append(CheckResult(
                check="extension_rfa_hold", passed=False, level="warning",
                message=(f"{name}'s NBA experience isn't on file, so the {hold_season} RFA hold can't be "
                         f"checked against § 3.1's under-4-years test — confirm it by hand."),
            ))
        elif exp >= 4:
            checks.append(CheckResult(
                check="extension_rfa_hold", passed=False, level="error",
                message=(f"{name} will have {exp} years of experience entering {hold_season}, so he is a "
                         f"UFA then, not an RFA (§ 3.1). Make the trailing hold UFA."),
            ))
        else:
            checks.append(CheckResult(
                check="extension_rfa_hold", passed=True,
                message=f"{name} will have {exp} years of experience entering {hold_season} — RFA-eligible (§ 3.1)."))

    # ── extension_supersedes_qo (§ 3.1) ─────────────────────────────────────
    # Said out loud so the committee sees it: the extension replaces the RFA
    # season the QO was attached to, and _apply_extension retires the QO.
    cutoff = frame["first_extended_season"]
    for qo_season, rec in sorted((bio.get("qualifying_offers") or {}).items()):
        if rec.get("status") == "extended" and cutoff and _season_start(qo_season) >= _season_start(cutoff):
            checks.append(CheckResult(
                check="extension_supersedes_qo", passed=True, level="info",
                message=(f"{name} has an extended {qo_season} qualifying offer. The extension replaces "
                         f"it — the QO is marked superseded and can no longer be withdrawn or accepted."),
            ))

    # ── extension_service (rule 3) ──────────────────────────────────────────
    tenure = _bird_tenure(player, team, cur_season, bio)
    if tenure["terminal_team"] != team:
        checks.append(CheckResult(
            check="extension_service", passed=True, level="warning",
            message=f"Can't confirm {player}'s service time with {team} from the ledger — {tenure['evidence']}.",
        ))
    elif tenure["seasons"] is not None and tenure["seasons"] >= 2:
        level = "error" if tenure["basis"] in ("ledger", "draft") else "warning"
        checks.append(CheckResult(
            check="extension_service", passed=True, level=level,
            message=f"{tenure['seasons']} seasons of service with {team} (basis: {tenure['basis']})."
            if level == "error" else
            f"Likely {tenure['seasons']}+ seasons of service with {team}, but basis is {tenure['basis']} — flagged, not blocking.",
        ))
    else:
        level = "error" if tenure["basis"] in ("ledger", "draft") else "warning"
        checks.append(CheckResult(
            check="extension_service", passed=False, level=level,
            message=f"§ 6.2 rule 3 needs ≥ 2 years of service with {team} (or Bird via trade); "
                    f"ledger shows {tenure['seasons']} (basis: {tenure['basis']}).",
        ))

    # ── extension_not_minimum (rule 4) ──────────────────────────────────────
    r = _check_minimum_salary(details.contract, player, bios, cur_season, cap_levels,
                              txn_date=ctx.get("txn_date"), signing_method=None)
    if r:
        checks.append(CheckResult(**{**r.model_dump(), "check": "extension_not_minimum"}))

    # ── extension_min_length (rule 6: >= 2 guaranteed years) ────────────────
    # An option or non-guaranteed year isn't a guaranteed one.
    tagged = set(details.contract.cap_holds or {})
    real_years = [y for y in details.contract.salaries if y not in tagged]
    if len(real_years) < 2:
        checks.append(CheckResult(
            check="extension_min_length", passed=False, level="error",
            message=f"§ 6.2 rule 6 needs at least 2 guaranteed years; this extension has {len(real_years)}.",
        ))
    else:
        checks.append(CheckResult(check="extension_min_length", passed=True,
                                  message=f"{len(real_years)} guaranteed years."))

    # ── extension_max_length (extend-and-trade limits: 4 seasons in all) ────
    limits = _extend_and_trade_limits(details, ctx, rookie_scale)
    if limits:
        # A trailing UFA/RFA line is the hold after the deal, not a season of it.
        seasons = [y for y in details.contract.salaries
                   if (details.contract.cap_holds or {}).get(y) not in _FA_HOLD_TYPES]
        last = max(seasons, key=_season_start) if seasons else None
        ok = not last or _season_start(last) <= _season_start(limits["last_season"])
        checks.append(CheckResult(
            check="extension_max_length", passed=ok, level="error",
            message=(f"{limits['why']}. It can cover at most 4 seasons counting this one, so it must end by "
                     f"{limits['last_season']} (§ 6.2)" + ("." if ok else f", and this one ends in {last}.")),
        ))

    # ── extension_no_rookie_option (§ 6.2) ──────────────────────────────────
    # Otherwise extending him is a way around § 3.1's limit on re-signing him.
    if frame["first_extended_season"] and _declined_rookie_option(player, bio, frame["first_extended_season"]):
        checks.append(CheckResult(
            check="extension_no_rookie_option", passed=False, level="error",
            message=(f"{name}'s {frame['first_extended_season']} rookie-scale option was declined, so his rookie "
                     f"deal can't be extended (§ 6.2). He can be re-signed as a free agent, within § 3.1's limit."),
        ))

    # ── extension_start_season (rule 10) ────────────────────────────────────
    submitted_first = min(details.contract.salaries, key=_season_start) if details.contract.salaries else None
    if frame["first_extended_season"] and submitted_first and submitted_first != frame["first_extended_season"]:
        checks.append(CheckResult(
            check="extension_start_season", passed=False, level="error",
            message=(
                f"§ 6.2 rule 10: new money should start {frame['first_extended_season']} "
                f"(the season after {player}'s final guaranteed year, {frame['final_gtd_year']}), "
                f"not {submitted_first} — putting money in the wrong league year corrupts every "
                f"downstream cap figure."
            ),
        ))
    elif frame["first_extended_season"]:
        checks.append(CheckResult(check="extension_start_season", passed=True,
                                  message=f"Starts {frame['first_extended_season']}, as § 6.2 rule 10 prescribes."))
    else:
        checks.append(CheckResult(
            check="extension_start_season", passed=True, level="warning",
            message=f"Can't determine {player}'s final guaranteed year from the bio — start season not verified.",
        ))

    # ── extension_max_year1 (§ 6.2: the greater of 140% of prior salary and
    # 140% of EAPS, or 120% of each under the extend-and-trade limits; a
    # rookie-scale extension is outside it) ─────────────────────────────────
    yr1_season = frame["first_extended_season"] or submitted_first
    yr1_salary = _parse_dollar(details.contract.salaries.get(yr1_season, "")) if yr1_season else 0
    yr1_cl = cap_levels.get(yr1_season, {}) if yr1_season else {}
    pct1 = (limits or {}).get("year1_pct") or 140
    cap1 = _extension_year1_ceiling(frame["prior_salary"], yr1_cl, pct1)
    if rookie_scale:
        checks.append(CheckResult(
            check="extension_max_year1", passed=True, level="info",
            message=("A rookie-scale extension has no 140% ceiling (§ 6.2) — Year 1 is limited "
                     "only by the maximum salary (§ 3.11)."),
        ))
    elif cap1["ceiling"] is None:
        checks.append(CheckResult(
            check="extension_max_year1", passed=True, level="warning",
            message=(f"No prior-salary figure on file and EAPS for {yr1_season} is unset — the "
                     f"{pct1}% ceiling can't be checked."),
        ))
    elif yr1_salary <= cap1["ceiling"]:
        checks.append(CheckResult(
            check="extension_max_year1", passed=True,
            **({"level": "warning"} if cap1["basis"] == "eaps" and cap1["eaps_estimate"] else {}),
            message=f"Year 1 (${yr1_salary:,}) is within the § 6.2 ceiling of ${cap1['ceiling']:,} "
                    f"({cap1['label']}).",
        ))
    elif not cap1["eaps_set"]:
        # Over the limit on prior salary, but the EAPS half can't be priced yet,
        # and it might be the greater one — so this can't be called illegal.
        checks.append(CheckResult(
            check="extension_max_year1", passed=False, level="warning",
            message=(f"Year 1 (${yr1_salary:,}) is over {pct1}% of prior salary (${cap1['ceiling']:,}). "
                     f"§ 6.2 allows the greater of that and {pct1}% of EAPS, and EAPS for {yr1_season} "
                     f"is unset — so this can't be confirmed either way."),
        ))
    else:
        checks.append(CheckResult(
            check="extension_max_year1", passed=False,
            level="warning" if cap1["eaps_estimate"] else "error",
            message=(f"{'ESTIMATED — not yet finalized: ' if cap1['eaps_estimate'] else ''}"
                     f"Year 1 (${yr1_salary:,}) is over the § 6.2 ceiling of ${cap1['ceiling']:,} "
                     f"({cap1['label']})."),
        ))

    # ── extension_max_salary (§ 3.11; § 6.2's rookie-scale 30% exception) ───
    mx = _extension_max_salary(player, bio, yr1_season, cur_season, cap_levels, rookie_scale)
    if mx["amount"] is None:
        checks.append(CheckResult(
            check="extension_max_salary", passed=True, level="warning",
            message=f"Can't check the § 3.11 maximum: {mx['why']}.",
        ))
    else:
        basis = mx["basis_note"]
        if yr1_salary <= mx["amount"]:
            checks.append(CheckResult(
                check="extension_max_salary", passed=True,
                message=(f"Year 1 (${yr1_salary:,}) is within the maximum of ${mx['amount']:,} "
                         f"({mx['label']}){basis}."),
            ))
        else:
            soft = mx["cap_basis"] != "real"
            # A rookie-scale deal between 25% and 30% is legal only if he
            # meets the Rose criteria — still open while his final rookie
            # season's awards aren't out.
            rose_open = rookie_scale and mx["rose"] and mx["rose"]["possible"] and \
                yr1_salary <= mx["rose_amount"]
            if rose_open:
                level, tail = "warning", (f" It would be legal at up to ${mx['rose_amount']:,} (30%) "
                                          f"if he meets the § 6.2 criteria in {mx['rose']['decides']}.")
            elif soft or not rookie_scale:
                # Veterans: experience is inferred, same as signings (§ 3.11).
                level, tail = "warning", ""
            else:
                level, tail = "error", ""
            checks.append(CheckResult(
                check="extension_max_salary", passed=False, level=level,
                message=(f"Year 1 (${yr1_salary:,}) is over the maximum of ${mx['amount']:,} "
                         f"({mx['label']}){basis}.{tail}"),
            ))

    # ── extension_raises (rule 8: <= 8%, or 5% under the extend-and-trade limits)
    pct = limits["raise_pct"] if limits else 0.08
    r = _check_contract_raises(details.contract, bird_pct=False, cur_season=yr1_season or cur_season,
                               bio=bio, cap_levels=cap_levels, pct=pct)
    if r:
        checks.append(CheckResult(**{**r.model_dump(), "check": "extension_raises"}))

    # ── extension_cap_position (rule 5) ─────────────────────────────────────
    if yr1_season:
        cl = cap_levels.get(yr1_season, {})
        threshold = cl.get("hard_cap") or cl.get("cap")
        is_estimate = bool(cl.get("is_estimate"))
        if not threshold:
            checks.append(CheckResult(
                check="extension_cap_position", passed=True, level="warning",
                message=(
                    f"Cap thresholds for {yr1_season} are unset (${'0'}) in Cap Settings — "
                    f"cannot evaluate the hard-cap/apron position for this extension until "
                    f"the committee enters at least an estimate for that season."
                ),
            ))
        else:
            payer, others = _extension_payer(details, ctx, yr1_season)
            projected = others + yr1_salary
            over_hard = cl.get("hard_cap") and projected > cl["hard_cap"]
            estimate_prefix = "ESTIMATED — not yet finalized: " if is_estimate else ""
            estimate_suffix = " This is provisional and may change once the real figure is announced." if is_estimate else ""
            if over_hard:
                checks.append(CheckResult(
                    # An estimate never hard-blocks the extension — it's a
                    # projection, not the league's actual announced threshold —
                    # so it fails at "warning" severity (forceable) instead of
                    # "error" (blocking). A real threshold still blocks outright.
                    check="extension_cap_position", passed=False,
                    level="warning" if is_estimate else "error",
                    message=f"{estimate_prefix}{payer} projects to ${projected:,} in {yr1_season}, "
                            f"over the league Hard Cap (${cl['hard_cap']:,}).{estimate_suffix}",
                ))
            else:
                checks.append(CheckResult(
                    check="extension_cap_position", passed=True,
                    **({"level": "warning"} if is_estimate else {}),
                    message=f"{estimate_prefix}{payer} projects to ${projected:,} in {yr1_season}"
                            + (f" (Cap: ${cl['cap']:,})" if cl.get("cap") else "") + f".{estimate_suffix}",
                ))
    else:
        checks.append(CheckResult(
            check="extension_cap_position", passed=True, level="warning",
            message="First extended season unknown — cap position not verified.",
        ))

    # ── extension_window (§ 6.3) ────────────────────────────────────────────
    if (details.kind != "rookie_scale" and not rookie_scale
            and _extension_in_final_year(frame, cur_season)):
        # Expiring veteran: hard June 30 deadline, a real calendar date.
        as_of = details.submitted_date or details.announced_date or ctx.get("txn_date") or ""
        deadline_year = _season_start(cur_season) + 2000 + 1
        deadline = f"{deadline_year}-06-30"
        if as_of and as_of > deadline:
            checks.append(CheckResult(
                check="extension_window", passed=False, level="error",
                message=f"§ 6.3: expiring-veteran extensions must be submitted by {deadline}; this is dated {as_of}.",
            ))
        else:
            checks.append(CheckResult(check="extension_window", passed=True,
                                      message=f"Within the § 6.3 expiring-veteran window (by {deadline})."))
    else:
        # Rookie-scale and non-expiring veteran: "any time up to the day before
        # the regular season starts" — opening night off the schedule.
        as_of = details.submitted_date or details.announced_date or ctx.get("txn_date") or league_today_str()
        kind = "rookie-scale" if (details.kind == "rookie_scale" or rookie_scale) else "non-expiring veteran"
        deadline = season_calendar.day_before_opening_night(cur_season)
        if not deadline:
            checks.append(CheckResult(
                check="extension_window", passed=True, level="warning",
                message=(f"§ 6.3's {kind} window closes the day before opening night, and {cur_season} "
                         "has no schedule on file — not verified."),
            ))
        elif as_of > deadline:
            checks.append(CheckResult(
                check="extension_window", passed=False, level="error",
                message=(f"§ 6.3: {kind} extensions must be submitted by {deadline}, the day before "
                         f"opening night; this is dated {as_of}."),
            ))
        else:
            checks.append(CheckResult(
                check="extension_window", passed=True,
                message=f"Within the § 6.3 {kind} window (by {deadline}, the day before opening night).",
            ))

    r = _check_trailing_hold(details.contract)
    if r:
        checks.append(r)

    return checks


def _extension_fact_sheet(details: ExtensionDetails, ctx: dict) -> dict:
    """Keyed on the first extended season, not the current one — see
    nbn-today/docs/poext-extension-pipeline.md § 5.4. Never does its own cap
    math: every figure here is read off the same helpers/frame the validator
    used."""
    bios = ctx["bios"]
    team = details.team.upper()
    player = details.player
    bio = bios.get(player) or {}
    frame = _extension_frame(player, team, bio, _extension_season(details, ctx), details.attested_contract_start)
    yr1_season = frame["first_extended_season"] or (
        min(details.contract.salaries, key=_season_start) if details.contract.salaries else None)
    cl = ctx["cap_levels"].get(yr1_season, {}) if yr1_season else {}
    # Without the player himself, the same figure extension_cap_position adds Year 1 to.
    payer, team_salary = _extension_payer(details, ctx, yr1_season) if yr1_season else (team, None)
    rookie_scale = _extension_is_rookie_scale(bio, frame)
    limits = _extend_and_trade_limits(details, ctx, rookie_scale)
    cap1 = ({"ceiling": None, "basis": None} if rookie_scale
            else _extension_year1_ceiling(frame["prior_salary"], cl, (limits or {}).get("year1_pct") or 140))
    mx = _extension_max_salary(player, bio, yr1_season, _extension_season(details, ctx), ctx["cap_levels"], rookie_scale)
    # Same helper `_signing_fact_sheet` uses — an extension's trailing UFA/RFA
    # hold is auto-priced by `_apply_extension` through the same
    # `_autofill_fa_hold_amounts` a signing goes through, so the office needs
    # to see it (and the needs_eaps case) before submit, not discover a 422
    # asking for `eaps_assumption` afterward. Same bug class fixed for
    # sign_pick/convert_twoway 2026-08-11/12.
    trailing_hold = _preview_fa_hold(
        bio, team, details.contract, ctx["cap_levels"],
        bird_rights_type=details.bird_rights_type, eaps_assumption=details.eaps_assumption,
        slug=player,
    )
    return {
        "player": player,
        "player_name": bio.get("name") or player,
        "team": team,
        "existing_contract": {
            "start": frame["contract_start"],
            "end": frame["contract_end"],
            "final_guaranteed_year": frame["final_gtd_year"],
            "salaries": {y: (bio.get("salaries") or {}).get(y) for y in _extension_contract_years(bio)},
            "basis": frame["start_basis"],
            "evidence": frame["start_evidence"],
        },
        "extended_term": {
            "first_season": yr1_season,
            "salaries": details.contract.salaries,
            "cap_holds": details.contract.cap_holds,
        },
        "trailing_hold": trailing_hold,
        # What `extension_kind` holds the proposal to — the forms preselect it.
        "rookie_scale": rookie_scale,
        "prior_salary": frame["prior_salary"],
        # Both None for a rookie-scale extension, which has no 140% ceiling (§ 6.2).
        "max_year1_ceiling": cap1["ceiling"],
        "max_year1_basis": cap1["basis"],
        # 140, or 120 under the extend-and-trade limits below.
        "max_year1_pct": cap1.get("pct"),
        # `_extend_and_trade_limits`, or None when they don't apply.
        "trade_limits": limits,
        # § 3.11's maximum for Year 1, the same figure extension_max_salary checks.
        "max_salary": {k: mx.get(k) for k in ("amount", "label", "cap_basis", "rose", "rose_amount", "why")},
        "eaps": cl.get("eaps"),
        # The team those figures are for: in an extend-and-trade, the one he goes to.
        "cap_team": payer,
        "team_salary_first_extended_season": team_salary,
        "cap_first_extended_season": cl.get("cap") or None,
        "hard_cap_first_extended_season": cl.get("hard_cap") or None,
        # "real": a real announced figure. "estimated": a committee projection,
        # not yet final (see is_estimate on CapLevel, routers/misc.py). False:
        # nothing on file at all yet, not even an estimate.
        "cap_position_evaluable": (
            "estimated" if cl.get("is_estimate") and (cl.get("cap") or cl.get("hard_cap"))
            else "real" if bool(cl.get("cap") or cl.get("hard_cap"))
            else False
        ),
    }


def _apply_extension(details: ExtensionDetails, txn_date: str, info: dict,
                     txn_id: Optional[str] = None) -> str:
    """Adds the extended term on top of the live contract. No roster, no
    team-state write (D7: a live proposal/extension holds no cap room and
    consumes no roster spot — § 2.10), and — critically — no replacement of
    current-season salary the way `_apply_sign` does. Returns the team."""
    bios = load_player_bios()
    if details.player not in bios:
        raise HTTPException(status_code=422, detail=f"Unknown player slug: {details.player!r}")
    team = details.team.upper()
    if team not in VALID_TEAMS:
        raise HTTPException(status_code=422, detail=f"Unknown team: {team!r}")
    # § 2.4: only the incumbent may extend. Unlike sign_pick/convert_twoway,
    # which never accept a team from the client at all (deriving it from the
    # roster instead, "the player is already on exactly one roster"),
    # ExtensionDetails.team is real client input — the poext pipeline, the
    # office form and transaction-sim all pass it explicitly. So the guard
    # has to be a match check rather than a derivation, but the invariant is
    # the same one _apply_sign enforces for a real conflict (raises 409
    # rather than silently reassigning a player already under contract
    # elsewhere): a mistaken or stale `team` must not silently write real
    # contract money onto the wrong team's books.
    holder = _build_team_map().get(details.player)
    if holder != team:
        raise HTTPException(status_code=422,
                            detail=f"{details.player!r} is on {holder or 'no roster'}, not {team} — "
                                   f"an extension can only be entered for the player's actual current team.")
    if not details.contract.salaries:
        raise HTTPException(status_code=422, detail="Extension contract must include at least one season of salary.")

    bio = bios[details.player]
    final_gtd = _final_guaranteed_year(bio)
    cutoff = _season_shift(final_gtd, 1) if final_gtd else min(details.contract.salaries, key=_season_start)

    past, past_gtd, past_gtd_dates, past_gtd_sched = _retained_history(
        bio, _season_shift(cutoff, -1), details.contract.salaries)
    bio["salaries"] = {**past, **details.contract.salaries}
    bio["cap_holds"] = {**{k: v for k, v in (bio.get("cap_holds") or {}).items() if k < cutoff},
                        **details.contract.cap_holds}
    bio["guaranteed"] = {**past_gtd, **details.contract.guaranteed}
    bio["guarantee_dates"] = {**past_gtd_dates, **details.contract.guarantee_dates}
    bio["guarantee_schedule"] = {**past_gtd_sched, **details.contract.guarantee_schedule}

    # § 3.1: an extended QO on a season the extension now pays is moot. Left
    # as "extended" it could still be withdrawn, and a withdrawal writes the
    # pre-QO hold over the extension's Year 1 and re-tags the season UFA.
    for qo_season, rec in (bio.get("qualifying_offers") or {}).items():
        if rec.get("status") == "extended" and _season_start(qo_season) >= _season_start(cutoff):
            rec.update(status="superseded", superseded_date=txn_date, superseded_by_txn=txn_id)

    bio["contracts"] = (bio.get("contracts") or []) + [{
        "team": team,
        "date": txn_date,
        "kind": "extension",
        "extension_kind": details.kind,
        "bird_rights_type": details.bird_rights_type,
        "salaries": details.contract.salaries,
        "guaranteed": details.contract.guaranteed,
        "guarantee_dates": details.contract.guarantee_dates,
        "guarantee_schedule": details.contract.guarantee_schedule,
        "cap_holds": details.contract.cap_holds,
        "txn_id": txn_id,
    }]

    cap_levels = json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {}
    hold_notes = _autofill_fa_hold_amounts(
        bio, team, details.contract.cap_holds, details.contract.salaries, cap_levels,
        bird_rights_type=details.bird_rights_type, eaps_assumption=details.eaps_assumption,
        slug=details.player,
    )
    if hold_notes:
        bio["cap_hold_notes"] = {**bio.get("cap_hold_notes", {}), **hold_notes}

    save_player_bios(bios)
    log_write(info, f"TXN extension — {details.player} ({team}), new money from {cutoff}")
    return team


def _validate_sign_pick(details: SignPickDetails, ctx: dict) -> list[CheckResult]:
    """Article VII pick signing.

    This ran **no checks at all** until 2026-08-11 — `sign_pick` was simply
    absent from `_VALIDATORS`, so a pick signing skipped the hard cap and the
    roster ceiling that § 1.3 explicitly promises it enforces ("any signing,
    trade, draft pick signing, or two-way conversion"). Structurally it is the
    two-way conversion's twin: the player is already on the roster carrying no
    salary, and the signing adds their Year 1 in one step.
    """
    checks = []
    bios = ctx["bios"]; season = ctx["cur_season"]
    bio = bios.get(details.player) or {}

    team_map = _build_team_map()
    team = team_map.get(details.player)

    # `_apply_sign_pick` refuses anyone not holding draft rights, with a 422 at
    # apply time. Say so here instead: a check the office can read beats an
    # exception after they've filled in a contract, and without it the verdict
    # would come back LEGAL for a signing that cannot be submitted.
    if bio.get("type") != "draft-rights":
        checks.append(CheckResult(
            check="draft_rights", passed=False, level="error",
            message=(f"{details.player} does not hold unsigned draft rights "
                     f"(type: {bio.get('type') or 'unset'}) — only a drafted player "
                     f"can be signed under Article VII."),
        ))

    # Draft rights carry no salary, so the whole Year 1 figure is new money.
    # Read the same way `_apply_sign_pick` will write it rather than assuming
    # Year 1 is the current season — a pick signed before the league year rolls
    # over prices off the season the contract actually starts in.
    old_sal = _parse_dollar((bio.get("salaries") or {}).get(season, ""))
    new_sal = _parse_dollar(details.contract.salaries.get(season, ""))
    delta = new_sal - old_sal

    if team and delta > 0 and details.contract.type != "two-way":
        projected = _signing_books(team, details.player, details.contract.salaries, bios, season,
                                   ctx["cap_levels"]).projected_ex_holds
        r = _hard_cap_check(team, projected, season, ctx["team_state"], ctx["cap_levels"])
        if r:
            checks.append(r)
        r = _universal_hard_cap_check(team, projected, season, ctx["cap_levels"])
        if r:
            checks.append(r)

    # `draft-rights` is roster-exempt (`_ROSTER_EXEMPT_TYPES`), so signing to a
    # standard deal is what puts the player on the 15. A two-way stays exempt.
    if team and details.contract.type != "two-way":
        r = _roster_size_check(team, _count_standard_roster(team) + 1, "signing this pick",
                               ctx.get("txn_date"))
        if r:
            checks.append(r)
    elif details.contract.type == "two-way":
        # § 2.2 applies to a pick signed to a two-way exactly as to a free agent;
        # until 2026-09-25 this path checked neither the slots nor the terms.
        if team:
            r = _two_way_slot_check(team, _count_two_way_roster(team) + 1, "signing this pick")
            if r:
                checks.append(r)
        checks.extend(_check_two_way_terms(details.contract, details.player, team, bio, season))

    r = _check_pick_signing_deadline(bio, ctx.get("txn_date"))
    if r:
        checks.append(r)

    scale = _rookie_scale_contract(bio.get("draft_year"), bio.get("draft_round"),
                                   bio.get("draft_pick"))
    if scale and details.contract.type != "two-way":
        checks.append(_check_rookie_scale_terms(details.contract, scale, bio))
    elif details.contract.type != "two-way":
        # Second-rounders sign off the § 7.1 second-round scale (3- or 4-year
        # minimum structure), not the first-round table. That scale isn't
        # monotonic by years-of-experience — the 4-year option's Year 1 ->
        # Year 2 step is a decrease — so it gets the same exact-match
        # treatment as the first-round scale rather than the § 3.9 ladder,
        # which rejected it outright (a real Year 1 -> Year 2 step here is
        # tens of percent either way). The only other standard deal § 7.1 gives
        # a second-rounder is a two-year minimum; the generic ladder check is
        # left for a player whose draft round isn't on file, or a season with
        # no minimum scale to price against.
        r = (_check_second_round_scale_terms(details.contract, bio, ctx["cap_levels"])
             or _check_second_round_shape(details.contract, bio, ctx["cap_levels"]))
        if r:
            checks.append(r)
        if not r or r.check == "second_round_shape" and r.passed:
            r = _check_contract_raises(details.contract, bird_pct=False, cur_season=season,
                                       bio=bio, cap_levels=ctx["cap_levels"])
            if r:
                checks.append(r)

    return checks


# § 7.1 signing deadlines, by draft round, as month-day of the draft year.
# cap-health.js flags an unsigned pick off the same two dates.
_PICK_SIGN_DEADLINES = {1: "08-31", 2: "09-06"}


def _check_pick_signing_deadline(bio: dict, txn_date: Optional[str]) -> Optional[CheckResult]:
    """§ 7.1: a first-rounder signs by August 31 of his draft year, a
    second-rounder by September 6.

    A warning, never a block: nothing forfeits an unsigned pick automatically
    (§ 7.1), so a late signing is the office's call. A recorded stash is what
    keeps rights past the deadline, so a stashed pick isn't late."""
    year, md = bio.get("draft_year"), _PICK_SIGN_DEADLINES.get(bio.get("draft_round"))
    if not (year and md and txn_date):
        return None
    deadline = f"{year}-{md}"
    if txn_date <= deadline:
        return CheckResult(check="pick_signing_deadline", passed=True,
                           message=f"Signed by the § 7.1 deadline ({deadline}).")
    stash = bio.get("stash")
    if stash:
        return CheckResult(
            check="pick_signing_deadline", passed=True,
            message=(f"Past the § 7.1 deadline ({deadline}), but his rights were kept by a "
                     f"§ {stash.get('basis')} stash recorded {stash.get('date')}."))
    return CheckResult(
        check="pick_signing_deadline", passed=False, level="warning",
        message=(f"The § 7.1 signing deadline for this pick was {deadline}, and no stash is on "
                 f"record keeping his rights past it. Confirm the team may still sign him."),
    )


def _check_second_round_shape(contract: "ContractIn", bio: dict,
                              cap_levels: dict) -> Optional[CheckResult]:
    """§ 7.1: a second-round deal that isn't one of the 3- or 4-year scale
    deals can only be a two-year minimum (or a two-way, which never gets here).

    None when the player isn't a known second-rounder or a year's minimum
    can't be priced."""
    if bio.get("draft_round") != 2:
        return None
    holds = contract.cap_holds or {}
    years = sorted((y for y in (contract.salaries or {}) if holds.get(y) not in _FA_HOLD_TYPES),
                   key=_season_start)
    label = f"pick {bio.get('draft_pick')} of {bio.get('draft_year')} (2nd round)"
    if len(years) != 2:
        return CheckResult(
            check="second_round_shape", passed=False, level="error",
            message=(f"§ 7.1 gives {label} a 2+1 or 3+1 scale deal, a two-year minimum or a "
                     f"two-way. This is a {len(years)}-year deal."),
        )
    # The tier climbs a year per contract year (§ 3.12), so year two is priced
    # from year one's experience, not read again from his years of service.
    exp = _contract_years_exp(contract, years[0])
    if exp is None:
        exp = years_of_service.years_of_service(bio, years[0])
    for i, y in enumerate(years):
        scale = _min_scale_for_season(y, cap_levels) or {}
        ceiling = (scale.get(_min_salary_scale_tier(exp + i)) if exp is not None else None) \
            or _minimum_year_ceiling(bio, y, cap_levels, contract)
        floor = _min_salary_floor(y, cap_levels)
        if not ceiling or not floor:
            return None
        amount = _parse_dollar(contract.salaries[y])
        if not floor <= amount <= ceiling:
            return CheckResult(
                check="second_round_shape", passed=False, level="error",
                message=(f"§ 7.1 lets {label} sign for two years only at the minimum (§ 3.12), "
                         f"but {y} pays ${amount:,} against a minimum of ${ceiling:,}."),
            )
    return CheckResult(check="second_round_shape", passed=True,
                       message=f"A two-year minimum, which § 7.1 allows for {label}.")


def _in_current_2k(slug: str) -> bool:
    """Whether the 2K ratings scrape (player-attributes.json) has this player.
    Evidence, not proof: the scrape matches by name, so a stray match is
    possible, which is why the check built on it can be forced by the office."""
    return bool(_load_json(ATTRIBUTES_FILE, {}).get(slug))


def _validate_stash(details: StashDetails, ctx: dict) -> list[CheckResult]:
    """§ 7.1 / § 7.4: keeping a pick's unsigned rights past the deadline.

    Only the player's status and the 2K half of § 7.1 can be read from our
    data. Whether a player is sitting out, or is under an overseas contract,
    cannot, so those are stated as what the reviewer has to confirm rather
    than checked.
    """
    checks = []
    bio = ctx["bios"].get(details.player) or {}
    name = _display_name(bio.get("name") or "") or details.player
    team = _build_team_map().get(details.player)

    if bio.get("type") != "draft-rights":
        checks.append(CheckResult(
            check="stash_draft_rights", passed=False, level="error",
            message=(f"{name} does not hold unsigned draft rights (type: "
                     f"{bio.get('type') or 'unset'}) — only a drafted, unsigned pick "
                     f"can be stashed (§ 7.1)."),
        ))
    elif not team:
        checks.append(CheckResult(
            check="stash_draft_rights", passed=False, level="error",
            message=f"{name}'s draft rights are not on any roster (§ 7.1).",
        ))
    else:
        prior = bio.get("stash")
        extra = (f" Replaces the § {prior.get('basis')} stash recorded {prior.get('date')}."
                 if prior else "")
        checks.append(CheckResult(
            check="stash_draft_rights", passed=True, level="info",
            message=(f"{team} holds {name}'s unsigned draft rights. Stashing keeps "
                     f"them with no cap hold and off the roster count (§ 7.1).{extra}"),
        ))

    if not details.note.strip():
        what = ("the club and the contract he is on"
                if details.basis == "7.4" else "how he is sitting out this season")
        checks.append(CheckResult(
            check="stash_grounds", passed=False, level="error",
            message=f"Say why the rights qualify — {what} (§ {details.basis}).",
        ))

    if details.basis == "7.1":
        if _in_current_2k(details.player):
            checks.append(CheckResult(
                check="stash_not_in_2k", passed=False, level="error",
                message=(f"{name} has ratings in the 2K scrape. § 7.1 only lets a team "
                         f"keep unsigned rights to a player who is not in the current "
                         f"NBA 2K. If he's stashed overseas, use § 7.4 instead."),
            ))
        else:
            checks.append(CheckResult(
                check="stash_not_in_2k", passed=True, level="info",
                message=(f"{name} has no ratings in the 2K scrape (§ 7.1). That he is "
                         f"sitting out organized basketball is checked by hand."),
            ))
    else:
        checks.append(CheckResult(
            check="stash_grounds", passed=True, level="info",
            message=("The overseas contract is checked by hand (§ 7.4). If he signs "
                     "an NBA contract in real life, the team has 30 days to sign him "
                     "or let him go."),
        ))
    return checks


def _validate_void_player(details: VoidPlayerDetails, ctx: dict) -> list[CheckResult]:
    """§ 7.4's signed-pick-gone-overseas void, the one void that keeps the
    player's rights. A plain § 5.1 void has no automated check.

    Eligible: a signed player from the most recent draft (never a UDFA), voided
    before opening night. That he actually signed overseas is checked by hand,
    as for any § 7.4 stash."""
    if not details.keep_rights:
        return []
    checks = []
    bio = ctx["bios"].get(details.player) or {}
    name = _display_name(bio.get("name") or "") or details.player
    team = _build_team_map().get(details.player)
    season = ctx["cur_season"]
    draft_year = 2000 + int(season[:2])

    if bio.get("type") == "draft-rights":
        checks.append(CheckResult(
            check="void_rights_signed", passed=False, level="error",
            message=(f"{name} is unsigned draft rights, so there is no contract to "
                     f"void. Stash him on § 7.4 grounds instead."),
        ))
    elif bio.get("type") not in ("player", "two-way") or not team:
        checks.append(CheckResult(
            check="void_rights_signed", passed=False, level="error",
            message=f"{name} is not a signed player on a roster (§ 7.4).",
        ))
    else:
        checks.append(CheckResult(
            check="void_rights_signed", passed=True, level="info",
            message=(f"{team} keeps {name} as stashed draft rights, with no cap hold "
                     f"and off the roster count (§ 7.4)."),
        ))

    if not bio.get("draft_year"):
        checks.append(CheckResult(
            check="void_rights_recent_pick", passed=False, level="error",
            message=(f"{name} was not drafted. An undrafted free agent who goes overseas "
                     f"can be voided, but his rights are not kept (§ 7.4)."),
        ))
    elif bio["draft_year"] != draft_year:
        checks.append(CheckResult(
            check="void_rights_recent_pick", passed=False, level="error",
            message=(f"{name} is from the {bio['draft_year']} draft. Only a pick from "
                     f"the most recent draft ({draft_year}) keeps his rights (§ 7.4)."),
        ))
    else:
        checks.append(CheckResult(
            check="void_rights_recent_pick", passed=True, level="info",
            message=f"{name} is a {draft_year} pick (§ 7.4).",
        ))

    opening = season_calendar.opening_night(season)
    if opening and ctx["txn_date"] >= opening:
        checks.append(CheckResult(
            check="void_rights_window", passed=False, level="error",
            message=(f"Opening night was {opening}. A signed pick's rights can only be "
                     f"kept if he goes overseas before then (§ 7.4)."),
        ))
    else:
        when = f"before opening night ({opening})" if opening else \
            "before opening night (no schedule yet, so the date is checked by hand)"
        checks.append(CheckResult(
            check="void_rights_window", passed=True, level="info",
            message=f"This is {when} (§ 7.4).",
        ))

    if not details.reason.strip():
        checks.append(CheckResult(
            check="void_rights_grounds", passed=False, level="error",
            message="Name the overseas club and his contract there (§ 7.4).",
        ))
    else:
        checks.append(CheckResult(
            check="void_rights_grounds", passed=True, level="info",
            message=("The overseas contract is checked by hand (§ 7.4). If he signs "
                     "an NBA contract in real life, the team has 30 days to sign him "
                     "or let him go."),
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


_VALIDATORS = {
    "qualifying_offer": _validate_qualifying_offer,
    "accept_qo":      _validate_accept_qo,
    "sign":           _validate_sign,
    "sign_pick":      _validate_sign_pick,
    "release":        _validate_release,
    "renounce":       _validate_renounce,
    "rescind_renounce": _validate_rescind_renounce,
    "trade":          _validate_trade,
    "option":         _validate_option,
    "guarantee":      _validate_guarantee,
    "pick":           _validate_pick,
    "convert_twoway": _validate_convert_twoway,
    "offer_sheet":    _validate_offer_sheet,
    "offer_sheet_decision": _validate_offer_sheet_decision,
    "extension":      _validate_extension,
    "stash":          _validate_stash,
    "void_player":    _validate_void_player,
}


def _run_validation(txn_type: str, details, ctx: dict) -> list[CheckResult]:
    fn = _VALIDATORS.get(txn_type)
    return fn(details, ctx) if fn else []


def _append_historical(txn_type: str, stored_details: dict, body: TransactionIn, info: dict) -> dict:
    """Shared by the _create_historical_* helpers below: log a transaction for
    display on player/team pages without touching current roster, cap, or
    team-state data. For backfilling transactions that predate this log, or
    whose effects current data already reflects — replaying them through the
    normal _apply_* path would re-apply moves that have already happened.
    """
    stored_details["historical"] = True
    txn = {
        "id": secrets.token_hex(8),
        "type": txn_type,
        "date": body.date,
        "created_by": info.get("name", "unknown"),
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "description": body.description,
        "details": stored_details,
    }
    with _txn_lock:
        _append_transaction(txn)
    return txn


def _create_historical_trade(details: TradeIn, body: TransactionIn, info: dict) -> dict:
    bios = load_player_bios()
    teams_seen: set[str] = set()
    for transfer in details.transfers:
        for team in (transfer.from_team, transfer.to_team):
            if team.upper() not in VALID_TEAMS:
                raise HTTPException(status_code=422, detail=f"Unknown team: {team!r}")
            teams_seen.add(team.upper())
        for asset in transfer.assets:
            if asset.type == "player" and (not asset.slug or asset.slug not in bios):
                raise HTTPException(status_code=422, detail=f"Unknown player slug: {asset.slug!r}")

    stored_details = details.model_dump()
    stored_details["teams"] = sorted(teams_seen)
    return _append_historical("trade", stored_details, body, info)


def _create_historical_sign(details: SignDetails, body: TransactionIn, info: dict) -> dict:
    bios = load_player_bios()
    if not details.player or details.player not in bios:
        raise HTTPException(status_code=422, detail=f"Unknown player slug: {details.player!r}")
    if details.team.upper() not in VALID_TEAMS:
        raise HTTPException(status_code=422, detail=f"Unknown team: {details.team!r}")
    return _append_historical("sign", details.model_dump(), body, info)


def _create_historical_option(details: OptionDetails, body: TransactionIn, info: dict) -> dict:
    bios = load_player_bios()
    if not details.player or details.player not in bios:
        raise HTTPException(status_code=422, detail=f"Unknown player slug: {details.player!r}")
    stored_details = details.model_dump()
    if details.team:
        if details.team.upper() not in VALID_TEAMS:
            raise HTTPException(status_code=422, detail=f"Unknown team: {details.team!r}")
        stored_details["team"] = details.team.upper()
    return _append_historical("option", stored_details, body, info)


def _create_historical_convert_twoway(details: ConvertTwoWayDetails, body: TransactionIn, info: dict) -> dict:
    # The player has usually moved on since, so the roster can't name the team
    # the way _apply_convert_twoway's lookup does; the backfill must.
    bios = load_player_bios()
    if not details.player or details.player not in bios:
        raise HTTPException(status_code=422, detail=f"Unknown player slug: {details.player!r}")
    if not details.team or details.team.upper() not in VALID_TEAMS:
        raise HTTPException(status_code=422, detail=f"Unknown team: {details.team!r}")
    stored_details = details.model_dump()
    stored_details["team"] = details.team.upper()
    return _append_historical("convert_twoway", stored_details, body, info)


# ── Transaction routes ────────────────────────────────────────────────────────

def apply_sign(details: SignDetails, txn_date: str, info: dict, *,
               description: str = "", force: bool = False,
               force_warnings_only: bool = False,
               relay_to_roster_log: bool = False) -> dict:
    """Validate, apply, ledger-append and announce a plain sign — the same
    slice of create_transaction's type=="sign" path that apply_trade is for
    trade, factored out so a second caller (FA's declare-winner,
    routers/free_agency.py) can execute a real signing without re-entering
    the HTTP layer or fabricating a fake Depends(require_role(...)) call.

    `force_warnings_only`: a committee execution path has no human at a
    submit screen to tick the office's own "force" box when a check is
    merely advisory (level="warning", e.g. "below minimum but above the
    floor — double check"). Passing this clears warning-level failures
    automatically while still hard-blocking any real error, unlike plain
    `force` which would waive both indiscriminately.

    An in-season minimum's Year 1 is set to its prorated figure for
    `txn_date` before anything is checked (`_prorate_minimum_year1`)."""
    with _txn_lock:
        val_ctx = {
            "bios":        load_player_bios(),
            "team_state":  load_team_state(),
            "cap_levels":  json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {},
            "cur_season":  _season_for_date(txn_date),
            "txn_date":    txn_date,
            "trade_exceptions": load_trade_exceptions(),
            "office_sign": True,
        }
        _prorate_minimum_year1(details, val_ctx["bios"], val_ctx["cap_levels"], txn_date)
        checks = _run_validation("sign", details, val_ctx)
        failed = [c for c in checks if not c.passed]
        blocking = [c for c in failed if c.level == "error"] if force_warnings_only else failed
        bad_releases = [c for c in failed if c.check.startswith("signing_release_") and c.level == "error"]
        if bad_releases:
            # Not forceable, as a trade's aren't: there's no release to apply for
            # the signee or a player with no contract.
            raise HTTPException(status_code=422, detail={
                "validation": True,
                "checks": [c.model_dump() for c in checks],
                "can_force": False,
            })
        if blocking and not force:
            raise HTTPException(status_code=422, detail={
                "validation": True,
                "checks": [c.model_dump() for c in checks],
                "can_force": True,
            })
        _, releases = _signing_release_checks(details.team.upper(), details.releases, details.player,
                                              val_ctx["bios"], val_ctx["cur_season"])

        txn_id = secrets.token_hex(8)
        _apply_sign(details, txn_date, info, txn_id=txn_id)
        stored_details = details.model_dump()
        forced_checks = [c.check for c in failed] if failed else None
        if forced_checks:
            stored_details["_forced_checks"] = forced_checks
        txn = {
            "id": txn_id,
            "type": "sign",
            "date": txn_date,
            "created_by": info.get("name", "unknown"),
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "description": description,
            "details": stored_details,
        }
        _append_transaction(txn)

    notify_transaction(txn, forced_checks, relay_to_roster_log=relay_to_roster_log)
    if releases:
        release_txns = _apply_signing_releases(
            releases, txn_date, info, relay_to_roster_log=relay_to_roster_log,
            description=f"Released to make room for signing {txn_id}" + (f" ({description})" if description else ""))
        txn = {**txn, "release_txn_ids": [r["id"] for r in release_txns]}
    return txn


def notify_offer_sheet_received(stored_details: dict) -> None:
    """Tell the retaining team an offer sheet landed on their RFA. Addressed
    to the team, not a member: the office or the FAC enters it on the
    offering team's behalf, so there's no one submitter to reach."""
    fo_hooks.offer_sheet_received(stored_details)
    inbox.notify_team(
        stored_details["retaining_team"],
        f"{stored_details['teams'][0]} submitted an offer sheet on your restricted free agent "
        f"{stored_details.get('player')} — you have 48 hours to match (§ 3.15).",
        link="/transactions",
    )


def apply_offer_sheet(details: OfferSheetDetails, txn_date: str, info: dict, *,
                      description: str = "", force: bool = False,
                      force_warnings_only: bool = False,
                      relay_to_roster_log: bool = False) -> dict:
    """Same shape as apply_sign, for offer_sheet — records the offer being
    extended (§ 3.15); nobody is actually signed until a later, separate
    offer_sheet_decision. Factored out for the same reason as apply_sign.
    See apply_sign's docstring for what `force_warnings_only` does and why."""
    with _txn_lock:
        val_ctx = {
            "bios":        load_player_bios(),
            "team_state":  load_team_state(),
            "cap_levels":  json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {},
            "cur_season":  _season_for_date(txn_date),
            "txn_date":    txn_date,
            "trade_exceptions": load_trade_exceptions(),
        }
        checks = _run_validation("offer_sheet", details, val_ctx)
        failed = [c for c in checks if not c.passed]
        blocking = [c for c in failed if c.level == "error"] if force_warnings_only else failed
        if blocking and not force:
            raise HTTPException(status_code=422, detail={
                "validation": True,
                "checks": [c.model_dump() for c in checks],
                "can_force": True,
            })

        txn_id = secrets.token_hex(8)
        offering_team, retaining_team = _apply_offer_sheet(details, txn_date, info, txn_id=txn_id)
        stored_details = details.model_dump()
        stored_details["teams"] = [offering_team, retaining_team]
        stored_details["retaining_team"] = retaining_team
        stored_details["deadline"] = _offer_deadline(txn_date)
        forced_checks = [c.check for c in failed] if failed else None
        if forced_checks:
            stored_details["_forced_checks"] = forced_checks
        txn = {
            "id": txn_id,
            "type": "offer_sheet",
            "date": txn_date,
            "created_by": info.get("name", "unknown"),
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "description": description,
            "details": stored_details,
        }
        _append_transaction(txn)

    notify_transaction(txn, forced_checks, relay_to_roster_log=relay_to_roster_log)
    return txn


def _extension_failures(details: ExtensionDetails, ctx: dict, *, force: bool = False,
                        force_warnings_only: bool = False, can_force: bool = True) -> list[CheckResult]:
    """Run § 6.2's checks and 422 on any that blocks. Returns the failures let
    through. `force_warnings_only` is `apply_sign`'s."""
    checks = _run_validation("extension", details, ctx)
    failed = [c for c in checks if not c.passed]
    blocking = [c for c in failed if c.level == "error"] if force_warnings_only else failed
    if blocking and not force:
        raise HTTPException(status_code=422, detail={
            "validation": True,
            "checks": [c.model_dump() for c in checks],
            "can_force": can_force,
        })
    return failed


def check_extension(details: ExtensionDetails, txn_date: str, *, with_trade: TradeIn,
                    force_warnings_only: bool = False) -> None:
    """`apply_extension`'s checks without the write, for an extend-and-trade
    the player has agreed to: it is written later, with its trade."""
    _extension_failures(details, {**_validation_ctx(), "cur_season": _season_for_date(txn_date),
                                  "txn_date": txn_date, "with_trade": with_trade},
                        force_warnings_only=force_warnings_only)


def _extension_under_lock(details: ExtensionDetails, txn_date: str, info: dict, description: str,
                          failed: list[CheckResult]) -> tuple[dict, Optional[list[str]]]:
    """Write a checked extension and its ledger entry. The caller holds
    `_txn_lock` and announces it once the lock is released."""
    txn_id = secrets.token_hex(8)
    team = _apply_extension(details, txn_date, info, txn_id=txn_id)
    stored_details = details.model_dump()
    stored_details["team"] = team
    # § 4.5's six-month trade freeze must be stamped by the write that
    # records the agreement, not by anything that could fail/retry/replay
    # (a Discord post) — see poext-extension-pipeline.md § 2.7.
    stored_details["announced_date"] = details.announced_date or txn_date
    forced_checks = [c.check for c in failed] if failed else None
    if forced_checks:
        stored_details["_forced_checks"] = forced_checks
    txn = {
        "id": txn_id,
        "type": "extension",
        "date": txn_date,
        "created_by": info.get("name", "unknown"),
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "description": description,
        "details": stored_details,
    }
    _append_transaction(txn)
    return txn, forced_checks


def apply_extension(details: ExtensionDetails, txn_date: str, info: dict, *,
                    description: str = "", force: bool = False,
                    force_warnings_only: bool = False,
                    relay_to_roster_log: bool = False) -> dict:
    """Same shape as apply_sign, for extension — factored out so POEXT's
    finalize (routers/poext.py) can execute an agreed extension directly
    instead of the manual /transactions hand-off it used before. See
    apply_sign's docstring for what `force_warnings_only` does and why."""
    with _txn_lock:
        val_ctx = {
            "bios":        load_player_bios(),
            "team_state":  load_team_state(),
            "cap_levels":  json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {},
            "cur_season":  _season_for_date(txn_date),
            "txn_date":    txn_date,
            "trade_exceptions": load_trade_exceptions(),
        }
        failed = _extension_failures(details, val_ctx, force=force, force_warnings_only=force_warnings_only)
        txn, forced_checks = _extension_under_lock(details, txn_date, info, description, failed)

    notify_transaction(txn, forced_checks, relay_to_roster_log=relay_to_roster_log)
    return txn


def apply_with_warning_confirm(apply_fn, *args, confirm_warnings: bool, **kwargs) -> dict:
    """Runs one of the committee-execution appliers (`apply_sign`,
    `apply_offer_sheet`, `apply_extension`) with
    `force_warnings_only=confirm_warnings`, but never lets a warning clear
    silently the way passing `force_warnings_only=True` unconditionally
    would. A committee action has no submit screen for a human to see a
    warning and tick force — so instead, the first call (`confirm_warnings=
    False`) that fails on warnings alone comes back reshaped as an explicit
    "confirm to proceed" response (`can_confirm: True`) instead of writing
    anything, and only a second call with `confirm_warnings=True` actually
    clears them. A real error is never confirmable — it re-raises as-is
    regardless of `confirm_warnings`, same as every other write path here."""
    try:
        return apply_fn(*args, force_warnings_only=confirm_warnings, **kwargs)
    except HTTPException as e:
        detail = e.detail
        if isinstance(detail, dict) and detail.get("validation") and not confirm_warnings:
            has_error = any(not c["passed"] and c["level"] == "error" for c in detail["checks"])
            if not has_error:
                raise HTTPException(status_code=422, detail={
                    "message": "This has warning-level checks — confirm to proceed anyway.",
                    "checks": detail["checks"],
                    "can_confirm": True,
                }) from None
        raise


def apply_accept_qo(details: AcceptQualifyingOfferDetails, txn_date: str, info: dict, *,
                    description: str = "", force: bool = False,
                    force_warnings_only: bool = False) -> dict:
    """Validate, apply, ledger-append and announce a player signing his
    qualifying offer — create_transaction's accept_qo path as one call, so the
    PDC's declare-winner can execute a ballot the QO line won (§ 3.1)."""
    with _txn_lock:
        ctx = _validation_ctx()
        ctx["cur_season"] = _season_for_date(txn_date)
        ctx["txn_date"] = txn_date
        checks = _validate_accept_qo(details, ctx)
        failed = [c for c in checks if not c.passed]
        blocking = [c for c in failed if c.level == "error"] if force_warnings_only else failed
        if blocking and not force:
            raise HTTPException(status_code=422, detail={
                "validation": True, "checks": [c.model_dump() for c in checks], "can_force": True,
            })
        txn_id = secrets.token_hex(8)
        team, rec = _apply_accept_qo(details, txn_date, info, txn_id=txn_id)
        txn = {
            "id": txn_id,
            "type": "accept_qo",
            "date": txn_date,
            "created_by": info.get("name", "unknown"),
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "description": description,
            "details": {**details.model_dump(), "team": team, "amount": rec.get("amount"),
                        "two_way": rec.get("two_way", False)},
        }
        _append_transaction(txn)
    # Its #fa-news line is a bot post, which the #roster-log relay skips, so
    # the embed is relayed instead (same as _notify_self_serve).
    notify_transaction(txn, relay_to_roster_log=True)
    announce_roster_move(txn)
    return txn


def apply_trade(details: TradeIn, txn_date: str, info: dict, *,
                description: str = "", force: bool = False,
                force_warnings_only: bool = False,
                relay_to_roster_log: bool = False,
                agreed_date: Optional[str] = None,
                extension: Optional[ExtensionDetails] = None) -> dict:
    """Validate, apply, ledger-append and announce a trade — the exact slice
    of create_transaction's type=="trade" path, factored out so a second
    caller (TRC's finalize, routers/trade_requests.py) can execute a real
    trade without re-entering the HTTP layer or fabricating a fake
    Depends(require_role(...)) call. `info` attributes the resulting ledger
    entry to whoever is actually executing it — for TRC that's the trc_head
    who clicked Finalize, not whoever originally proposed the trade. Trade
    has no post-append special handling (unlike release's waiver-wire notify
    or offer_sheet's inbox ping), so this is the whole path end to end.

    `force_warnings_only` is `apply_sign`'s: warnings pass, errors still block.
    TRC's finalize needs it. Without it a warning (a roster over 15 in the
    offseason, say) blocked the trade even though finalize had already called
    it legal, and the head got a 422 with no way through but a forced override.

    `agreed_date` is the day every team had agreed, for `_check_trade_deadline`.

    `extension` is an extend-and-trade's extension (§ 6.2), written with the
    trade or not at all. The trade is checked before the extension reaches the
    ledger, so the new deal's own six-month freeze (§ 4.5) can't block it,
    while an older extension's still does. `force` never covers its errors:
    PO-EXT has no override for them either. Its ledger id comes back as
    `extension_txn_id`."""
    txn_id = secrets.token_hex(8)
    ext_txn = ext_forced = None
    before: list = []   # (release, its forced checks), announced once the lock is off

    def _release_note(label: str) -> str:
        return f"Released {label} trade {txn_id}" + (f" ({description})" if description else "")

    # Checked and applied under one lock, so two trades at once can't both pass
    # on the same cap room or the same player.
    try:
        with _txn_lock:
            val_ctx = {
                "bios":        load_player_bios(),
                "team_state":  load_team_state(),
                "cap_levels":  json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {},
                "cur_season":  _season_for_date(txn_date),
                "txn_date":    txn_date,
                "trade_exceptions": load_trade_exceptions(),
                "agreed_date": agreed_date,
            }
            checks = _run_validation("trade", details, val_ctx)
            failed = [c for c in checks if not c.passed]
            bad_releases = [c for c in failed if c.check.startswith("trade_release_")]
            if bad_releases:
                # Not forceable: there's no release to apply for a player who won't be
                # on that team, or who has no contract, so forcing would apply the
                # trade and then fail halfway through the releases.
                raise HTTPException(status_code=422, detail={
                    "validation": True,
                    "checks": [c.model_dump() for c in checks],
                    "can_force": False,
                })
            blocking = [c for c in failed if c.level == "error"] if force_warnings_only else failed
            if blocking and not force:
                raise HTTPException(status_code=422, detail={
                    "validation": True,
                    "checks": [c.model_dump() for c in checks],
                    "can_force": True,
                })
            ext_failed = _extension_failures(
                extension, {**val_ctx, "with_trade": details},
                force_warnings_only=True, can_force=False) if extension else []

            # Releases of the team's own players come first, each its own ordinary
            # release — own ledger entry, dead cap, waiver wire; releases of players
            # it receives come right after the trade. Warnings (a roster left short)
            # don't block: they were on the trade's checks, which counted these.
            release_plan = _trade_release_plan(details, val_ctx["bios"], txn_date)

            # Each release is its own transaction and isn't undone with the trade, so
            # a trade that can't go through is refused before any of them.
            _normalize_trade_assets(details)
            if any(kind == "before" for _, _, kind in release_plan):
                problems = _trade_ownership_problems_now(details)
                if problems:
                    raise HTTPException(status_code=422, detail=problems[0])
            for slug in (slug for _, slug, kind in release_plan if kind == "before"):
                before.append(release_under_lock(
                    ReleaseDetails(player=slug), txn_date, info,
                    description=_release_note("before"), force_warnings_only=True))

            trade_teams = {t for x in details.transfers for t in (x.from_team, x.to_team)}
            with _picks_lock, _all_or_nothing(trade_teams, *([PLAYER_BIOS_FILE] if extension else [])):
                _describe_pick_claims(details)
                if extension:
                    # First, while he is still on the team extending him.
                    ext_txn, ext_forced = _extension_under_lock(
                        extension, txn_date, info,
                        "Extend-and-trade" + (f", with {description}" if description else ""), ext_failed)
                teams = _apply_trade(details, txn_date, info, txn_id=txn_id)
                stored_details = details.model_dump()
                stored_details["teams"] = teams
                forced_checks = [c.check for c in failed] if (failed and (force or force_warnings_only)) else None
                if forced_checks:
                    stored_details["_forced_checks"] = forced_checks
                txn = {
                    "id": txn_id,
                    "type": "trade",
                    "date": txn_date,
                    "created_by": info.get("name", "unknown"),
                    "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "description": description,
                    "details": stored_details,
                }
                _append_transaction(txn)
    finally:
        # Even if the trade then failed: a release isn't undone with it.
        for rel, rel_forced in before:
            announce_release(rel, rel_forced, relay_to_roster_log=relay_to_roster_log)

    if ext_txn:
        # Always relayed, like PO-EXT's own: nobody types it into #roster-log.
        notify_transaction(ext_txn, ext_forced, relay_to_roster_log=True)
    notify_transaction(txn, forced_checks, relay_to_roster_log=relay_to_roster_log)

    release_txns = [rel for rel, _ in before]
    release_txns += [apply_release(ReleaseDetails(player=slug), txn_date, info,
                                   description=_release_note("after"), force_warnings_only=True,
                                   relay_to_roster_log=relay_to_roster_log)
                     for _, slug, kind in release_plan if kind == "after"]
    if release_txns:
        txn = {**txn, "release_txn_ids": [r["id"] for r in release_txns]}
    if ext_txn:
        txn = {**txn, "extension_txn_id": ext_txn["id"]}
    return txn


def apply_release(details: ReleaseDetails, txn_date: str, info: dict, *,
                  description: str = "", force: bool = False,
                  force_warnings_only: bool = False,
                  relay_to_roster_log: bool = False) -> dict:
    """Validate, apply, ledger-append and announce a release — create_transaction's
    type=="release" path, factored out so a trade can carry releases
    (`apply_trade`). Opens the § 5.1 waiver wire like any release.
    `force_warnings_only` is `apply_sign`'s: warnings pass, errors still block."""
    with _txn_lock:
        txn, forced_checks = release_under_lock(details, txn_date, info, description=description,
                                                force=force, force_warnings_only=force_warnings_only)
    announce_release(txn, forced_checks, relay_to_roster_log=relay_to_roster_log)
    return txn


def release_under_lock(details: ReleaseDetails, txn_date: str, info: dict, *,
                       description: str = "", force: bool = False,
                       force_warnings_only: bool = False) -> tuple[dict, Optional[list[str]]]:
    """`apply_release` without the lock or the announcements, for a caller that
    already holds `_txn_lock` (the waiver sweep, carrying out a winning claim's
    releases). Announce with `announce_release` once the lock is released."""
    val_ctx = {
        "bios":        load_player_bios(),
        "team_state":  load_team_state(),
        "cap_levels":  json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {},
        "cur_season":  _season_for_date(txn_date),
        "txn_date":    txn_date,
        "trade_exceptions": load_trade_exceptions(),
    }
    checks = _run_validation("release", details, val_ctx)
    failed = [c for c in checks if not c.passed]
    blocking = [c for c in failed if c.level == "error"] if force_warnings_only else failed
    if blocking and not force:
        raise HTTPException(status_code=422, detail={
            "validation": True,
            "checks": [c.model_dump() for c in checks],
            "can_force": True,
        })

    txn_id = secrets.token_hex(8)
    team, dead_cap, terminated_salary, snapshot = _apply_release(details, txn_date, info)
    stored_details = details.model_dump()
    stored_details["team"] = team
    stored_details["dead_cap"] = dead_cap
    stored_details["terminated_salary"] = terminated_salary
    # Restore source for a waiver claim during the § 5.1 48-hour window
    # (routers/waivers.py) — same idea as renounce's `_snapshot`, just a
    # different mutation to undo.
    stored_details["_snapshot"] = snapshot
    forced_checks = [c.check for c in failed] if failed and (force or force_warnings_only) else None
    if forced_checks:
        stored_details["_forced_checks"] = forced_checks
    txn = {
        "id": txn_id,
        "type": "release",
        "date": txn_date,
        "created_by": info.get("name", "unknown"),
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "description": description,
        "details": stored_details,
    }
    _append_transaction(txn)
    return txn, forced_checks


def announce_release(txn: dict, forced_checks: Optional[list[str]] = None, *,
                     relay_to_roster_log: bool = False) -> None:
    """The Discord side of a release: the transaction embed, and the waiver
    wire opening. Never under `_txn_lock`."""
    stored_details = txn["details"]
    team, snapshot = stored_details["team"], stored_details.get("_snapshot")
    notify_transaction(txn, forced_checks, relay_to_roster_log=relay_to_roster_log)
    if snapshot:
        # § 5.1 waiver wire (nbn-today/docs/waiver-wire-spec.md § 6) — opens the
        # 48-hour claim window's #waivers + fa-news announcements. Imported here
        # rather than at module load: waiver_notify -> waivers would be the
        # natural direction, and transactions.py is what waivers.py itself
        # imports from, so a top-level import here would be circular.
        from .waiver_notify import notify_waived
        notify_waived(stored_details["player"], team)
        fo_hooks.released(team, stored_details["player"])


@router.post("/api/transactions")
def create_transaction(body: TransactionIn, info: dict = Depends(require_role("rosters"))):
    try:
        datetime.strptime(body.date, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid date; use YYYY-MM-DD")

    if body.type not in ("sign", "pick", "option", "guarantee", "release", "renounce", "rescind_renounce", "trade", "convert_twoway", "sign_pick", "void_player", "stash", "set_hard_cap_level", "offer_sheet", "offer_sheet_decision", "extension", "qualifying_offer", "accept_qo"):
        raise HTTPException(status_code=422, detail=f"Unsupported transaction type: {body.type!r}")

    if body.historical and body.type not in ("trade", "sign", "option", "convert_twoway"):
        raise HTTPException(status_code=422, detail="historical backfill only supports type=trade, sign, option, convert_twoway")

    _detail_models = {
        "sign":           (SignDetails,           "Invalid sign details"),
        "pick":           (PickDetails,           "Invalid pick details"),
        "option":         (OptionDetails,         "Invalid option details"),
        "guarantee":      (GuaranteeDetails,      "Invalid guarantee details"),
        "release":        (ReleaseDetails,        "Invalid release details"),
        "renounce":       (RenounceDetails,       "Invalid renounce details"),
        "rescind_renounce": (RescindRenounceDetails, "Invalid rescind_renounce details"),
        "trade":          (TradeIn,               "Invalid trade details"),
        "convert_twoway": (ConvertTwoWayDetails,  "Invalid convert_twoway details"),
        "sign_pick":      (SignPickDetails,       "Invalid sign_pick details"),
        "void_player":       (VoidPlayerDetails,  "Invalid void_player details"),
        "stash":             (StashDetails,       "Invalid stash details"),
        "set_hard_cap_level": (SetHardCapDetails, "Invalid set_hard_cap_level details"),
        "offer_sheet":       (OfferSheetDetails,  "Invalid offer_sheet details"),
        "offer_sheet_decision": (OfferSheetDecisionDetails, "Invalid offer_sheet_decision details"),
        "extension":      (ExtensionDetails,        "Invalid extension details"),
        "qualifying_offer": (QualifyingOfferDetails, "Invalid qualifying_offer details"),
        "accept_qo":      (AcceptQualifyingOfferDetails, "Invalid accept_qo details"),
    }
    model_cls, err_prefix = _detail_models[body.type]
    try:
        parsed_details = model_cls(**body.details)
    except Exception as e:
        raise HTTPException(status_code=422, detail=f"{err_prefix}: {e}")

    if body.historical:
        if body.type == "trade":
            if parsed_details.releases:
                raise HTTPException(status_code=422, detail="A historical trade can't carry releases — log each release on its own.")
            return _create_historical_trade(parsed_details, body, info)
        if body.type == "sign":
            return _create_historical_sign(parsed_details, body, info)
        if body.type == "option":
            return _create_historical_option(parsed_details, body, info)
        if body.type == "convert_twoway":
            return _create_historical_convert_twoway(parsed_details, body, info)

    if body.type == "trade":
        return apply_trade(parsed_details, body.date, info, description=body.description,
                           force=body.force, relay_to_roster_log=body.relay_to_roster_log)
    if body.type == "sign":
        return apply_sign(parsed_details, body.date, info, description=body.description,
                          force=body.force, relay_to_roster_log=body.relay_to_roster_log)
    if body.type == "offer_sheet":
        return apply_offer_sheet(parsed_details, body.date, info, description=body.description,
                                 force=body.force, relay_to_roster_log=body.relay_to_roster_log)
    if body.type == "extension":
        return apply_extension(parsed_details, body.date, info, description=body.description,
                               force=body.force, relay_to_roster_log=body.relay_to_roster_log)
    if body.type == "release":
        return apply_release(parsed_details, body.date, info, description=body.description,
                             force=body.force, relay_to_roster_log=body.relay_to_roster_log)

    with _txn_lock:
        _val_ctx = {
            "bios":        load_player_bios(),
            "team_state":  load_team_state(),
            "cap_levels":  json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {},
            "cur_season":  _season_for_date(body.date),
            "txn_date":    body.date,
            "trade_exceptions": load_trade_exceptions(),
        }
        checks = _run_validation(body.type, parsed_details, _val_ctx)
        failed = [c for c in checks if not c.passed]

        if failed and not body.force:
            raise HTTPException(status_code=422, detail={
                "validation": True,
                "checks": [c.model_dump() for c in checks],
                "can_force": True,
            })

        txn_id = secrets.token_hex(8)
        details = parsed_details
        if body.type == "pick":
            _apply_pick(details, body.date, info)
            stored_details = details.model_dump()
        elif body.type == "option":
            team = _apply_option(details, info)
            stored_details = details.model_dump()
            stored_details["team"] = team
        elif body.type == "guarantee":
            team = _apply_guarantee(details, info)
            stored_details = details.model_dump()
            stored_details["team"] = team
        elif body.type == "renounce":
            team, snapshot = _apply_renounce(details, body.date, info)
            stored_details = details.model_dump()
            stored_details["team"] = team
            # The restore source for rescind_renounce (§ 3.10). Stored at the
            # moment of the event rather than reconstructed from the ledger
            # later — a renounce erases the very fields a replay would need.
            stored_details["_snapshot"] = snapshot
        elif body.type == "rescind_renounce":
            team, rescinded_player = _apply_rescind_renounce(details, body.date, info)
            stored_details = details.model_dump()
            stored_details["team"] = team
            stored_details["player"] = rescinded_player
        elif body.type == "convert_twoway":
            team = _apply_convert_twoway(details, body.date, info, txn_id=txn_id)
            stored_details = details.model_dump()
            stored_details["team"] = team
        elif body.type == "sign_pick":
            team = _apply_sign_pick(details, body.date, info, txn_id=txn_id)
            stored_details = details.model_dump()
            stored_details["team"] = team
        elif body.type == "void_player":
            team = _apply_void_player(details, body.date, info, txn_id=txn_id)
            stored_details = details.model_dump()
            stored_details["team"] = team
        elif body.type == "stash":
            team = _apply_stash(details, body.date, info, txn_id=txn_id)
            stored_details = details.model_dump()
            stored_details["team"] = team
        elif body.type == "set_hard_cap_level":
            team = _apply_set_hard_cap(details, body.date, info, txn_id=txn_id)
            stored_details = details.model_dump()
            stored_details["team"] = team
        elif body.type == "offer_sheet_decision":
            resolved = _apply_offer_sheet_decision(details, body.date, info, txn_id=txn_id)
            stored_details = details.model_dump()
            stored_details.update(resolved)
        elif body.type == "qualifying_offer":
            team, season, rec = _apply_qualifying_offer(details, body.date, info, txn_id=txn_id)
            stored_details = details.model_dump()
            stored_details.update(team=team, season=season, amount=rec.get("amount"))
        elif body.type == "accept_qo":
            team, rec = _apply_accept_qo(details, body.date, info, txn_id=txn_id)
            stored_details = details.model_dump()
            stored_details.update(team=team, amount=rec.get("amount"), two_way=rec.get("two_way", False))

        forced_checks = [c.check for c in failed] if (body.force and failed) else None
        if forced_checks:
            stored_details["_forced_checks"] = forced_checks

        txn = {
            "id": txn_id,
            "type": body.type,
            "date": body.date,
            "created_by": info.get("name", "unknown"),
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "description": body.description,
            "details": stored_details,
        }
        _append_transaction(txn)

    # Outside the lock and off the request thread — the roster write and ledger
    # append are already committed, so a Discord problem must not delay or fail
    # them. Historical backfills never reach here (they return far above).
    notify_transaction(txn, forced_checks, relay_to_roster_log=body.relay_to_roster_log)
    if body.type == "void_player":
        # #waivers, like a release — it is relayed into #roster-log, which is
        # how the void reaches the office's log (roster_move_notify).
        announce_roster_move(txn)
        if not stored_details.get("keep_rights"):
            _reopen_fa_after_void(stored_details["player"], info)
    if body.type == "offer_sheet":
        notify_offer_sheet_received(stored_details)
    elif body.type == "offer_sheet_decision":
        matched = stored_details.get("outcome") == "matched"
        if not matched and stored_details.get("releases"):
            release_txns = _apply_signing_releases(
                stored_details["releases"], body.date, info, relay_to_roster_log=body.relay_to_roster_log,
                description=f"Released to make room for offer sheet {stored_details.get('offer_id')}")
            txn = {**txn, "release_txn_ids": [r["id"] for r in release_txns]}
        text = (f"{stored_details.get('retaining_team')} matched your offer sheet for "
                f"{stored_details.get('player')} — they keep the player."
                if matched else
                f"{stored_details.get('retaining_team')} did not match your offer sheet for "
                f"{stored_details.get('player')} — the player signs with you.")
        inbox.notify_team(stored_details.get("offering_team"), text, link="/transactions")
        fo_hooks.offer_sheet_decided(stored_details)
    return txn


@router.get("/api/transactions")
def list_transactions(
    team: Optional[str] = None,
    type: Optional[str] = None,
    player: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
):
    # § 5.1 waiver claims are sealed (nbn-today/docs/waiver-wire-spec.md § 2) —
    # nothing that landed in this generally-public ledger endpoint may reveal
    # a pending claim, even to someone who explicitly asks for the type. The
    # resolution (`waiver_clear`) is fine to show: by the time it exists the
    # outcome is real and visible on a roster anyway.
    txns = [t for t in _load_transactions() if t.get("type") not in _SEALED_TXN_TYPES]

    if team:
        t_upper = team.upper()
        def _team_match(t):
            d = t.get("details", {})
            if (d.get("team") or "").upper() == t_upper:
                return True
            return t_upper in [x.upper() for x in d.get("teams", [])]
        txns = [t for t in txns if _team_match(t)]

    if player:
        def _player_match(t):
            d = t.get("details", {})
            if d.get("player") == player:
                return True
            for tr in d.get("transfers", []):
                for asset in tr.get("assets", []):
                    if asset.get("type") == "player" and asset.get("slug") == player:
                        return True
            return False
        txns = [t for t in txns if _player_match(t)]

    if type:
        txns = [t for t in txns if t.get("type") == type]

    txns = sorted(txns, key=lambda t: (t.get("date", ""), t.get("created_at", "")), reverse=True)
    total = len(txns)
    return {"transactions": txns[offset: offset + limit], "total": total}


@router.get("/api/transactions/{txn_id}")
def get_transaction(txn_id: str):
    for t in _load_transactions():
        if t.get("id") == txn_id:
            if t.get("type") in _SEALED_TXN_TYPES:
                raise HTTPException(status_code=404, detail="Transaction not found")
            return t
    raise HTTPException(status_code=404, detail="Transaction not found")


@router.delete("/api/transactions/{txn_id}")
def delete_transaction(txn_id: str, info: dict = Depends(require_role("rosters"))):
    with _txn_lock:
        txns = _load_transactions()
        filtered = [t for t in txns if t.get("id") != txn_id]
        if len(filtered) == len(txns):
            raise HTTPException(status_code=404, detail="Transaction not found")
        # Its record is all that marks the waiver settled: without it the next
        # read of /api/waivers would settle the same waiver a second time.
        if any(t.get("id") == txn_id and t.get("type") == "waiver_clear" for t in txns):
            raise HTTPException(status_code=422, detail=(
                "A waiver result can't be deleted: the waiver would reopen and be settled "
                "again. Correct the player's contract or roster instead."))
        _save_json(TRANSACTIONS_FILE, filtered)
    log_write(info, f"TXN delete — {txn_id}")
    return {"deleted": txn_id}


@router.patch("/api/transactions/{txn_id}")
def patch_transaction(txn_id: str, body: TransactionPatch, info: dict = Depends(require_role("rosters"))):
    with _txn_lock:
        txns = _load_transactions()
        for t in txns:
            if t.get("id") == txn_id:
                t["description"] = body.description
                _save_json(TRANSACTIONS_FILE, txns)
                log_write(info, f"TXN note edit — {txn_id}")
                return t
        raise HTTPException(status_code=404, detail="Transaction not found")


# ── Trade validation endpoint ─────────────────────────────────────────────────

def _trade_fact_sheet(details, ctx: dict) -> dict:
    """Per-team financial snapshot the simulator renders alongside the checks.
    Reuses _trade_flows so the numbers shown are the exact ones the validator
    judged — no parallel cap math on the client."""
    bios = ctx["bios"]; season = ctx["cur_season"]
    outgoing, incoming, out_players, in_players = _trade_flows(details, bios, season)

    draft_holds = _trade_draft_holds(details, bios, season)
    # Releases on the trade count toward the roster here as in _validate_trade.
    releases = _valid_trade_releases(details, bios, ctx.get("txn_date"))
    teams: dict[str, dict] = {}
    for team in sorted(set(outgoing) | set(incoming) | set(out_players) | set(in_players) | set(releases)):
        out = outgoing.get(team, 0)
        inc = incoming.get(team, 0)
        before = _count_standard_roster(team)
        out_std = sum(1 for s in out_players.get(team, [])
                      if _is_standard_roster_slot(bios.get(s, {}).get("type", "")))
        in_std  = sum(1 for s in in_players.get(team, [])
                      if _is_standard_roster_slot(bios.get(s, {}).get("type", "")))
        current = _compute_team_salary(team, bios, season)
        current_ex_holds = _compute_team_salary_ex_holds(team, bios, season)
        apron_now = _apron_salary_now(team, bios, season, ctx["cap_levels"])
        released_std = sum(1 for s in releases.get(team, [])
                           if _is_standard_roster_slot(bios.get(s, {}).get("type", "")))
        after = before - out_std + in_std - released_std
        deficiency, charge = _empty_roster_charge(after, season, ctx["cap_levels"])
        # Which hard cap (if any) this team is actually locked to (§ 1.4) — the
        # sim needs this to show the *correct* apron, not always "1st Apron"
        # regardless of whether the team is capped at the 1st, the 2nd, or not
        # hard-capped at all (only the league-wide Hard Cap then applies).
        ts = get_season_state(ctx["team_state"], team, season)
        hard_cap_level = ts.get("hard_cap")
        cl_season = ctx["cap_levels"].get(season, {})
        hard_cap_limit = (cl_season.get("apron1") if hard_cap_level == "first_apron"
                           else cl_season.get("apron2") if hard_cap_level == "second_apron"
                           else None)

        # Salary-matching headroom, computed with the same tier branch
        # _check_salary_matching uses (§ 4.2 tiers below the First Apron, the
        # flat outgoing + $250K limit at/above it) so an exported trade sheet
        # can show "Max Incoming" without a second copy of the rule.
        apron1_lvl = cl_season.get("apron1")
        apron2_lvl = cl_season.get("apron2")
        if apron1_lvl is None:
            max_incoming = None
        elif apron_now >= apron1_lvl:
            max_incoming = out + 250_000
        else:
            max_incoming = _salary_match_limit(out, cl_season.get("cap"))

        # The largest single outgoing salary — what this team could send without
        # aggregating. If the incoming total needs more than that one leg
        # supports, the deal is only possible by combining salaries (§ 4.4).
        leg_salaries = [
            _parse_dollar((bios.get(s, {}).get("salaries") or {}).get(season, ""))
            for s in out_players.get(team, [])
        ]
        unaggregated = max(leg_salaries) if leg_salaries else 0
        if apron1_lvl is None:
            unaggregated_max_incoming = None
            needs_aggregation = False
        else:
            unaggregated_max_incoming = (unaggregated + 250_000
                                          if apron_now >= apron1_lvl
                                          else _salary_match_limit(unaggregated, cl_season.get("cap")))
            needs_aggregation = len(leg_salaries) >= 2 and inc > unaggregated_max_incoming

        projected_ex_holds = current_ex_holds - out + inc + charge
        apron_after = ("second_apron" if apron2_lvl is not None and projected_ex_holds >= apron2_lvl
                       else "first_apron" if apron1_lvl is not None and projected_ex_holds >= apron1_lvl
                       else None)

        teams[team] = {
            "team": team,
            "current_salary": current,
            "current_salary_ex_holds": current_ex_holds,
            "outgoing_salary": out,
            "incoming_salary": inc,
            # Empty Roster Charge (§ 2.1a) is folded in here too, so the sim's
            # displayed "New salary" / apron-room figures match exactly what
            # _validate_trade judged — no parallel, divergent cap math.
            "projected_salary": current - out + inc + charge + draft_holds.get(team, 0),
            "projected_salary_ex_holds": projected_ex_holds,
            "players_out": out_players.get(team, []),
            "players_in": in_players.get(team, []),
            "standard_count_before": before,
            "standard_count_after": after,
            "empty_roster_deficiency": deficiency,
            "empty_roster_charge": charge,
            "hard_cap_level": hard_cap_level,
            "hard_cap_limit": hard_cap_limit,
            "max_incoming": max_incoming,
            "unaggregated_outgoing": unaggregated,
            "unaggregated_max_incoming": unaggregated_max_incoming,
            "needs_aggregation": needs_aggregation,
            "apron_after": apron_after,
        }

    return {
        "season": season,
        "cap_levels": ctx["cap_levels"].get(season, {}),
        "salary_match_amount": _salary_match_amount(ctx["cap_levels"].get(season, {}).get("cap")),
        "teams": teams,
    }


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


def _validation_result(checks: list[CheckResult], fact_sheet: dict) -> TransactionValidationResult:
    # Warnings (e.g. a single-leg trade, an advisory § 3.11 max) don't make a
    # transaction illegal — only errors do, matching the submit path where
    # warnings are force-through-able.
    return TransactionValidationResult(
        legal=not any(not c.passed and c.level == "error" for c in checks),
        checks=checks,
        fact_sheet=fact_sheet,
    )


def _require_validatable(team: str, player: str, ctx: dict) -> None:
    """Reject input the validators would silently sail through.

    A validator handed an unknown team reads its salary as $0 and every check
    passes vacuously — the simulator would print a confident "LEGAL" for a
    transaction it never actually evaluated. A wrong verdict is worse than an
    error, so these fail loudly instead of scoring.
    """
    if team.upper() not in VALID_TEAMS:
        raise HTTPException(400, f"Unknown team '{team}'.")
    if player not in ctx["bios"]:
        raise HTTPException(400, f"Unknown player '{player}'.")


def _require_trade_validatable(body: "TradeValidateInput", ctx: dict) -> None:
    """The same guard for a trade, which has many teams and many players
    instead of one of each.

    `/api/validate/trade` had no guard at all, so an unknown team was scored
    rather than refused: it reported "ZZZ: projected salary $13,738,093 within
    hard-cap limits" and "ZZZ: -1 standard players after trade (max 15)" —
    both *passing* — off a roster count that had gone negative. Every check
    that team touches passes vacuously, so a trade whose salaries happened to
    match would have come back a confident LEGAL for a transaction involving a
    team that does not exist.
    """
    for tr in body.transfers:
        for team in (tr.from_team, tr.to_team):
            if (team or "").upper() not in VALID_TEAMS:
                raise HTTPException(400, f"Unknown team '{team}'.")
        for asset in tr.assets:
            if asset.type == "player" and asset.slug not in ctx["bios"]:
                raise HTTPException(400, f"Unknown player '{asset.slug}'.")
    for team, slugs in (getattr(body, "releases", None) or {}).items():
        if (team or "").upper() not in VALID_TEAMS:
            raise HTTPException(400, f"Unknown team '{team}'.")
        for slug in slugs:
            if slug not in ctx["bios"]:
                raise HTTPException(400, f"Unknown player '{slug}'.")


def _signing_fact_sheet(team: str, player: str, contract, ctx: dict, *,
                        signing_method: Optional[str],
                        bird_rights_type: Optional[str] = None,
                        eaps_assumption: Optional[str] = None) -> dict:
    """Financial snapshot for a signing, rendered by the simulator alongside
    the checks. Every figure here is produced by the same helpers
    `_validate_sign` uses (`_signee_existing_hold`, `_resolve_mle_bucket`,
    `_compute_team_salary*`), so the sheet can't show a team room the
    validator didn't credit it with.
    """
    bios = ctx["bios"]; season = ctx["cur_season"]
    cl = ctx["cap_levels"].get(season, {})

    books = _signing_books(team, player, contract.salaries, bios, season,
                           ctx["cap_levels"], two_way=contract.type == "two-way")
    current, current_ex_holds = books.current, books.current_ex_holds
    existing_hold, is_fa_hold = books.existing_hold, books.is_fa_hold
    new_sal, projected_ex_holds = books.new_sal, books.projected_ex_holds
    # What the § 3.1 cap-room test actually measures against: Team Salary with
    # holds included (§ 3.10), net of the signee's own hold, plus any § 2.1a
    # charge left after the signing.
    salary_before_net = books.funding_base
    cap = cl.get("cap")
    cap_room = (cap - salary_before_net) if cap is not None else None
    # Free-agent holds still on the books for *other* players — the figure the
    # funding check cites when it explains that renouncing would create room.
    other_holds = books.other_holds

    ts = get_season_state(ctx["team_state"], team, season)
    hard_cap_level = ts.get("hard_cap")
    hard_cap_limit = (cl.get("apron1") if hard_cap_level == "first_apron"
                      else cl.get("apron2") if hard_cap_level == "second_apron"
                      else None)
    apron1, apron2 = cl.get("apron1"), cl.get("apron2")

    def _apron_at(salary: int) -> Optional[str]:
        if apron2 is not None and salary >= apron2:
            return "second_apron"
        if apron1 is not None and salary >= apron1:
            return "first_apron"
        return None

    # Remaining balance in whichever exception bucket this method draws on.
    exception = None
    # Same figures the funding check resolves the bucket from, so the two
    # can't name different exceptions.
    bucket = _resolve_mle_bucket(signing_method, ts, books.funding_base,
                                 books.funding_base_ex_holds, cl)
    if bucket:
        _resolved, amount_key, label = bucket
        amount = cl.get(amount_key)
        if amount is not None:
            used = ts.get("mle_used") or 0
            exception = {
                "label": label, "amount": amount,
                "used": used, "remaining": amount - used,
            }

    before = _count_standard_roster(team, bios=bios)
    after = books.standard_after

    trailing_hold = _preview_fa_hold(
        bios.get(player) or {}, team, contract, ctx["cap_levels"],
        bird_rights_type=bird_rights_type, eaps_assumption=eaps_assumption,
        slug=player, signing_method=signing_method,
    )

    return {
        "season": season,
        "cap_levels": cl,
        "team": team,
        "player": player,
        "player_name": (bios.get(player, {}) or {}).get("name", player),
        "signing_method": signing_method,
        "bird_rights_type": bird_rights_type,
        "contract_type": contract.type,
        "salaries": dict(contract.salaries or {}),
        "cap_holds": dict(contract.cap_holds or {}),
        "trailing_hold": trailing_hold,
        "new_salary": new_sal,
        "current_salary": current,
        "current_salary_ex_holds": current_ex_holds,
        "existing_hold": existing_hold,
        "existing_hold_is_fa": is_fa_hold,
        "unrenounced_other_holds": other_holds,
        "salary_before_net_of_hold": salary_before_net,
        "projected_salary_ex_holds": projected_ex_holds,
        "cap_room": cap_room,
        "hard_cap_level": hard_cap_level,
        "hard_cap_limit": hard_cap_limit,
        "apron_before": _apron_at(books.funding_base_ex_holds),
        "apron_after": _apron_at(projected_ex_holds),
        "exception": exception,
        "standard_count_before": before,
        "standard_count_after": after,
        "empty_roster_charge_after": books.erc_after,
        # § 3.12: {season, days, of} when a signing today prorates Year 1.
        "minimum_proration": _minimum_proration(ctx.get("txn_date")),
    }


@router.post("/api/validate/trade")
def validate_trade(body: TradeValidateInput):
    ctx = _validation_ctx()
    _require_trade_validatable(body, ctx)
    return _validation_result(_validate_trade(body, ctx), _trade_fact_sheet(body, ctx))


class TradeFitIn(BaseModel):
    team: str
    incoming: list[int] = []


def _trade_fit(team: str, incoming: list[int], ctx: dict) -> dict:
    """For each incoming salary, the least outgoing salary `team` must send
    back to take it in, and how: a banked TPE or an exception with nothing
    back (`tpe`, `exception`), cap room (`room`), or matching (`match`).
    `min_outgoing` is None when no amount of outgoing salary makes it fit.

    Every answer comes from the trade check's own helpers
    (`_check_salary_matching`, `_check_exception_absorption`,
    `_check_tpe_absorption`'s rules, the hard caps), searched rather than
    restated, so this can't credit a team with room the trade check wouldn't.
    It ignores the other side of the trade and the § 4.4 aggregation bar: a
    pre-filter for /trade's market, not a verdict. `single_leg` says the team
    is at the Second Apron, so the outgoing must be one player (§ 4.4)."""
    bios, season = ctx["bios"], ctx["cur_season"]
    caps, ts = ctx["cap_levels"], ctx.get("team_state")
    cl = caps.get(season, {})
    current = _compute_team_salary(team, bios, season)
    ex = _compute_team_salary_ex_holds(team, bios, season)
    apron_now = _apron_salary_now(team, bios, season, caps)
    apron2 = cl.get("apron2")
    today = league_today_str()
    tpe_max = max([e.get("remaining", 0) for e in ctx.get("trade_exceptions", {}).get(team, [])
                   if e.get("expires_date", "") >= today] or [0])

    def hard_caps_ok(out: int, inc: int) -> bool:
        projected = ex - out + inc
        return (_hard_cap_check(team, projected, season, ts or {}, caps) is None
                and _universal_hard_cap_check(team, projected, season, caps) is None)

    def fits(out: int, inc: int) -> bool:
        sm = _check_salary_matching(team, out, inc, current, caps, season, team_state=ts,
                                    team_salary_ex_holds_before=apron_now)
        return (sm is None or sm.passed) and hard_caps_ok(out, inc)

    def smallest(ok, lo: int, hi: int) -> Optional[int]:
        """Least value in [lo, hi] where ok() holds, ok being monotonic."""
        if not ok(hi):
            return None
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if ok(mid):
                hi = mid
            else:
                lo = mid
        return lo if ok(lo) else hi

    # Each exception's largest absorbable amount, found once by searching
    # the real check (it passes for any amount up to the remaining balance).
    exc_max = 0
    for exc in ("ntmle", "tmle", "room_exception", "bae"):
        def absorbs(amount: int, exc=exc) -> bool:
            return _check_exception_absorption(team, amount, exc, current, apron_now, cl, ts, season, bios=bios).passed
        if not absorbs(0):
            continue
        lo, hi = 0, 200_000_000
        if absorbs(hi):
            exc_max = max(exc_max, hi)
            continue
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if absorbs(mid):
                lo = mid
            else:
                hi = mid
        exc_max = max(exc_max, lo)

    results, memo = [], {}
    for inc in incoming[:1000]:
        inc = max(0, int(inc))
        if inc not in memo:
            if inc <= tpe_max and hard_caps_ok(0, inc):
                memo[inc] = (0, "tpe")
            elif inc <= exc_max and hard_caps_ok(0, inc):
                memo[inc] = (0, "exception")
            else:
                out = smallest(lambda o: fits(o, inc), 0, inc + 100_000_000)
                via = None if out is None else ("room" if out == 0 and inc > 0 else "match")
                memo[inc] = (out, via)
        out, via = memo[inc]
        results.append({"incoming": inc, "min_outgoing": out, "via": via})
    return {"team": team, "season": season, "single_leg": apron2 is not None and apron_now >= apron2,
            "results": results}


@router.post("/api/validate/trade-fit")
def validate_trade_fit(body: TradeFitIn):
    """How much salary `team` must send back to take in each incoming salary.
    Read-only and public like the other /api/validate endpoints."""
    team = body.team.upper()
    if team not in VALID_TEAMS:
        raise HTTPException(status_code=404, detail="Unknown team")
    return _trade_fit(team, body.incoming, _validation_ctx())


@router.post("/api/validate/sign")
def validate_sign(body: SignDetails, office: bool = False):
    """Non-mutating § 3.1–§ 3.13 check of a free-agent signing, for the
    transaction simulator. Shares `_validate_sign` with `POST
    /api/transactions`, so a "legal" verdict here is what the office accepts —
    but this endpoint never writes: no roster, bio, team-state or ledger
    change, and no auth, exactly like `/api/validate/trade`.

    `?office=1` judges it as the office's own signing, which refuses another
    team's RFA (§ 3.15). The FA offer form and the PDC leave it off: there a
    rival's offer on an RFA is legal, and becomes an offer sheet if it wins."""
    ctx = {**_validation_ctx(), "office_sign": office}
    _require_validatable(body.team, body.player, ctx)
    # Judged as it would be signed today, Year 1 prorated as apply_sign does.
    prorated = _prorate_minimum_year1(body, ctx["bios"], ctx["cap_levels"], ctx["txn_date"])
    fact_sheet = _signing_fact_sheet(
        body.team.upper(), body.player, body.contract, ctx,
        signing_method=body.signing_method,
        bird_rights_type=body.bird_rights_type,
        eaps_assumption=body.eaps_assumption,
    )
    fact_sheet["prorated_year1"] = prorated
    return _validation_result(_validate_sign(body, ctx), fact_sheet)


@router.post("/api/validate/sign_pick")
def validate_sign_pick(body: SignPickDetails):
    """Non-mutating Article VII check of a draft-pick signing.

    Shares `_validate_sign_pick` with `POST /api/transactions` and writes
    nothing. The team is **derived from the roster holding the rights**, never
    taken from the request — same as the apply path, so the two can't disagree
    about who is signing the player.
    """
    ctx = _validation_ctx()
    if body.player not in ctx["bios"]:
        raise HTTPException(400, f"Unknown player '{body.player}'.")
    team = _build_team_map().get(body.player)
    if not team:
        raise HTTPException(400, f"'{body.player}' is not on any roster.")
    fact_sheet = _signing_fact_sheet(
        team, body.player, body.contract, ctx,
        signing_method="draft_pick",
        bird_rights_type=body.bird_rights_type,
        eaps_assumption=body.eaps_assumption,
    )
    bio = ctx["bios"].get(body.player) or {}
    fact_sheet["rookie_scale"] = _rookie_scale_contract(
        bio.get("draft_year"), bio.get("draft_round"), bio.get("draft_pick"))
    return _validation_result(_validate_sign_pick(body, ctx), fact_sheet)


@router.post("/api/validate/convert_twoway")
def validate_convert_twoway(body: ConvertTwoWayDetails):
    """Non-mutating check of a two-way → standard conversion.

    Shares `_validate_convert_twoway` with `POST /api/transactions` and writes
    nothing. The team is **derived from the roster**, never taken from the
    request — same as `_apply_convert_twoway` and the same reasoning as
    `validate_sign_pick`.

    This is why `/transactions` used to be able to demand an EAPS answer with
    nowhere to give one: `_apply_convert_twoway` prices the trailing § 3.10
    hold through the same `_autofill_fa_hold_amounts` a signing goes through,
    and rejects with a 422 when that hold is Full Bird and the season has no
    real EAPS on file — but with no validator here, the office form had no
    fact sheet to read `needs_eaps` off of, so it never revealed the field
    that would have answered the question before submit.
    """
    ctx = _validation_ctx()
    if body.player not in ctx["bios"]:
        raise HTTPException(400, f"Unknown player '{body.player}'.")
    team = _build_team_map().get(body.player)
    if not team:
        raise HTTPException(400, f"'{body.player}' is not on any roster.")
    fact_sheet = _signing_fact_sheet(
        team, body.player, body.contract, ctx,
        signing_method=body.signing_method,
        bird_rights_type=body.bird_rights_type,
        eaps_assumption=body.eaps_assumption,
    )
    return _validation_result(_validate_convert_twoway(body, ctx), fact_sheet)


@router.post("/api/validate/extension")
def validate_extension(body: ExtensionDetails):
    """Non-mutating § 6.2 / § 6.3 check of a contract extension. Shares
    `_validate_extension` with `POST /api/transactions`, so a "legal" verdict
    here is what the office accepts — but this endpoint never writes, no
    auth, same terms as every other `/api/validate/*` endpoint.

    The team is taken from the request (unlike sign_pick/convert_twoway)
    because an extension proposal can legitimately be modeled before the
    player's own roster entry settles who's asking — same as `/validate/sign`."""
    ctx = _validation_ctx()
    _require_validatable(body.team, body.player, ctx)
    fact_sheet = _extension_fact_sheet(body, ctx)
    return _validation_result(_validate_extension(body, ctx), fact_sheet)


@router.get("/api/rookie-scale/contract/{slug}")
def get_rookie_scale_contract(slug: str):
    """The § 7.1 contract a given drafted player is entitled to, ready to load
    straight into a contract form.

    Exists so the office form doesn't reimplement § 7.1 to prefill itself —
    same doctrine as `/free-agency`: the page renders figures, it never derives
    them. Returns `{"scale": null, ...}` for a second-rounder or a draft year
    with no table loaded, which the form shows as "enter terms by hand".
    """
    bios = load_player_bios()
    if slug not in bios:
        raise HTTPException(404, f"Unknown player '{slug}'.")
    bio = bios[slug]
    scale = _rookie_scale_contract(bio.get("draft_year"), bio.get("draft_round"),
                                   bio.get("draft_pick"))
    return {
        "player": slug,
        "draft_year": bio.get("draft_year"),
        "draft_round": bio.get("draft_round"),
        "draft_pick": bio.get("draft_pick"),
        "scale": scale,
        "second_round": _second_round_scale_options(bio),
    }


def _second_round_scale_options(bio: dict) -> Optional[dict]:
    """§ 7.1's two second-round deals for a drafted second-rounder, keyed
    "2+1" and "3+1", each in `_rookie_scale_contract`'s shape — or None.

    Priced by the same `_second_round_scale_contract` the validator scores
    against, so the form's figures and the verdict can't disagree. Before
    2026-09-25 the form only said "enter the structure by hand": four figures,
    each off a different season's table at a different tier, which is how a
    flat minimum got posted for two Utah picks on 2026-08-27.

    Year 1 is the later of the draft season and the current league year, so a
    pick signed a year after its draft starts in the right season. Each option
    ends in its § 3.10 hold with no amount; the apply path prices it. A 2+1
    ends with 3 years of experience (RFA), a 3+1 with 4 (UFA, § 3.1).
    """
    draft_year = bio.get("draft_year")
    if bio.get("draft_round") != 2 or not draft_year:
        return None
    cap_levels = json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {}
    first = max(f"{draft_year % 100:02d}-{(draft_year + 1) % 100:02d}",
                _current_league_year(), key=_season_start)
    options = {}
    for label, years, hold in (("2+1", 3, "RFA"), ("3+1", 4, "UFA")):
        seasons = [first] + [_season_shift(first, i) for i in range(1, years)]
        priced = _second_round_scale_contract(
            ContractIn(salaries={s: "$0" for s in seasons}), cap_levels)
        if not priced:
            continue  # no minimum scale configured that far out
        trailing = _season_shift(first, years)
        priced["cap_holds"][trailing] = hold
        priced["seasons"].append(trailing)
        options[label] = priced
    return options or None


@router.get("/api/offer-sheets/open")
def list_open_offer_sheets(team: Optional[str] = None):
    """Offer sheets extended but not yet resolved (§ 3.15). Public.

    This endpoint is the guard that makes splitting the offer from the decision
    safe. Before the split, an offer with no follow-up was indistinguishable from
    a completed one and simply vanished — the player sat on nothing but their old
    RFA hold, silently. Every surface that shows a pending offer reads this.

    `overdue` marks an offer past its 48-hour window. Nothing auto-resolves:
    silently moving a real player on a timer is worse than a late decision, so an
    expired offer nags until a human settles it.
    """
    today = _current_league_year_today()
    offers = _open_offer_sheets()
    if team:
        t = team.upper()
        offers = [o for o in offers if t in (o["offering_team"], o["retaining_team"])]
    bios = load_player_bios()
    return [
        {**o,
         "player_name": (bios.get(o["player"]) or {}).get("name") or o["player"],
         "overdue": bool(o["deadline"] and o["deadline"] < today)}
        for o in offers
    ]


def _current_league_year_today() -> str:
    return league_today_str()


@router.post("/api/validate/offer_sheet_decision")
def validate_offer_sheet_decision(body: OfferSheetDecisionDetails):
    """Non-mutating § 3.15 check of resolving an open offer sheet. Shares its
    validator with the submit path."""
    ctx = _validation_ctx()
    offer = next((o for o in _open_offer_sheets() if o["id"] == body.offer_id), None)
    if offer is None:
        raise HTTPException(400, f"No open offer sheet with id '{body.offer_id}'.")
    return _validation_result(
        _validate_offer_sheet_decision(body, ctx),
        {"offer": offer, "outcome": body.outcome,
         "signing_team": offer["retaining_team"] if body.outcome == "matched" else offer["offering_team"]},
    )


@router.post("/api/validate/option")
def validate_option(body: OptionDetails):
    """Non-mutating § 6.1 check of an option decision. Shares `_validate_option`
    with `POST /api/transactions` and `POST /api/self/option`. Public, no auth,
    same terms as `/api/validate/renounce` — this is what the roster page's
    confirm dialog shows an owner before they exercise or decline a TEAM_OPT.
    No fact sheet: neither branch moves cap dollars (§ 1.3 already counts a
    TEAM_OPT year's salary before it's exercised), so the check messages
    themselves are the whole story."""
    ctx = _validation_ctx()
    if body.player not in ctx["bios"]:
        raise HTTPException(400, f"Unknown player '{body.player}'.")
    hold = _option_hold_preview(body, ctx) if body.decision == "decline" else None
    return _validation_result(_validate_option(body, ctx), {"hold": hold} if hold else {})


@router.post("/api/validate/renounce")
def validate_renounce(body: RenounceDetails):
    """Non-mutating § 3.10 check of a renounce. Shares `_validate_renounce` and
    `_renounce_eligibility` with `POST /api/transactions`, so the verdict here is
    what the office accepts — and, more to the point, what the roster page's
    confirmation dialog shows an owner before they commit. Never writes, no auth,
    on the same terms as `/api/validate/sign`."""
    ctx = _validation_ctx()
    if body.player not in ctx["bios"]:
        raise HTTPException(400, f"Unknown player '{body.player}'.")
    return _validation_result(_validate_renounce(body, ctx), _renounce_fact_sheet(body, ctx))


@router.post("/api/validate/qualifying_offer")
def validate_qualifying_offer(body: QualifyingOfferDetails):
    """Non-mutating § 3.1 check of extending or withdrawing a qualifying offer —
    what the roster page's confirm dialog shows before an owner commits. Public,
    no auth, same terms as `/api/validate/renounce`."""
    ctx = _validation_ctx()
    if body.player not in ctx["bios"]:
        raise HTTPException(400, f"Unknown player '{body.player}'.")
    return _validation_result(_validate_qualifying_offer(body, ctx),
                              _qualifying_offer_fact_sheet(body, ctx))


@router.post("/api/self/qualifying-offer")
def self_qualifying_offer(body: SelfQualifyingOfferIn, info: dict = Depends(get_token_info)):
    """Owner extends or withdraws a qualifying offer from their own roster page
    (§ 3.1). Same three properties as `self_renounce`: the team comes from the
    player's roster row, never the caller; no force; the date is the server's.
    No `amount` override either — an owner gets the formula's figure."""
    with _txn_lock:
        bios = load_player_bios()
        if body.player not in bios:
            raise HTTPException(status_code=404, detail=f"Unknown player '{body.player}'.")
        team = _build_team_map().get(body.player)
        if not team:
            raise HTTPException(status_code=422, detail=f"{body.player!r} is not on any roster.")
        if not is_front_office(info, team):
            raise HTTPException(status_code=403,
                                detail=f"Only {team}'s front office can make {team}'s qualifying offers.")

        txn_date = league_today_str()
        details = QualifyingOfferDetails(player=body.player, action=body.action)
        ctx = {
            "bios":       bios,
            "team_state": load_team_state(),
            "cap_levels": json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {},
            "cur_season": _season_for_date(txn_date),
            "txn_date":   txn_date,
            "trade_exceptions": load_trade_exceptions(),
        }
        checks = _validate_qualifying_offer(details, ctx)
        if any(not c.passed and c.level == "error" for c in checks):
            raise HTTPException(status_code=422, detail={
                "validation": True,
                "checks": [c.model_dump() for c in checks],
                "can_force": False,
            })

        txn_id = secrets.token_hex(8)
        name = _display_name(bios[body.player].get("name") or body.player)
        applied_team, season, rec = _apply_qualifying_offer(details, txn_date, info, txn_id=txn_id)
        verb = "extend" if body.action == "extend" else "withdraw"
        txn = {
            "id": txn_id,
            "type": "qualifying_offer",
            "date": txn_date,
            "created_by": info.get("name", "unknown"),
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "description": body.description or f"{applied_team} {verb}s {name}'s {season} qualifying offer",
            "details": {**details.model_dump(), "team": applied_team, "season": season,
                        "amount": rec.get("amount"), "_source": "owner_self_serve"},
        }
        _append_transaction(txn)
    _notify_self_serve(txn)
    return {"ok": True, "transaction": txn, "checks": [c.model_dump() for c in checks]}


def _notify_self_serve(txn: dict) -> None:
    """Discord for a move an owner made on the site, which nobody else will
    post (docs/discord-integrations.md § "Owner moves on the site"). The line
    in #fa-news is the league's announcement; the embed is relayed into
    #roster-log, since a bot post in #fa-news is not. A release doesn't come
    through here — `notify_waived` announces it in #waivers, which is relayed
    already, so its embed stays unrelayed."""
    notify_transaction(txn, relay_to_roster_log=True)
    announce_roster_move(txn)


@router.post("/api/self/renounce")
def self_renounce(body: SelfRenounceIn, info: dict = Depends(get_token_info)):
    """Owner-initiated renounce from their own team's roster page (§ 3.10).

    Deliberately narrower than `POST /api/transactions`, which stays on the
    `rosters` role. Three properties make this safe to expose to owners:

      * **The team is derived, never supplied.** It's resolved from the player's
        actual roster row, then matched against the caller's owner tenure — a
        caller cannot name a team to claim authority over.
      * **No force.** Error-level checks are fatal here, full stop. The whole
        point of an owner-facing write is that it can't be pushed past a rule.
      * **Server-stamped date.** No backdating a transaction into a prior league
        year to dodge a cap position.

    Everything else — validation, application, ledger append, snapshot — goes
    through the same code the office path uses.
    """
    player = body.player
    with _txn_lock:
        bios = load_player_bios()
        if player not in bios:
            raise HTTPException(status_code=404, detail=f"Unknown player '{player}'.")

        team = _build_team_map().get(player)
        if not team:
            raise HTTPException(status_code=422, detail=f"{player!r} is not on any roster.")
        if not is_front_office(info, team):
            raise HTTPException(
                status_code=403,
                detail=f"Only {team}'s front office can renounce {team} players.",
            )

        txn_date = league_today_str()
        details = RenounceDetails(player=player)
        ctx = {
            "bios":       bios,
            "team_state": load_team_state(),
            "cap_levels": json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {},
            "cur_season": _season_for_date(txn_date),
            "txn_date":   txn_date,
            "trade_exceptions": load_trade_exceptions(),
        }
        checks = _validate_renounce(details, ctx)
        if any(not c.passed and c.level == "error" for c in checks):
            raise HTTPException(status_code=422, detail={
                "validation": True,
                "checks": [c.model_dump() for c in checks],
                "can_force": False,
            })

        txn_id = secrets.token_hex(8)
        applied_team, snapshot = _apply_renounce(details, txn_date, info)
        txn = {
            "id": txn_id,
            "type": "renounce",
            "date": txn_date,
            "created_by": info.get("name", "unknown"),
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "description": body.description or f"{applied_team} renounce",
            "details": {
                "player": player,
                "team": applied_team,
                "_snapshot": snapshot,
                # Marks the transaction as owner self-serve rather than
                # office-entered, so the ledger shows who actually pulled the
                # trigger even though created_by already names them.
                "_source": "owner_self_serve",
            },
        }
        _append_transaction(txn)
    _notify_self_serve(txn)
    return {"ok": True, "transaction": txn, "checks": [c.model_dump() for c in checks]}


@router.post("/api/self/option")
def self_option(body: SelfOptionIn, info: dict = Depends(get_token_info)):
    """Owner-initiated TEAM_OPT exercise/decline from their own team's roster
    page (§ 6.1).

    **PLAYER_OPT is rejected outright.** That decision is PDC's own judgment
    call and the team never even initiates it (docs/pdc-free-agency-spec.md)
    — this endpoint only ever acts on a TEAM_OPT, found automatically from
    the player's own cap holds rather than asked for, since a player has at
    most one live option year at a time.

    Same three safety properties as `self_renounce`: the team is derived
    from the player's own roster row, never supplied; no force, a real error
    is always fatal; the date is server-stamped. On decline, UFA vs RFA is
    § 3.1's experience test (`_option_fa_tag`), adopted 2026-10-02; the owner
    no longer picks it.
    """
    player = body.player
    if body.decision not in ("accept", "decline"):
        raise HTTPException(status_code=422, detail="decision must be 'accept' or 'decline'")
    if body.cap_hold_type not in (None, "UFA", "RFA"):
        raise HTTPException(status_code=422, detail="cap_hold_type must be UFA or RFA")

    with _txn_lock:
        bios = load_player_bios()
        if player not in bios:
            raise HTTPException(status_code=404, detail=f"Unknown player '{player}'.")

        team = _build_team_map().get(player)
        if not team:
            raise HTTPException(status_code=422, detail=f"{player!r} is not on any roster.")
        if not is_front_office(info, team):
            raise HTTPException(
                status_code=403,
                detail=f"Only {team}'s front office can act on {team} players.",
            )

        holds = bios[player].get("cap_holds") or {}
        team_opt_years = sorted((yr for yr, typ in holds.items() if typ == "TEAM_OPT"), key=_season_start)
        if not team_opt_years:
            if any(typ == "PLAYER_OPT" for typ in holds.values()):
                raise HTTPException(
                    status_code=422,
                    detail=f"{player!r} has a PLAYER_OPT, not a TEAM_OPT — that decision belongs to PDC (§ 6.1).",
                )
            raise HTTPException(status_code=422, detail=f"{player!r} has no team option on file.")
        year = team_opt_years[0]

        txn_date = league_today_str()
        details = OptionDetails(player=player, decision=body.decision, option_type="TEAM_OPT",
                                year=year, cap_hold_type=body.cap_hold_type,
                                eaps_assumption=body.eaps_assumption)
        ctx = {
            "bios":       bios,
            "team_state": load_team_state(),
            "cap_levels": json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {},
            "cur_season": _season_for_date(txn_date),
            "txn_date":   txn_date,
            "trade_exceptions": load_trade_exceptions(),
        }
        checks = _validate_option(details, ctx)
        if any(not c.passed and c.level == "error" for c in checks):
            raise HTTPException(status_code=422, detail={
                "validation": True,
                "checks": [c.model_dump() for c in checks],
                "can_force": False,
            })

        txn_id = secrets.token_hex(8)
        applied_team = _apply_option(details, info)
        txn = {
            "id": txn_id,
            "type": "option",
            "date": txn_date,
            "created_by": info.get("name", "unknown"),
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "description": body.description or f"{applied_team} {body.decision}s {player}'s {year} team option",
            "details": {**details.model_dump(), "team": applied_team, "_source": "owner_self_serve"},
        }
        _append_transaction(txn)
    _notify_self_serve(txn)
    return {"ok": True, "transaction": txn, "checks": [c.model_dump() for c in checks]}


@router.post("/api/validate/release")
def validate_release(body: ReleaseValidateInput):
    """Non-mutating § 5.1 check of a release. Shares `_validate_release` with
    `POST /api/transactions` and `POST /api/self/release`. Public, no auth,
    same terms as `/api/validate/renounce`. The fact sheet is the dead cap by
    season under each payment method, from the code the release itself runs."""
    ctx = _validation_ctx()
    if body.txn_date:
        ctx["txn_date"] = body.txn_date
        ctx["cur_season"] = _season_for_date(body.txn_date)
    if body.player not in ctx["bios"]:
        raise HTTPException(400, f"Unknown player '{body.player}'.")
    return _validation_result(_validate_release(body, ctx), _release_fact_sheet(body.player, ctx))


@router.post("/api/self/release")
def self_release(body: SelfReleaseIn, info: dict = Depends(get_token_info)):
    """Owner-initiated release from their own team's roster page (§ 5.1).

    Only the two payment methods `_apply_release` actually implements are
    reachable here: the original payment schedule (the default — omit
    `stretch_years`) and the stretch provision. The rulebook's third method,
    buying out with cap space, has no implementation anywhere in the API to
    call — it isn't offered here, on the office form, or anywhere else.

    Same three safety properties as `self_renounce`: the team is derived
    from the player's own roster row, never supplied; no force, a real
    error is always fatal; the date is server-stamped. Also mirrors the
    office path's waiver-wire behavior — a successful release with a real
    snapshot opens the § 5.1 48-hour claim window exactly as
    `create_transaction`'s release branch does.
    """
    player = body.player
    with _txn_lock:
        bios = load_player_bios()
        if player not in bios:
            raise HTTPException(status_code=404, detail=f"Unknown player '{player}'.")

        team = _build_team_map().get(player)
        if not team:
            raise HTTPException(status_code=422, detail=f"{player!r} is not on any roster.")
        if not is_front_office(info, team):
            raise HTTPException(
                status_code=403,
                detail=f"Only {team}'s front office can release {team} players.",
            )

        txn_date = league_today_str()
        details = ReleaseDetails(player=player, stretch_years=body.stretch_years)
        ctx = {
            "bios":       bios,
            "team_state": load_team_state(),
            "cap_levels": json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {},
            "cur_season": _season_for_date(txn_date),
            "txn_date":   txn_date,
            "trade_exceptions": load_trade_exceptions(),
        }
        checks = _validate_release(details, ctx)
        if any(not c.passed and c.level == "error" for c in checks):
            raise HTTPException(status_code=422, detail={
                "validation": True,
                "checks": [c.model_dump() for c in checks],
                "can_force": False,
            })

        txn_id = secrets.token_hex(8)
        applied_team, dead_cap, terminated_salary, snapshot = _apply_release(details, txn_date, info)
        txn = {
            "id": txn_id,
            "type": "release",
            "date": txn_date,
            "created_by": info.get("name", "unknown"),
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "description": body.description or f"{applied_team} release",
            "details": {
                **details.model_dump(),
                "team": applied_team,
                "dead_cap": dead_cap,
                "terminated_salary": terminated_salary,
                "_snapshot": snapshot,
                "_source": "owner_self_serve",
            },
        }
        _append_transaction(txn)
    notify_transaction(txn)
    if snapshot:
        from .waiver_notify import notify_waived
        notify_waived(player, applied_team)
    return {"ok": True, "transaction": txn, "checks": [c.model_dump() for c in checks]}


@router.get("/api/self/convert_twoway/preview/{slug}")
def preview_self_convert_twoway(slug: str, year2: str = "guaranteed"):
    """Read-only preview of what `POST /api/self/convert_twoway` would
    submit for this player right now — the contract it would build and the
    § 2.2/§ 3.12 checks against it. Public, no auth, writes nothing, same
    terms as `/api/validate/*`: this is what lets the roster page show real
    figures before the owner confirms, without re-deriving them client-side."""
    bios = load_player_bios()
    if slug not in bios:
        raise HTTPException(404, f"Unknown player '{slug}'.")
    bio = bios[slug]
    cap_levels = json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {}
    cur_season = _current_league_year()
    salaries = _self_convert_twoway_contract(bio, slug, cap_levels, cur_season)
    cap_holds = _self_convert_twoway_holds(bio, salaries, year2)
    guarantee_dates = _self_convert_twoway_guarantee_dates(cap_holds)
    details = ConvertTwoWayDetails(
        player=slug,
        contract=ContractIn(type="player", salaries=salaries, cap_holds=cap_holds,
                            guarantee_dates=guarantee_dates),
        signing_method="minimum",
    )
    ctx = {
        "bios":       bios,
        "team_state": load_team_state(),
        "cap_levels": cap_levels,
        "cur_season": cur_season,
        "txn_date":   league_today_str(),
        "trade_exceptions": load_trade_exceptions(),
    }
    checks = _validate_convert_twoway(details, ctx)
    return {
        "legal": not any(not c.passed and c.level == "error" for c in checks),
        "checks": [c.model_dump() for c in checks],
        "salaries": salaries,
        "cap_holds": cap_holds,
        "guarantee_dates": guarantee_dates,
    }


@router.post("/api/self/convert_twoway")
def self_convert_twoway(body: SelfConvertTwoWayIn, info: dict = Depends(get_token_info)):
    """Owner-initiated two-way-to-standard conversion from their own team's
    roster page (§ 2.2), restricted to the one case that needs no PDC
    involvement: a minimum contract matching the length of the player's
    existing two-way deal. Anything else needs the PDC pitch-and-bid path.

    Takes no contract at all — there's nothing to submit. This module's own
    doctrine is "the page renders figures, it never derives them" (see
    `get_rookie_scale_contract`), so `_self_convert_twoway_contract` builds
    the deal server-side, the same helper `preview_self_convert_twoway`
    uses to show it beforehand. `_check_minimum_salary` (now run by
    `_validate_convert_twoway` too, added alongside this endpoint) still
    checks the built contract as a real backstop, but it only enforces a
    floor — the actual "is this exactly the minimum" guarantee comes from
    generating the figure this way, not from checking a submitted one
    against it.

    Same three safety properties as `self_renounce`: the team is derived
    from the player's own roster row, never supplied; no force, a real
    error is always fatal; the date is server-stamped.
    """
    player = body.player
    with _txn_lock:
        bios = load_player_bios()
        if player not in bios:
            raise HTTPException(status_code=404, detail=f"Unknown player '{player}'.")

        team = _build_team_map().get(player)
        if not team:
            raise HTTPException(status_code=422, detail=f"{player!r} is not on any roster.")
        if not is_front_office(info, team):
            raise HTTPException(
                status_code=403,
                detail=f"Only {team}'s front office can act on {team} players.",
            )

        bio = bios[player]
        txn_date = league_today_str()
        cap_levels = json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {}
        cur_season = _season_for_date(txn_date)
        salaries = _self_convert_twoway_contract(bio, player, cap_levels, cur_season)
        cap_holds = _self_convert_twoway_holds(bio, salaries, body.year2)

        details = ConvertTwoWayDetails(
            player=player,
            contract=ContractIn(type="player", salaries=salaries, cap_holds=cap_holds,
                                guarantee_dates=_self_convert_twoway_guarantee_dates(cap_holds)),
            signing_method="minimum",
        )
        ctx = {
            "bios":       bios,
            "team_state": load_team_state(),
            "cap_levels": cap_levels,
            "cur_season": cur_season,
            "txn_date":   txn_date,
            "trade_exceptions": load_trade_exceptions(),
        }
        checks = _validate_convert_twoway(details, ctx)
        if any(not c.passed and c.level == "error" for c in checks):
            raise HTTPException(status_code=422, detail={
                "validation": True,
                "checks": [c.model_dump() for c in checks],
                "can_force": False,
            })

        txn_id = secrets.token_hex(8)
        applied_team = _apply_convert_twoway(details, txn_date, info, txn_id=txn_id)
        txn = {
            "id": txn_id,
            "type": "convert_twoway",
            "date": txn_date,
            "created_by": info.get("name", "unknown"),
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "description": body.description or f"{applied_team} converts {player} to a standard contract",
            "details": {**details.model_dump(), "team": applied_team, "_source": "owner_self_serve"},
        }
        _append_transaction(txn)
    _notify_self_serve(txn)
    return {"ok": True, "transaction": txn, "checks": [c.model_dump() for c in checks]}


def _self_sign_pick_contract(bio: dict, player: str) -> dict:
    """Builds the § 7.1 rookie-scale contract a self-serve pick signing
    would submit. Only ever a 1st-round pick: `_rookie_scale_contract` is a
    true generator (120% of the NBA rookie scale for the slot, 4 years,
    Years 3-4 as team options, deterministic) with a table on file for
    every real draft year. A 2nd-round pick has no generator anywhere in
    the API — `_second_round_scale_contract` only scores a contract someone
    already typed in, and its own comments flag the 4-year structure's
    Years 3-4 tier sequence as provisional, confirmed against just one real
    signing — so a 2nd-rounder stays office-only rather than guessed at
    here. Raises HTTPException on anything that makes this player
    ineligible for the self-serve path at all. Shared by the endpoint and
    its own preview.
    """
    if bio.get("type") != "draft-rights":
        raise HTTPException(
            status_code=422,
            detail=f"{player!r} does not hold unsigned draft rights — only a drafted, unsigned player qualifies.",
        )
    if bio.get("draft_round") != 1:
        raise HTTPException(
            status_code=422,
            detail=(f"{player!r} is a {bio.get('draft_round') or 'unknown'}-round pick — only a "
                    "1st-round pick can be signed here (the rookie-scale figure is deterministic); "
                    "a 2nd-rounder still needs the office form."),
        )
    scale = _rookie_scale_contract(bio.get("draft_year"), bio.get("draft_round"), bio.get("draft_pick"))
    if not scale:
        raise HTTPException(
            status_code=422,
            detail=(f"No rookie-scale table on file for {player!r}'s draft year/pick — enter this "
                    "by hand on /transactions."),
        )
    return scale


@router.get("/api/self/sign_pick/preview/{slug}")
def preview_self_sign_pick(slug: str):
    """Read-only preview of what `POST /api/self/sign_pick` would submit
    for this player right now. Public, no auth, writes nothing, same terms
    as `/api/validate/*` and `preview_self_convert_twoway`."""
    bios = load_player_bios()
    if slug not in bios:
        raise HTTPException(404, f"Unknown player '{slug}'.")
    scale = _self_sign_pick_contract(bios[slug], slug)
    details = SignPickDetails(player=slug, contract=ContractIn(
        type="player", salaries=scale["salaries"], cap_holds=scale["cap_holds"]))
    ctx = {
        "bios":       bios,
        "team_state": load_team_state(),
        "cap_levels": json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {},
        "cur_season": _current_league_year(),
        "txn_date":   league_today_str(),
        "trade_exceptions": load_trade_exceptions(),
    }
    checks = _validate_sign_pick(details, ctx)
    return {
        "legal": not any(not c.passed and c.level == "error" for c in checks),
        "checks": [c.model_dump() for c in checks],
        "salaries": scale["salaries"],
        "cap_holds": scale["cap_holds"],
    }


@router.post("/api/self/sign_pick")
def self_sign_pick(body: SelfSignPickIn, info: dict = Depends(get_token_info)):
    """Owner-initiated Article VII rookie-scale signing from their own
    team's roster page, restricted to a 1st-round pick (see
    `_self_sign_pick_contract` for why a 2nd-rounder stays office-only).

    Takes no contract at all, same reasoning as `self_convert_twoway`: the
    server builds the rookie-scale deal itself via `_rookie_scale_contract`
    rather than asking the owner to submit dollar amounts.

    Same three safety properties as `self_renounce`: the team is derived
    from the player's own roster row, never supplied; no force, a real
    error is always fatal; the date is server-stamped.
    """
    player = body.player
    with _txn_lock:
        bios = load_player_bios()
        if player not in bios:
            raise HTTPException(status_code=404, detail=f"Unknown player '{player}'.")

        team = _build_team_map().get(player)
        if not team:
            raise HTTPException(status_code=422, detail=f"{player!r} is not on any roster.")
        if not is_front_office(info, team):
            raise HTTPException(
                status_code=403,
                detail=f"Only {team}'s front office can act on {team} players.",
            )

        bio = bios[player]
        scale = _self_sign_pick_contract(bio, player)

        txn_date = league_today_str()
        details = SignPickDetails(player=player, contract=ContractIn(
            type="player", salaries=scale["salaries"], cap_holds=scale["cap_holds"]))
        ctx = {
            "bios":       bios,
            "team_state": load_team_state(),
            "cap_levels": json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {},
            "cur_season": _season_for_date(txn_date),
            "txn_date":   txn_date,
            "trade_exceptions": load_trade_exceptions(),
        }
        checks = _validate_sign_pick(details, ctx)
        if any(not c.passed and c.level == "error" for c in checks):
            raise HTTPException(status_code=422, detail={
                "validation": True,
                "checks": [c.model_dump() for c in checks],
                "can_force": False,
            })

        txn_id = secrets.token_hex(8)
        applied_team = _apply_sign_pick(details, txn_date, info, txn_id=txn_id)
        txn = {
            "id": txn_id,
            "type": "sign_pick",
            "date": txn_date,
            "created_by": info.get("name", "unknown"),
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "description": body.description or f"{applied_team} signs {player} to the rookie scale",
            "details": {**details.model_dump(), "team": applied_team, "_source": "owner_self_serve"},
        }
        _append_transaction(txn)
    _notify_self_serve(txn)
    return {"ok": True, "transaction": txn, "checks": [c.model_dump() for c in checks]}


@router.post("/api/validate/stash")
def validate_stash(body: StashDetails):
    """Non-mutating § 7.1/§ 7.4 check of a stash. Shares `_validate_stash` with
    `POST /api/transactions` and `POST /api/self/stash`. Public, no auth, same
    terms as `/api/validate/renounce` — it's what the roster page's stash
    dialog shows before the owner confirms."""
    ctx = _validation_ctx()
    if body.player not in ctx["bios"]:
        raise HTTPException(400, f"Unknown player '{body.player}'.")
    return _validation_result(_validate_stash(body, ctx), {})


@router.post("/api/self/stash")
def self_stash(body: SelfStashIn, info: dict = Depends(get_token_info)):
    """Owner-initiated stash from their own team's roster page (§ 7.1/§ 7.4).

    Same three safety properties as `self_renounce`: the team is derived from
    the player's own roster row, never supplied; no force, a real error is
    always fatal; the date is server-stamped.
    """
    player = body.player
    with _txn_lock:
        bios = load_player_bios()
        if player not in bios:
            raise HTTPException(status_code=404, detail=f"Unknown player '{player}'.")

        team = _build_team_map().get(player)
        if not team:
            raise HTTPException(status_code=422, detail=f"{player!r} is not on any roster.")
        if not is_front_office(info, team):
            raise HTTPException(
                status_code=403,
                detail=f"Only {team}'s front office can act on {team} players.",
            )

        txn_date = league_today_str()
        details = StashDetails(player=player, basis=body.basis, note=body.note)
        ctx = {
            "bios":       bios,
            "team_state": load_team_state(),
            "cap_levels": json.loads(CAP_LEVELS_FILE.read_text()) if CAP_LEVELS_FILE.exists() else {},
            "cur_season": _season_for_date(txn_date),
            "txn_date":   txn_date,
            "trade_exceptions": load_trade_exceptions(),
        }
        checks = _validate_stash(details, ctx)
        if any(not c.passed and c.level == "error" for c in checks):
            raise HTTPException(status_code=422, detail={
                "validation": True,
                "checks": [c.model_dump() for c in checks],
                "can_force": False,
            })

        txn_id = secrets.token_hex(8)
        applied_team = _apply_stash(details, txn_date, info, txn_id=txn_id)
        txn = {
            "id": txn_id,
            "type": "stash",
            "date": txn_date,
            "created_by": info.get("name", "unknown"),
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "description": body.description or f"{applied_team} stashes {player}",
            "details": {**details.model_dump(), "team": applied_team, "_source": "owner_self_serve"},
        }
        _append_transaction(txn)
    _notify_self_serve(txn)
    return {"ok": True, "transaction": txn, "checks": [c.model_dump() for c in checks]}


@router.post("/api/validate/offer_sheet")
def validate_offer_sheet(body: OfferSheetDetails):
    """Non-mutating check of an RFA offer sheet being *extended* (§ 3.15).

    Judged against the **offering** team, matching `_validate_offer_sheet`:
    at offer time the incumbent hasn't decided, and the offering team is the
    one committing the money and carrying the pending hold. The incumbent's
    side is judged separately by `/api/validate/offer_sheet_decision`.

    This endpoint used to read `body.outcome`, left over from the era when an
    offer and its decision were one transaction. `OfferSheetDetails` dropped
    that field in the split, so every call raised AttributeError and returned
    500 — the simulator's offer-sheet mode included. Non-mutating on the same
    terms as `/api/validate/sign`.
    """
    ctx = _validation_ctx()
    _require_validatable(body.offering_team, body.player, ctx)
    resolved = _offer_sheet_signing_team(body)
    if resolved is None:
        # No resolvable signing team. _validate_offer_sheet returns no checks
        # here (the submit path hard-fails it instead), so reporting the usual
        # verdict would read as "legal" off zero checks — say plainly that
        # nothing could be evaluated.
        reason = (
            "Can't evaluate this offer sheet: the player must currently sit on a team's "
            "roster as their restricted free agent, and the offering team must be a real team."
        )
        return TransactionValidationResult(
            legal=False,
            checks=[CheckResult(check="offer_sheet_resolvable", passed=False,
                                level="error", message=reason)],
            fact_sheet={"unresolved": True, "reason": reason},
        )
    team, retaining_team = resolved
    fact_sheet = _signing_fact_sheet(
        team, body.player, body.contract, ctx,
        signing_method=body.signing_method,
        bird_rights_type=body.bird_rights_type,
        eaps_assumption=body.eaps_assumption,
    )
    fact_sheet.update({
        "offering_team": body.offering_team.upper(),
        "retaining_team": retaining_team,
        "signing_team_role": "offering — pending the incumbent's decision",
    })
    return _validation_result(_validate_offer_sheet(body, ctx), fact_sheet)
