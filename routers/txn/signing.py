"""Free-agent signings: who can be signed, minimums and their proration, and the
signing checks (Article III)."""
import json
from typing import Optional

from fastapi import HTTPException

from .. import prospects, season_calendar
from ..constants import CAP_LEVELS_FILE, DATA_DIR, TRANSACTIONS_FILE, VALID_TEAMS, _state_lock
from ..players import (
    _build_team_map, _display_name, _scrub_trading_block, load_player_bios, save_player_bios,
)
from ..roster_picks import (
    DEFAULT_SEASON_STATE, _maybe_set_hard_cap, get_season_state, load_team_state, save_team_state,
)
from ..storage import (
    _league_rollovers, _parse_dollar, _season_for_date, _season_shift, _season_start, _season_start_date,
    log_write, read_csv, write_csv,
)
from .caps import (
    _buyout_salary_above_ntmle, _check_signing_method_funding, _count_standard_roster,
    _count_two_way_roster, _signing_books,
)
from .ledger import _load_transactions
from .models import CheckResult, SignDetails, SigningBooks
from .options import _check_declined_rookie_option
from .releases import _signing_release_checks
from .rules import (
    _FA_HOLD_TYPES, _check_bae_eligibility, _check_contract_raises, _check_declared_experience,
    _check_early_bird_length, _check_early_bird_year1, _check_exception_length, _check_max_salary,
    _check_non_bird_year1, _check_signing_method_declared, _check_trailing_hold, _check_two_way_terms,
    _contract_years_exp, _hard_cap_check, _min_salary_floor, _min_salary_for, _min_scale_for_season,
    _mle_zone_from_salary, _one_year_min_cap_hit, _prorate, _released_counts, _resolve_mle_bucket,
    _retained_history, _rfa_eligibility, _roster_size_check, _two_way_slot_check,
    _universal_hard_cap_check,
)
from .tenure import _autofill_fa_hold_amounts, _check_bird_rights_declaration, _preview_fa_hold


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

    # A prospect whose draft is still to come joins through the draft, not a
    # signing (routers/prospects.py). Not on a roster, so the team map is moot.
    bio = bios.get(details.player) or {}
    if prospects.is_prospect(details.player, bio, {}, ctx.get("txn_date")):
        checks.append(CheckResult(
            check="not_a_draft_prospect", passed=False, level="error",
            message=f"{details.player} is in the {bio.get('draft_year')} draft class and hasn't been "
                    "drafted yet. He can join a team through the draft, or sign as a free agent "
                    "if he goes undrafted.",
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
