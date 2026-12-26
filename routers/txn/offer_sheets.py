"""RFA offer sheets and the match decision (§ 3.15)."""
from typing import Optional

from fastapi import HTTPException

from ..constants import VALID_TEAMS
from ..players import _build_team_map, load_player_bios, save_player_bios
from ..storage import _current_league_year, _season_for_date, log_write
from .caps import _check_signing_method_funding, _count_standard_roster, _open_offer_sheets, _signing_books
from .ledger import _load_transactions
from .models import CheckResult, ContractIn, OfferSheetDecisionDetails, OfferSheetDetails, SignDetails
from .releases import _signing_release_checks
from .rules import (
    _FA_HOLD_TYPES, _check_bae_eligibility, _check_contract_raises, _check_declared_experience,
    _check_max_salary, _check_signing_method_declared, _check_trailing_hold, _hard_cap_check,
    _released_counts, _rfa_eligibility, _roster_size_check, _universal_hard_cap_check,
)
from .signing import _apply_sign, _check_minimum_salary, _signing_length_check
from .tenure import _BIRD_TIER_RANK, _bird_tenure, _check_bird_rights_declaration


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
