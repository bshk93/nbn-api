"""Player and team options, guarantee dates, and the team-option sweep (§ 6.1)."""
import json
import secrets
from datetime import datetime, timezone
from typing import Optional

from fastapi import HTTPException

from .. import fo_hooks, inbox, season_calendar
from ..constants import CAP_LEVELS_FILE, DATA_DIR, ROSTER_CHARGE_MIN, ROSTER_MIN, _txn_lock
from ..discord_notify import _player_name, notify_transaction
from ..league_time import LEAGUE_TZ, league_today_str
from ..players import _build_team_map, load_player_bios, save_player_bios
from ..roster_move_notify import announce as announce_roster_move
from ..storage import _current_league_year, _load_json, _parse_dollar, _save_json, _season_start, log_write
from .caps import _standard_count_after_departure
from .ledger import _append_transaction
from .models import CheckResult, GuaranteeDetails, OptionDetails, SignDetails
from .rules import (
    _FA_HOLD_TYPES, _close_end, _compute_fa_hold_amount, _eaps_unset, _max_salary, _option_fa_tag,
    _option_window_check, _rookie_min_salary,
)
from .tenure import _derive_bird_tier, _player_acquisition_index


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


def _validate_guarantee(details: GuaranteeDetails, ctx: dict) -> list[CheckResult]:
    # Nothing to rule on. Guaranteeing a NON_GTD year moves no money: the
    # year's salary already counts against the cap, and only its dead-cap
    # exposure on a release changes. Whether there is such a year to
    # guarantee is a fact, not a rule, and _apply_guarantee refuses (422)
    # when there isn't, so the simulator and the submit path agree.
    return []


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
