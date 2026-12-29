"""Trades: applying one, its freezes, limits and salary matching, and what it costs
each team (Article IV). Pick ownership and terms are in picks.py."""
import json
import logging
import re
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from fastapi import HTTPException
from pydantic import BaseModel

from .. import season_calendar
from ..constants import (
    CAP_LEVELS_FILE, DATA_DIR, DERIVED_DIR, PICKS_FILE, ROSTER_CHARGE_MIN, ROSTER_MAX, ROSTER_MIN,
    ROSTER_OFFSEASON_MAX, TEAM_STATE_FILE, TRADE_EXCEPTIONS_FILE, TRADE_LIMIT, TRADE_LIMIT_FROM,
    TRADING_BLOCK_FILE, TRANSACTIONS_FILE, VALID_TEAMS, _picks_lock, _state_lock, _trade_exc_lock,
)
from ..league_time import league_today_str
from ..players import (
    _build_team_map, _display_name, _scrub_trading_block, load_player_bios, save_player_bios,
)
from ..roster_picks import (
    DEFAULT_SEASON_STATE, _maybe_set_hard_cap, get_season_state, load_picks, load_team_state,
    load_trade_exceptions, save_picks, save_picks_or_undo, save_team_state, save_trade_exceptions,
)
from ..storage import (
    _atomic_write, _league_rollovers, _parse_dollar, _season_for_date, _season_shift, _season_start,
    log_write, read_csv, write_csv,
)
from .caps import (
    _apron_salary_now, _check_exception_absorption, _check_tpe_absorption, _compute_team_salary,
    _compute_team_salary_ex_holds, _count_standard_roster, _trade_draft_holds,
)
from .ledger import _load_transactions
from .models import CheckResult, PickDetails, TradeIn
from .picks import (
    _check_pick_advance_limit, _check_pick_swaps, _check_pick_terms, _check_stepien_rule,
    _clear_structure_labels, _handle_pick_retrade, _ladder_keeper,
    _load_conveyance_store_for_shadow_check, _normalize_pick_bands, _register_pick_swap,
    _register_trade_ladder, _register_trade_protection, _register_trade_swap, _shared_claim, _swap_assets,
    _trade_ladder_protection, _trade_leg_ownership_problems, _trade_teams, _unrecorded_pick_problems,
)
from .releases import _trade_release_checks, _valid_trade_releases
from .rules import (
    _FA_HOLD_TYPES, _add_months, _cap_room_absorbed, _check_contract_raises, _empty_roster_charge,
    _exception_absorption_split, _hard_cap_check, _is_exempt_minimum_contract, _is_standard_roster_slot,
    _real_empty_roster_charge, _rookie_min_salary, _salary_match_amount, _salary_match_limit,
    _tpe_bankable, _trade_flows, _universal_hard_cap_check,
)
from .signing import _validate_sign
from .tenure import _player_acquisition_index

# Same logger name as before the move, so log filters keep matching.
logger = logging.getLogger("routers.transactions")


# The Finals winner, for whether a season is over (`_season_is_over`).
BRACKETS_FILE = DERIVED_DIR / "standings" / "playoff-brackets.csv"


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
    _scrub_trading_block(trade_removals, bios, pick_teams=sorted({
        x.from_team for x in details.transfers for a in x.assets if a.type == "pick"}))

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


def _validate_pick(details: PickDetails, ctx: dict) -> list[CheckResult]:
    # A draft pick conveys draft rights only — no contract, no salary ($0 cap
    # impact), and the player lands as "draft-rights" rather than a standard
    # roster player. Cap and roster-size checks belong to the later `sign_pick`
    # step, not here. `details.contract` is None for picks (see PickDetails).
    return []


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
