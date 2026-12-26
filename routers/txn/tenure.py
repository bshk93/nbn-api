"""Bird rights: who had a player when, the tier that earns, and the hold it prices
(§ 3.8, § 3.10)."""
import re
from datetime import datetime
from typing import Optional

from fastapi import HTTPException

from ..constants import TRANSACTIONS_FILE
from ..storage import _parse_dollar, _season_shift, _season_start
from .ledger import _load_transactions
from .models import CheckResult
from .rules import (
    _OFFSEASON_START, _compute_fa_hold_amount, _max_salary, _minimum_contract_hold,
    _offer_sheet_outcome_team, _rookie_min_salary, _season_start_of, _signing_season_of,
)

_BIRD_LEDGER_CACHE: dict = {"key": None, "index": {}}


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
