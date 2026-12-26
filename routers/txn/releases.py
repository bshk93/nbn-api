"""Releases, stretches, dead cap, releases made to fit a trade or signing, and
voided contracts (§ 5.1, § 5.2)."""
import json
import logging
import re
from typing import Optional

from fastapi import HTTPException

from .. import season_calendar
from ..constants import (
    DATA_DIR, ROSTER_CHARGE_MIN, ROSTER_MAX, ROSTER_MIN, ROSTER_OFFSEASON_MAX, _deadcap_lock,
)
from ..discord_notify import _player_name
from ..league_time import league_today_str
from ..players import (
    _build_team_map, _display_name, _scrub_trading_block, load_player_bios, save_player_bios,
)
from ..storage import _parse_dollar, _season_for_date, log_write, read_csv, write_csv
from .caps import _count_standard_roster, _standard_count_after_departure
from .models import CheckResult, ReleaseDetails, VoidPlayerDetails
from .rules import (
    _dead_cap_from_schedule, _is_standard_roster_slot, _release_contract_years, _retained_history,
    _rookie_min_salary, _season_after,
)

# Same logger name as before the move, so log filters keep matching.
logger = logging.getLogger("routers.transactions")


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


# Bio fields a renounce trims, and therefore exactly what a rescind restores.
_RENOUNCE_SNAPSHOT_FIELDS = (
    "salaries", "guaranteed", "guarantee_dates", "guarantee_schedule", "cap_holds", "type",
    "stash",
)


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
    from ..free_agency import reopen_after_void  # free_agency imports this module
    contracts = (load_player_bios().get(slug) or {}).get("contracts") or []
    if contracts:
        try:
            reopen_after_void(slug, contracts[-1].get("txn_id"), info)
        except Exception:
            # The void is already on the ledger; a failed reopen leaves the
            # head's manual one, which is what existed before.
            logger.exception("FA reopen after void failed for %s", slug)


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
