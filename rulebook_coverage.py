"""Which rulebook sections the transaction validators actually enforce.

The rulebook (`nbn-today/rulebook/index.html`) badges each section 🔒
system-enforced or 👁 manual review. Those badges were curated by hand against
code that moves underneath them, and they went stale repeatedly — § 7.2 read
👁-only for two and a half weeks after Stepien went live, § 3.12's story
changed twice in one day, and by 2026-08-30 ten sections were enforced while
still reading manual-only. This module is the manifest the badges are rendered
from instead, and `nbn-today/build/check_rulebook_badges.py` is what fails when
the page disagrees with it.

The 🔒 half is computed, not declared: `extract()` parses
`routers/transactions.py` and `routers/txn/` with `ast` and finds every `CheckResult(...)` the
`_VALIDATORS` table can reach, so a section is enforced only if real code
emits a check for it. The declared half below is the part that cannot be
computed:

  CHECK_SECTIONS      which § each check id is enforcing. A check's *message*
                      often cites one, but 51 of 134 emit sites cite nothing,
                      and some cite a neighbouring section rather than their
                      own (`raise_limit` says "§ 3.12 minimum scale" while
                      enforcing § 3.9). So the mapping is declared, and
                      `tests/test_rulebook_coverage.py` asserts it names
                      exactly the ids the AST pass finds — a new check cannot
                      be added without declaring what it enforces.

  SECTION_ENFORCED_BY enforcement that is real but emits no check, because the
                      system simply does the thing (§ 5.2 dead cap is computed
                      at release, never validated). Without this the badge
                      would have to lie one way or the other.

  SECTION_REVIEW      why a section still needs a human, i.e. the 👁 badge.
                      "Partially enforced" is a judgement about the gap between
                      a rule and the check covering it; nothing in the code can
                      derive it. A section carrying both badges is the normal
                      case, not a contradiction.

    python3 -m rulebook_coverage            # human-readable table
    python3 -m rulebook_coverage --json     # the manifest
"""
from __future__ import annotations

import ast
import collections
import json
import re
import sys
from pathlib import Path

_ROUTERS = Path(__file__).resolve().parent / "routers"

# Every module that emits a CheckResult. `transactions.py` has the `_VALIDATORS`
# table to walk, and the validators it names are in `txn/`; `waivers.py` carries the one
# § 1.5 claim restriction, and scanning it is what stops that check from being
# invisible here purely because it lives next door.
#
# transactions.py and the routers/txn/ package it was split into are scanned as
# ONE call graph: `_VALIDATORS` in transactions.py reaches a validator in
# txn/trades.py, which reaches the checks it calls in txn/rules.py or txn/picks.py. Scanned file by file, those
# checks would still be found, but no transaction type would reach them.
TRANSACTIONS_PY = _ROUTERS / "transactions.py"
TRANSACTION_GROUP = [TRANSACTIONS_PY, *sorted((_ROUTERS / "txn").glob("*.py"))]
SOURCES = [TRANSACTION_GROUP, _ROUTERS / "waivers.py"]

_SECTION_RE = re.compile(r"§\s*([0-9]+\.[0-9]+[a-z]?)")


# ── Declared: check id → the rulebook sections it enforces ────────────────────
# Ids ending in `{}` are f-string families (`hard_cap_{team}` → `hard_cap_atl`).
CHECK_SECTIONS: dict[str, tuple[str, ...]] = {
    "apron1_contagion_{}":        ("1.4", "4.2", "4.3"),
    "apron2_aggregation_{}":      ("1.4", "4.4"),
    "bird_rights_forfeited":      ("3.8", "3.10"),
    "bird_rights_tenure":         ("3.8",),
    "buyout_signing_{}":          ("1.5",),
    "byc_{}":                     ("4.2",),
    "contract_has_salary_years":  ("3.13",),
    "conversion_length":          ("2.2",),
    "conversion_trade_freeze_{}": ("2.2", "4.5"),
    "declared_experience":        ("3.12",),
    "draft_rights":               ("7.1",),
    "early_bird_length":          ("3.8",),
    "early_bird_year1":           ("3.8",),
    "empty_roster_charge_{}":     ("2.1a",),
    "exception_length_{}":        ("3.3", "3.4", "3.5", "3.6"),
    "extension_cap_position":     ("6.2",),
    "extension_eligibility":      ("6.2",),
    "extension_max_year1":        ("6.2",),
    "extension_max_length":       ("6.2",),
    "extension_no_rookie_option": ("6.2",),
    "extension_min_length":       ("6.2",),
    "extension_not_minimum":      ("3.12", "6.2"),
    "extension_raises":           ("3.9", "6.2"),
    "extension_service":          ("6.2",),
    "extension_start_season":     ("6.2",),
    "extension_team_match":       ("6.2",),
    "extension_trade_freeze_{}":  ("4.5", "6.2"),
    "extension_window":           ("6.3",),
    "extension_kind":             ("6.3",),
    "extension_max_salary":       ("3.11", "6.2"),
    "extension_rfa_hold":         ("3.1",),
    "extension_supersedes_qo":    ("3.1",),
    "fa_signing_trade_freeze_{}": ("4.5",),
    "hard_cap_league_{}":         ("1.3",),
    "hard_cap_{}":                ("1.3", "1.4"),
    "max_salary":                 ("3.11",),
    "min_contract_exempt_{}":     ("3.12", "4.2"),
    "minimum_contract_cap_hit":   ("3.12",),
    "minimum_salary":             ("3.12",),
    "non_bird_year1":             ("3.8",),
    "declined_rookie_option":     ("3.1",),
    # a prospect joins through the draft; signing him early would skip it.
    "not_a_draft_prospect":       ("7.1",),
    "offer_sheet_already_open":   ("3.15",),
    "offer_sheet_decision":       ("3.15",),
    "offer_sheet_own_player":     ("3.15",),
    "offer_sheet_resolvable":     ("3.15",),
    "offer_sheet_rfa":            ("3.15",),
    "option_eligible":            ("6.1",),
    "option_window":              ("6.1",),
    "eaps_assumption":            ("3.10",),
    "option_fa_status":           ("3.1",),
    "pick_advance_limit":         ("7.2",),
    "pick_advance_limit_{}_{}":   ("7.2",),
    "pick_swap":                  ("4.1", "7.2"),
    "pick_protection":            ("4.1", "7.2"),
    "pick_terms":                 ("4.1", "7.2"),
    "trailing_hold":              ("3.10",),
    # cites § 3.12 only to name the minimum-scale exemption; the rule is § 3.9,
    # and § 3.13 is where the 8% Full Bird ceiling lives.
    "raise_limit":                ("3.9", "3.13"),
    "reacquisition_restriction":  ("4.5",),
    # § 3.1's UFA/RFA test and the qualifying offer that decides it.
    "qo_player":                  ("3.1",),
    "qo_rfa_eligible":            ("3.1",),
    "qo_deadline":                ("3.1",),
    "qo_undecided":               ("3.1",),
    "qo_amount":                  ("3.1",),
    "qo_withdrawable":            ("3.1",),
    "qo_withdraw_window":         ("3.1",),
    "qo_acceptable":              ("3.1",),
    "qo_hold_eaps":               ("3.10",),
    "release_eligible":           ("5.1",),
    "trade_release_{}":           ("5.1",),
    "signing_release_{}":         ("2.1", "5.1"),
    "renounce_eligible":          ("3.10",),
    "rescind_cap_restriction":    ("3.10",),
    "rookie_scale":               ("7.1",),
    "rfa_outside_signing":        ("3.15",),
    "roster_minimum":             ("2.1", "2.1a"),
    "roster_size":                ("2.1",),
    "roster_size_{}":             ("2.1",),
    "trade_limit":                ("4.5",),
    "trade_deadline":             ("4.5",),
    "traded_hold":                ("4.5",),
    "trade_limit_{}":             ("4.5",),
    # one check name covers all four absorption routes, so it is the only
    # enforcement § 4.2a and the BAE's trade half have.
    "salary_matching_{}":         ("3.5", "4.1a", "4.2", "4.2a", "4.3"),
    "sat_before_season":          ("3.14",),
    "sat_bird_rights_{}":         ("3.14",),
    "sat_contract_length_{}":     ("3.14",),
    "sat_no_mle_{}":              ("3.14",),
    "sat_receiving_apron_{}":     ("4.3",),
    "sat_tmle_exclusion_{}":      ("3.14",),
    "second_round_scale":         ("7.1",),
    "second_round_shape":         ("7.1",),
    "pick_signing_deadline":      ("7.1",),
    "signing_eligibility":        ("3.1",),
    "signing_method_declared_{}": ("3.1", "3.6"),
    # `_check_exception_absorption` resolves the MLE bucket here, which is what
    # makes NTMLE/TMLE availability at each apron a real check.
    "signing_method_{}":          ("1.2", "1.6", "3.2", "3.3", "3.4", "3.6"),
    "stash_draft_rights":         ("7.1", "7.4"),
    "stash_grounds":              ("7.1", "7.4"),
    "stash_not_in_2k":            ("7.1",),
    "stepien_rule_{}":            ("7.2",),
    "stretch_length":             ("5.1",),
    "void_rights_grounds":        ("7.4",),
    "void_rights_recent_pick":    ("7.4",),
    "void_rights_signed":         ("7.4",),
    "void_rights_window":         ("7.4",),
    "trade_min_legs":             ("4.1",),
    "two_way_consecutive":        ("2.2",),
    "two_way_experience":         ("2.2",),
    "two_way_length":             ("2.2",),
    "two_way_salary":             ("2.2",),
    "two_way_slots":              ("2.2",),
    # routers/waivers.py — § 1.5.2's buyout restriction, extended to claims.
    "waiver_claim_apron_{}":      ("1.5", "5.1"),
}


# ── Declared: enforcement that emits no CheckResult ───────────────────────────
# A section here is 🔒 because the system performs the rule rather than
# validating it — there is nothing for a check to reject.
SECTION_ENFORCED_BY: dict[str, str] = {
    "2.3": "the primary is never entered: it is taken from the 2K scrape, "
           "first automatically and after that only when his team chooses "
           "(`take_2k_position` in `routers/players.py`); a starter out of position is refused "
           "(`_illegal_starters` in `routers/coaching_settings.py`), and one at an exception "
           "secondary not yet OK'd is shown to the streamer (`pending_starts`)",
    "5.2": "dead cap is computed at release by `_dead_cap_from_schedule` / "
           "`_apply_release`, never entered by hand, so there is no submission "
           "to reject",
    "8.1": "a 6MOY vote for a player who started at least half his games with "
           "known starters is refused when the ballot is saved "
           "(`_check_sixth_men` in `routers/misc.py`, from `sixth_man_status` "
           "in `routers/game_starters.py`); it is a ballot, not a transaction, "
           "so it emits no check",
}


# ── Declared: why a section still needs a human (the 👁 badge) ────────────────
SECTION_REVIEW: dict[str, str] = {
    "2.3":  "a secondary outside the pool is saved and flagged, not "
            "refused: the streamer OKs the exception by setting it in 2K",
    "1.2":  "a signing, conversion or offer sheet has to be funded by cap room or "
            "an exception the team has; a figure edited in by hand is not checked",
    "1.3":  "the ceiling is enforced on every write, but the grace period is not "
            "modeled — an over-the-cap team inside it is cleared by hand",
    "1.5":  "only the buyout-signing restriction is checked; the rest of the "
            "standing restrictions are read off the team page",
    "1.6":  "only TMLE availability is checked; the aggregation and cash "
            "restrictions are read by hand",
    "2.2":  "experience is enforced on NBN years, but a player with no draft "
            "year or ledger history is confirmed by hand; the 50-game limit is "
            "counted and flagged, but nothing stops the game being played",
    "3.1":  "eligibility and the declared method are checked, and a Bird "
            "method against ledger tenure, but where the ledger has no answer "
            "the team's declaration stands with a warning; a "
            "qualifying offer's under-4-years test falls back to a human for "
            "an undrafted player, and the NBA's starter criteria are not modeled",
    "3.6":  "availability is checked when the Room Exception is the declared "
            "method; whether the team actually used room to get there is not",
    "3.7":  "no DPE exception type exists in the system at all",
    "3.8":  "a declared tier is checked against tenure derived from the "
            "ledger, but the ledger still has gaps, and where it has no answer "
            "the declaration stands with a warning",
    "3.10": "renounce and rescind are checked; the hold on an unsigned "
            "first-round pick is priced and charged automatically; other hold "
            "amounts are priced from the fact sheet and reviewed",
    "3.11": "the max is checked against the scale, but the 25/30/35% tier a "
            "player qualifies for is not derived from service time",
    "3.12": "the scale is enforced; re-pricing an existing minimum deal when "
            "the scale moves is manual",
    "3.13": "salary years and the raise ceiling are checked; option and "
            "guarantee structure is reviewed",
    "3.14": "the sign-and-trade restrictions and the opening-night cutoff are checked; the trade half "
            "still goes through committee review",
    "3.15": "the offer sheet and the match decision are checked; the funding "
            "the match consumes is not linked back to the holds",
    "4.5":  "the trade limit, the post-signing, conversion and extension trade freezes, and "
            "re-acquisition on a signing are checked; re-acquisition by trade "
            "and the rest of § 4.5 are read by a human",
    "4.6":  "the Touch Rule is not modeled — multi-team trades are reviewed",
    "5.1":  "the apron restriction on a claim is checked, as is a release's own "
            "eligibility and roster-count consequence; the buyout-with-cap-space "
            "payment method has no implementation to check at all, and the "
            "waiver window itself is run by hand",
    "6.1":  "a TEAM_OPT decision is checked for eligibility and roster-count "
            "consequences; a PLAYER_OPT decision is PDC's own judgment call "
            "and has no automated check at all",
    "6.2":  "the eight extension rules are checked, but eligibility rests on an "
            "acquisition record many rostered players are still missing; for "
            "those it runs off the team's own statement of when the deal began",
    "6.3":  "the window is checked; the approval process around it is human",
    "7.1":  "the rookie scale, draft rights and the unsigned-pick hold are checked, "
            "as are a second-rounder's contract shapes; a signing past the deadline is "
            "flagged, not blocked; the rest of the draft format is run by hand",
    "7.3":  "the second-apron pick freeze is not computed",
    "7.4":  "a stash is checked for unsigned rights and a stated reason, and a "
            "void that keeps a new pick's rights for being a recent pick before "
            "opening night; the overseas contract itself and the 30-day window "
            "are tracked by hand",
}


# ── The AST pass ──────────────────────────────────────────────────────────────

def _strings_in(node: ast.AST) -> str:
    """Every string constant under `node`, joined — enough to read the § out of
    an f-string message without evaluating it."""
    return " ".join(n.value for n in ast.walk(node)
                    if isinstance(n, ast.Constant) and isinstance(n.value, str))


def _family(node: ast.AST | None) -> str | None:
    """A check id as written: a plain literal, or an f-string with each
    interpolation collapsed to `{}` (`f"hard_cap_{team}"` → `hard_cap_{}`)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(p.value if isinstance(p, ast.Constant) else "{}"
                       for p in node.values)
    return None


def _splatted_check(call: ast.Call) -> set[str]:
    """`CheckResult(**{**r.model_dump(), "check": "extension_raises"})` — the id
    is a literal inside the splatted dict."""
    out = set()
    for kw in call.keywords:
        if kw.arg is not None:
            continue
        for node in ast.walk(kw.value):
            if not isinstance(node, ast.Dict):
                continue
            for k, v in zip(node.keys, node.values):
                if isinstance(k, ast.Constant) and k.value == "check" and _family(v):
                    out.add(_family(v))
    return out


def extract(sources: list[Path] | None = None) -> dict:
    """Every check id these modules emit, which sections their messages cite,
    and which transaction types can reach each one through `_VALIDATORS`."""
    cited: dict[str, set[str]] = collections.defaultdict(set)   # id -> sections
    origin: dict[str, set[str]] = collections.defaultdict(set)  # id -> module
    by_type: dict[str, set[str]] = collections.defaultdict(set)
    unresolved: list[str] = []
    validators: dict[str, str] = {}

    for source in (sources if sources is not None else SOURCES):
        _scan(source, cited, origin, by_type, validators, unresolved)

    return {
        "checks": {cid: sorted(cited[cid]) for cid in sorted(cited)},
        "sources": {cid: sorted(origin[cid]) for cid in sorted(origin)},
        "validators": validators,
        "by_type": {t: sorted(ids) for t, ids in sorted(by_type.items())},
        "unresolved": unresolved,
    }


def _scan(source, cited, origin, by_type, validators, unresolved) -> None:
    """`source` is one file, or a list of files scanned as one call graph."""
    group = source if isinstance(source, (list, tuple)) else [source]
    emits: dict[str, set[str]] = collections.defaultdict(set)   # func -> ids
    calls: dict[str, set[str]] = collections.defaultdict(set)   # func -> callees
    trees = []
    for path in group:
        trees.append(ast.parse(path.read_text()))
        _scan_file(path, trees[-1], emits, calls, cited, origin, unresolved)
    _reach(trees, emits, calls, by_type, validators)


def _scan_file(source, tree, emits, calls, cited, origin, unresolved) -> None:
    module = str(source.relative_to(_ROUTERS.parent))
    for fn in [n for n in ast.walk(tree)
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
        # `check=check_name` where check_name was assigned a literal (or one
        # branch of a conditional) earlier in this same function.
        env: dict[str, set[str]] = collections.defaultdict(set)
        for node in ast.walk(fn):
            if not isinstance(node, ast.Assign):
                continue
            values = ([node.value.body, node.value.orelse]
                      if isinstance(node.value, ast.IfExp) else [node.value])
            for target in node.targets:
                if isinstance(target, ast.Name):
                    env[target.id].update(f for f in map(_family, values) if f)

        for node in ast.walk(fn):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
                continue
            if node.func.id != "CheckResult":
                calls[fn.name].add(node.func.id)
                continue
            kwargs = {k.arg: k.value for k in node.keywords if k.arg}
            arg = kwargs.get("check") or (node.args[0] if node.args else None)
            if _family(arg):
                ids = {_family(arg)}
            elif isinstance(arg, ast.Name):
                ids = set(env.get(arg.id, ()))
            else:
                ids = _splatted_check(node)
            if not ids:
                unresolved.append(f"{source.name}:{node.lineno} in {fn.name}()")
                continue
            sections = set(_SECTION_RE.findall(_strings_in(kwargs["message"])
                                               if "message" in kwargs else ""))
            for cid in ids:
                emits[fn.name].add(cid)
                cited[cid] |= sections
                origin[cid].add(module)



def _reach(trees, emits, calls, by_type, validators) -> None:
    for tree in trees:
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == "_VALIDATORS" for t in node.targets):
                for k, v in zip(node.value.keys, node.value.values):
                    validators[k.value] = v.id

    known = set(calls) | set(emits)

    def reachable(name: str, seen: set[str]) -> set[str]:
        if name in seen or name not in known:
            return set()
        seen.add(name)
        found = set(emits.get(name, ()))
        for callee in calls.get(name, ()):
            found |= reachable(callee, seen)
        return found

    for txn_type, fn_name in validators.items():
        by_type[txn_type] |= reachable(fn_name, set())


# ── The manifest ──────────────────────────────────────────────────────────────

def manifest(sources: list[Path] | None = None) -> dict:
    """`{section: {enforced, manual, checks, types, ...}}` — what the rulebook
    badges are rendered from."""
    found = extract(sources)
    sections: dict[str, dict] = {}

    def slot(sec: str) -> dict:
        return sections.setdefault(sec, {
            "enforced": False, "manual": False, "checks": [], "types": [],
        })

    for cid in found["checks"]:
        for sec in CHECK_SECTIONS.get(cid, ()):
            entry = slot(sec)
            entry["enforced"] = True
            entry["checks"].append(cid)
            entry["types"] = sorted(set(entry["types"]) | {
                t for t, ids in found["by_type"].items() if cid in ids})

    for sec, how in SECTION_ENFORCED_BY.items():
        entry = slot(sec)
        entry["enforced"] = True
        entry["enforced_by"] = how

    for sec, why in SECTION_REVIEW.items():
        entry = slot(sec)
        entry["manual"] = True
        entry["review_note"] = why

    for entry in sections.values():
        entry["checks"].sort()

    return {
        "sources": sorted({m for mods in found["sources"].values() for m in mods}),
        "sections": dict(sorted(sections.items(), key=_section_key)),
        "unresolved": found["unresolved"],
        "stub_types": sorted(t for t, ids in found["by_type"].items() if not ids),
    }


def _section_key(item) -> tuple:
    sec = item[0] if isinstance(item, tuple) else item
    major, minor = sec.split(".", 1)
    return int(major), int(re.match(r"\d+", minor).group()), minor


def badges(section: str, man: dict | None = None) -> tuple[bool, bool]:
    """(enforced, manual) for one section — the two badges, and nothing else."""
    entry = (man or manifest())["sections"].get(section, {})
    return bool(entry.get("enforced")), bool(entry.get("manual"))


def _main(argv: list[str]) -> int:
    man = manifest()
    if "--json" in argv:
        print(json.dumps(man, indent=2))
        return 0
    print(f"{'§':7s} {'badge':7s} checks")
    for sec, entry in man["sections"].items():
        badge = ("🔒" if entry["enforced"] else "  ") + ("👁" if entry["manual"] else "")
        detail = ", ".join(entry["checks"]) or entry.get("enforced_by", "—")
        print(f"{sec:7s} {badge:7s} {detail}")
    if man["stub_types"]:
        print("\nvalidators emitting no checks:", ", ".join(man["stub_types"]))
    if man["unresolved"]:
        print("\nUNRESOLVED check ids:", "; ".join(man["unresolved"]))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
