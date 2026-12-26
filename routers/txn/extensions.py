"""Extensions, including extend-and-trade limits (§ 6.2)."""
import csv
import json
from datetime import datetime
from typing import Optional

from fastapi import HTTPException

from .. import season_calendar
from ..constants import CAP_LEVELS_FILE, DERIVED_DIR, VALID_TEAMS
from ..league_time import league_today_str
from ..players import _build_team_map, _display_name, load_player_bios, save_player_bios
from ..storage import _parse_dollar, _season_for_date, _season_shift, _season_start, log_write
from .caps import _compute_team_salary_ex_holds
from .models import CheckResult, ExtensionDetails
from .options import _declined_rookie_option
from .rules import (
    _FA_HOLD_TYPES, _add_months, _check_contract_raises, _check_trailing_hold, _extension_contract_years,
    _extension_eligibility_check, _extension_in_final_year, _extension_is_rookie_scale,
    _extension_year1_ceiling, _final_guaranteed_year, _finishes_rookie_scale, _max_salary_pct,
    _qo_years_exp, _retained_history, _season_start_of, _signing_season_of, _trade_flows,
)
from .signing import _check_minimum_salary
from .tenure import (
    _autofill_fa_hold_amounts, _bird_tenure, _contract_start, _player_acquisition_index, _preview_fa_hold,
)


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
