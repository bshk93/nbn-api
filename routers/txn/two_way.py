"""Two-way conversions (§ 2.2, § 6.1)."""
import json
from types import SimpleNamespace
from typing import Optional

from fastapi import HTTPException

from ..constants import CAP_LEVELS_FILE, DATA_DIR, _state_lock
from ..players import _build_team_map, load_player_bios, save_player_bios
from ..roster_picks import DEFAULT_SEASON_STATE, _maybe_set_hard_cap, load_team_state, save_team_state
from ..storage import _parse_dollar, _season_for_date, log_write, read_csv, write_csv
from .caps import _check_signing_method_funding, _count_standard_roster, _signing_books
from .models import CheckResult, ConvertTwoWayDetails
from .rules import (
    _check_bae_eligibility, _check_contract_raises, _check_declared_experience, _check_max_salary,
    _check_signing_method_declared, _contract_year_count, _current_two_way_deal, _hard_cap_check,
    _mle_zone_from_salary, _retained_history, _roster_size_check, _universal_hard_cap_check,
)
from .signing import _check_minimum_salary, _proration_record, _signing_length_check
from .tenure import _autofill_fa_hold_amounts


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
