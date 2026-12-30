"""Transaction routes: the ledger, `POST /api/transactions`, the read-only
`/api/validate/*` checks and the owners' self-serve moves, plus the entry points
other routers call to apply a deal (`apply_sign`, `apply_trade`, ...).

The rules and the code that applies each type are in routers/txn/, one file per
subject; its __init__.py has the map. This module re-exports all of it."""
import json
import logging
import secrets
import sys
from datetime import datetime, timezone
from types import ModuleType
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException

from .constants import (
    PLAYER_BIOS_FILE, CAP_LEVELS_FILE, TRANSACTIONS_FILE, VALID_TEAMS, _txn_lock, _picks_lock,
)
from .storage import _save_json, log_write, _season_start, _season_for_date, _current_league_year
from .auth import require_role, get_token_info, is_front_office
from .discord_notify import notify_transaction
from .roster_move_notify import announce as announce_roster_move
from . import fo_hooks
from . import inbox
from .league_time import league_today_str
from .players import load_player_bios, _build_team_map, _display_name
from .roster_picks import load_team_state, load_trade_exceptions
from .txn import (
    caps, draft_signing, extensions, free_agents, ledger, models, offer_sheets, options, picks, releases,
    rules, signing, stash, tenure, trades, two_way,
)

# Not used here. Other modules and tests reach these through this one.
from .constants import (  # noqa: F401
    DATA_DIR, ROOKIE_SCALE_FILE, ATTRIBUTES_FILE, PICKS_FILE, TRADING_BLOCK_FILE, TEAM_STATE_FILE,
    TRADE_EXCEPTIONS_FILE,
)
from .storage import (  # noqa: F401
    read_csv, write_csv, _load_json, _parse_dollar, _season_shift, _league_rollovers,
)
from . import odds_refresh  # noqa: F401
from . import season_calendar  # noqa: F401
from .players import save_player_bios, _scrub_trading_block  # noqa: F401
from .roster_picks import load_picks, save_picks, save_team_state, save_trade_exceptions  # noqa: F401

# Defined in routers/txn/. Re-exported so routers.transactions.<name> works everywhere.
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
    _trade_teams, _all_ladder_keys, _holds_outright, _key_label, _ladder_finished, _record_pick_terms,
)
from .txn.ledger import (  # noqa: F401
    _SEALED_TXN_TYPES, _load_transactions, _refuse_unlock_over_txn, _append_transaction,
    _append_historical,
)
from .txn.caps import (  # noqa: F401
    _apply_set_hard_cap, _count_standard_roster, _standard_count_after_departure, _count_two_way_roster,
    _rookie_scale_contract, _draft_rights_hold_due, _draft_rights_hold, _trade_draft_holds,
    _OPEN_OFFERS_CACHE, _open_offer_sheets, _pending_offer_hold, _compute_team_salary,
    _compute_team_salary_ex_holds, load_room_zone_baseline, save_room_zone_baseline,
    snapshot_room_zone_baseline, _ZONE_RECON_HANDLED_TYPES, _ZONE_RECON_UNHANDLED_TYPES,
    _team_salary_as_of_league_year_start, _room_exception_july1_eligible, _MLE_EXCEPTION_LABELS,
    _buyout_salary_above_ntmle, _check_signing_method_funding, _check_tpe_absorption,
    _check_exception_absorption, _signee_existing_hold, _apron_salary_now, _signing_books,
    _validation_ctx,
)
from .txn.tenure import (  # noqa: F401
    _BIRD_LEDGER_CACHE, _HISTORICAL_MATCH_RE, _HISTORICAL_MATCH_WINDOW_DAYS,
    _matched_historical_offer_ids, _player_acquisition_index, _bird_tenure, _contract_start,
    _BIRD_TIER_RANK, _check_bird_rights_declaration, _derive_bird_tier, _hold_bird_tier,
    _autofill_fa_hold_amounts, _preview_fa_hold,
)
from .txn.options import (  # noqa: F401
    _apply_option, _declined_rookie_option, _check_declined_rookie_option, _declined_option_hold,
    _eaps_estimate, _option_hold_preview, _apply_guarantee, TEAM_OPTION_NOTICES_FILE,
    _undecided_team_options, sweep_team_options, _validate_guarantee, _validate_option,
)
from .txn.releases import (  # noqa: F401
    _release_dead_cap, _stretch_length, _stretched_dead_cap, _release_fact_sheet, _apply_release,
    _RENOUNCE_SNAPSHOT_FIELDS, _apply_void_player, _reopen_fa_after_void, _trade_release_plan,
    _valid_trade_releases, _trade_release_checks, _signing_release_checks, _validate_release,
    _validate_void_player,
)
from .txn.signing import (  # noqa: F401
    _apply_sign, _signing_length_check, _check_rfa_outside_signing, _validate_sign,
    _check_signing_eligibility, _TRADED_AWAY_CACHE, _traded_away_index, _check_reacquisition,
    _signed_after_opening_night, _minimum_proration, _is_one_year_deal, _proration_record,
    _PRORATION_SLACK, _prorate_minimum_year1, _check_minimum_salary, _check_minimum_contract_cap_hit,
    _signing_fact_sheet,
)
from .txn.draft_signing import (  # noqa: F401
    _apply_sign_pick, _validate_sign_pick, _PICK_SIGN_DEADLINES, _check_pick_signing_deadline,
    _check_second_round_shape, _second_round_scale_options, _self_sign_pick_contract,
)
from .txn.extensions import (  # noqa: F401
    _player_awards, _ALL_NBN, _rose_rule, _extension_max_salary, _extension_frame, _extension_season,
    _extend_and_trade_limits, _extension_other_salary, _salary_ex_hold, _extension_payer,
    _validate_extension, _extension_fact_sheet, _apply_extension,
)
from .txn.free_agents import (  # noqa: F401
    _renounce_eligibility, _apply_renounce, _CONTRACT_CHANGE_TYPES, _later_contract_change,
    _apply_rescind_renounce, _qo_round_opened, sweep_lapsed_qualifying_offers, _lapsed_fa_holds,
    sweep_fa_holds, _validate_renounce, _renounce_fact_sheet, _validate_rescind_renounce, _qo_subject,
    _validate_qualifying_offer, _qualifying_offer_fact_sheet, _validate_accept_qo,
    _apply_qualifying_offer, _apply_accept_qo,
)
from .txn.offer_sheets import (  # noqa: F401
    _apply_offer_sheet, _apply_offer_sheet_decision, _offer_sheet_signing_team, _validate_offer_sheet,
    _validate_offer_sheet_decision,
)
from .txn.stash import _apply_stash, _in_current_2k, _validate_stash  # noqa: F401
from .txn.trades import (  # noqa: F401
    BRACKETS_FILE, _apply_pick, _normalize_trade_assets, _trade_ownership_problems_now, _all_or_nothing,
    _apply_trade, _trade_hard_cap_season, _set_state_hard_cap, _aggregating_legs, _check_salary_matching,
    _extension_freeze, _check_extension_trade_restriction, _fa_signing_dates, _FA_SIGN_CACHE,
    _fa_signing_window, _check_fa_signing_trade_restriction, _conversion_dates, _conversion_window,
    _check_conversion_trade_restriction, _TRADE_NUMBER_RE, _TRADE_NUMBER_BY_TXN, _trade_limit_counts,
    _season_is_over, _check_trade_deadline, _check_sign_and_trade_timing, _check_traded_holds,
    _check_trade_limit, _apron1_trigger_incoming, _validate_trade, _validate_pick, _trade_fact_sheet,
    TradeFitIn, _trade_fit,
)
from .txn.two_way import _apply_convert_twoway, _check_conversion_length, _validate_convert_twoway  # noqa: F401

router = APIRouter()
logger = logging.getLogger(__name__)


# Pre-simulator name, kept so existing callers/tests importing it still work.
TradeValidationResult = TransactionValidationResult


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
    entry to whoever is actually executing it — for TRC that's the
    committee member who clicked Finalize, not whoever originally proposed the trade. Trade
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
        notify_waived(stored_details["player"], team, txn["created_at"])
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


@router.post("/api/validate/trade")
def validate_trade(body: TradeValidateInput):
    ctx = _validation_ctx()
    _require_trade_validatable(body, ctx)
    return _validation_result(_validate_trade(body, ctx), _trade_fact_sheet(body, ctx))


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
        notify_waived(player, applied_team, txn["created_at"])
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


# Tests stub data by assigning here (`tx.load_player_bios = ...`). Each file in
# routers/txn/ holds its own reference to that name, so on a plain module the
# stub would miss them, and a test that believed it was isolated would read, or
# write, the live data. So an assignment to this module reaches every txn module
# that has the name too. Nothing in the running server assigns here.
_TXN_MODULES = (caps, draft_signing, extensions, free_agents, ledger, models, offer_sheets,
                options, picks, releases, rules, signing, stash, tenure, trades, two_way)


class _ForwardingModule(ModuleType):
    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        for mod in _TXN_MODULES:
            if name in vars(mod):
                setattr(mod, name, value)


sys.modules[__name__].__class__ = _ForwardingModule
