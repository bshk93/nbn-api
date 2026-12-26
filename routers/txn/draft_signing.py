"""Signing a drafted player: rookie scale, the second-round shape, the deadline
(Article VII)."""
import json
from typing import Optional

from fastapi import HTTPException

from .. import years_of_service
from ..constants import CAP_LEVELS_FILE, DATA_DIR
from ..players import _build_team_map, load_player_bios, save_player_bios
from ..storage import (
    _current_league_year, _parse_dollar, _season_for_date, _season_shift, _season_start, log_write,
    read_csv, write_csv,
)
from .caps import _count_standard_roster, _count_two_way_roster, _rookie_scale_contract, _signing_books
from .models import CheckResult, ContractIn, SignPickDetails
from .rules import (
    _FA_HOLD_TYPES, _check_contract_raises, _check_rookie_scale_terms, _check_second_round_scale_terms,
    _check_two_way_terms, _contract_years_exp, _hard_cap_check, _min_salary_floor, _min_salary_scale_tier,
    _min_scale_for_season, _minimum_year_ceiling, _retained_history, _roster_size_check,
    _second_round_scale_contract, _two_way_slot_check, _universal_hard_cap_check,
)
from .tenure import _autofill_fa_hold_amounts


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
