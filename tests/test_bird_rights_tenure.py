"""Regression tests for routers.transactions._bird_tenure and
_check_bird_rights_declaration — the § 3.8 gate that checks a declared Bird
tier against continuous service derived from the transaction ledger.

Written 2026-08-07. Before this, `bird_rights_type` was pure self-declaration
and `signing_method="bird_rights"` bypassed validation entirely:
_check_signing_method_funding returns early for any method outside the
cap-space/MLE family, so Bird was an unchecked path to sign over the cap while
also unlocking § 3.13's 8% raise ceiling instead of 5%.

The tenure model, and why each piece is the way it is:

  * A trade CARRIES the clock rather than resetting it — § 6.2 recognises
    holding "Bird Rights with the team via trade".
  * Re-signing with your own team CONTINUES the clock. § 3.8 is explicitly
    about "a team re-signing their own free agents"; if re-signing reset the
    clock, no player could ever use Bird rights twice.
  * Signing with a DIFFERENT team resets it, as does a release.
  * The draft seeds the timeline, so a drafted-then-traded player resolves to
    whoever holds them now (not their drafting team).
  * A trade with no earlier record on file gives a *lower bound* only
    ("trade_floor"), since the acquiring team inherits unseen accrual.

Only over-declaration errors, and only from a definite basis. That asymmetry
is the safety property: a gap in the backfilled ledger can only make derived
tenure look LONGER (the most recent signing we can see is an older one), so
"declared above derived" can't be manufactured by missing data. Verified
against all 14 real Bird signings in the production ledger: 12 pass, 2 warn,
0 false-positive errors.

    venv/bin/python -m tests.test_bird_rights_tenure
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from routers import transactions as T  # noqa: E402

FAILS = []
SEASON = "26-27"


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def with_events(events, bio=None):
    """Pin the ledger index to a synthetic timeline for one player."""
    st = T.TRANSACTIONS_FILE.stat()
    T._BIRD_LEDGER_CACHE.update({"key": (st.st_mtime, st.st_size), "index": {"p": list(events)}})
    return bio or {}


def tenure(events, team, bio=None, season=SEASON):
    return T._bird_tenure("p", team, season, with_events(events, bio))


def main():
    print("tenure derivation")

    # Straight signing: 23-24 through 25-26 is three prior seasons.
    t = tenure([("2023-08-01", "sign", "BOS")], "BOS")
    check("3 prior seasons after a signing -> QVFA", t["tier"] == "QVFA" and t["seasons"] == 3)
    check("...basis is the ledger", t["basis"] == "ledger")

    check("2 prior seasons -> EQVFA",
          tenure([("2024-08-01", "sign", "BOS")], "BOS")["tier"] == "EQVFA")
    check("1 prior season -> Non-QVFA",
          tenure([("2025-08-01", "sign", "BOS")], "BOS")["tier"] == "Non-QVFA")
    check("signed this league year -> 0 seasons, Non-QVFA",
          tenure([("2026-07-05", "sign", "BOS")], "BOS")["seasons"] == 0)

    # § 6.2: rights travel with the player in a trade.
    t = tenure([("2023-08-01", "sign", "BOS"), ("2025-02-01", "trade", "LAL")], "LAL")
    check("a trade carries the clock to the acquiring team (QVFA)", t["tier"] == "QVFA")
    check("...and the origin team no longer holds the tenure",
          tenure([("2023-08-01", "sign", "BOS"), ("2025-02-01", "trade", "LAL")], "BOS")["tier"] is None)

    # § 3.8: re-signing your own free agent keeps accruing.
    t = tenure([("2023-08-01", "sign", "BOS"), ("2025-07-01", "sign", "BOS")], "BOS")
    check("re-signing with the same team CONTINUES the clock", t["tier"] == "QVFA" and t["seasons"] == 3)

    # Signing elsewhere is the disqualifier the rulebook names.
    t = tenure([("2020-08-01", "sign", "BOS"), ("2025-07-01", "sign", "LAL")], "LAL")
    check("signing with a different team RESETS the clock", t["tier"] == "Non-QVFA" and t["seasons"] == 1)

    t = tenure([("2020-08-01", "sign", "BOS"), ("2025-07-01", "release", "BOS")], "BOS")
    check("a release breaks the chain entirely", t["tier"] is None)

    # Draft seeds the timeline rather than acting as a late fallback.
    bio = {"draft_team": "CHA", "draft_year": 2022}
    t = tenure([("2024-11-03", "trade", "DAL")], "DAL", bio)
    check("drafted-then-traded resolves to the current holder", t["tier"] == "QVFA" and t["basis"] == "draft")
    check("...and not to the drafting team", tenure([("2024-11-03", "trade", "DAL")], "CHA", bio)["tier"] is None)

    # Trade with no origin on file: lower bound only.
    t = tenure([("2024-08-22", "trade", "MIL")], "MIL")
    check("a trade with no earlier record gives a trade_floor basis", t["basis"] == "trade_floor")
    check("...with tenure measured from the trade", t["seasons"] == 2)

    # The league year turns over on July 1, so an acquisition in June belongs
    # to the season that is ending, not the one about to start — which counts
    # that (partial) season toward tenure. Deliberately the generous reading:
    # over-counting inflates derived tenure, and inflation can only make the
    # over-declaration error FIRE LESS, never produce a false positive.
    check("a June acquisition counts the league year that is ending",
          tenure([("2024-06-22", "trade", "MIL")], "MIL")["seasons"] == 3)
    check("...while a July acquisition starts the next one",
          tenure([("2024-07-02", "trade", "MIL")], "MIL")["seasons"] == 2)

    # A signing from the draft to June 30 is for the coming season: the ended
    # one was over before the player joined. Dadiet read as 3 seasons on 2.
    t = tenure([("2024-06-27", "sign", "MIL")], "MIL")
    check("a draft-week signing starts the coming season", t["tier"] == "EQVFA" and t["seasons"] == 2)
    check("...the same for a June 30 free agent",
          tenure([("2024-06-30", "sign", "MIL")], "MIL")["seasons"] == 2)
    check("...but a signing before the season ends still counts it",
          tenure([("2024-05-14", "sign", "MIL")], "MIL")["seasons"] == 3)
    drafted = {"draft_team": "MIL", "draft_year": 2024}
    check("drafted and signed in June agree with drafted alone",
          tenure([("2024-06-27", "sign", "MIL")], "MIL", drafted)["seasons"]
          == tenure([], "MIL", drafted)["seasons"] == 2)
    t = tenure([("2024-06-27", "trade", "LAL")], "LAL", drafted)
    check("a draft-night trade follows the draft", t["seasons"] == 2 and t["basis"] == "draft")
    with_events([("2025-06-30", "sign", "MIL")])
    check("the contract start agrees", T._contract_start("p", "MIL", {})["season"] == "25-26")

    # Draft rights are not a contract, so a stashed pick has no service.
    rights = {"draft_team": "SAS", "draft_year": 2022, "type": "draft-rights"}
    stashed = [("2022-06-21", "trade", "MIL"), ("2022-09-25", "stash", "MIL")]
    t = tenure(stashed, "MIL", rights)
    check("unsigned draft rights build no tenure", t["tier"] == "Non-QVFA" and t["seasons"] == 0)
    check("...held by the team they were traded to", t["terminal_team"] == "MIL")
    check("...the same with no stash on file",
          tenure([], "SAS", rights)["seasons"] == 0)
    with_events(stashed)
    check("...and no contract has started", T._contract_start("p", "MIL", rights)["season"] is None)
    signed = {**rights, "type": "player"}
    t = tenure(stashed + [("2025-07-10", "sign", "MIL")], "MIL", signed)
    check("a stashed pick's clock starts when they sign", t["seasons"] == 1)
    t = tenure(stashed + [("2023-07-10", "sign", "MIL"), ("2025-07-10", "sign", "MIL")], "MIL", signed)
    check("...and a later re-signing continues it", t["seasons"] == 3)

    check("no records at all -> unknown, not Non-QVFA",
          tenure([], "BOS")["tier"] is None)

    # Committee-confirmed 2026-08-07: an extension does NOT reset Bird tenure.
    # The player never reaches free agency, so service accrues uninterrupted.
    #
    # 2026-08-21: "extension" entries were deliberately added to this index
    # (as their own distinct kind) so § 4.5's trade-freeze check could reuse
    # it instead of a second ledger scan — see that function's docstring.
    # This test now pins the real invariant that matters: an "extension"
    # entry is never treated as "sign"/"trade"/"release", so it can sit in
    # the list without resetting or continuing anything. If someone ever
    # folds "extension" into one of those three kinds instead of keeping it
    # separate, every extended player's clock resets and their tier silently
    # downgrades — that's what this still catches. "option" is unrelated to
    # § 4.5 and stays absent from the index entirely, as before.
    orig_load = T._load_transactions
    T._load_transactions = lambda: [
        {"type": "sign",      "date": "2022-08-01", "details": {"player": "p", "team": "BOS"}},
        {"type": "extension", "date": "2025-09-01", "details": {"player": "p", "team": "BOS", "announced_date": "2025-09-01"}},
        {"type": "option",    "date": "2025-10-01", "details": {"player": "p", "team": "BOS"}},
    ]
    try:
        T._BIRD_LEDGER_CACHE.update({"key": None, "index": {}})
        events = T._player_acquisition_index().get("p", [])
        check("an extension entry is carried (for § 4.5), but never as sign/trade/release",
              any(kind == "extension" for _d, kind, _t in events)
              and all(kind != "sign" or _d != "2025-09-01" for _d, kind, _t in events))
        check("...so tenure still runs from the original signing (QVFA)",
              T._bird_tenure("p", "BOS", SEASON, {})["tier"] == "QVFA")
        check("option exercise is still absent from the index entirely",
              all(kind != "option" for _d, kind, _t in events) and len(events) == 2)
    finally:
        T._load_transactions = orig_load
        T._BIRD_LEDGER_CACHE.update({"key": None, "index": {}})

    print("\nbackfilled offer sheets")
    def hist(date, team, text, id_):
        return {"id": id_, "type": "sign", "date": date, "description": text,
                "details": {"player": "p", "team": team, "historical": True}}

    drafted = {"draft_team": "PHX", "draft_year": 2021}
    offer = hist("2025-07-16", "TOR", "Jalen Suggs has signed a $140,000,000 3+1 PO offer sheet with "
                 "the Toronto Raptors. The phoenix suns have 48 hours to match", "o")

    def ledger_tenure(ledger, team):
        T._load_transactions = lambda: ledger
        try:
            T._BIRD_LEDGER_CACHE.update({"key": None, "index": {}})
            return T._bird_tenure("p", team, SEASON, drafted)
        finally:
            T._load_transactions = orig_load
            T._BIRD_LEDGER_CACHE.update({"key": None, "index": {}})

    for text in ("The Phoenix Suns have matched the offer sheet for Jalen Suggs.",
                 "The Phoenix Suns have elected to match the Raptors offer for Jalen Suggs.",
                 "The Phoenix Suns match the offer sheet extended to Jalen Suggs.",
                 offer["description"] + "\n\nThe Phoenix Suns elect to match"):
        match = hist("2025-07-16", "PHX", text, "m")
        for ledger in ([offer, match], [match, offer]):  # same day, either file order
            r = ledger_tenure(ledger, "PHX")
            check(f"a matched sheet leaves the clock running ({text[-32:]!r})",
                  (r["tier"], r["seasons"]) == ("QVFA", 5))
    worded = hist("2025-07-16", "TOR", "Jalen Suggs has signed an offer sheet with the Toronto Raptors. "
                  "The Phoenix Suns have 48 hours to match the offer sheet.", "w")
    check("an offer that says 'to match the offer sheet' isn't read as the match",
          T._matched_historical_offer_ids([worded, match]) == {"w"})
    r = ledger_tenure([offer], "TOR")
    check("an unmatched sheet still moves the player", (r["tier"], r["seasons"]) == ("Non-QVFA", 1))
    later = hist("2025-07-20", "MIA", "Jalen Suggs signs with the Miami Heat. Toronto declined to match", "n")
    check("a later signing that isn't a match drops nothing",
          T._matched_historical_offer_ids([offer, later]) == set())

    print("\ndeclaration checks")
    bios = {"p": {}}

    def decl(events, team, declared, method=None, bio=None):
        with_events(events, bio)
        return T._check_bird_rights_declaration("p", team, declared, SEASON,
                                                {"p": bio or {}}, method=method)

    r = decl([("2025-08-01", "sign", "BOS")], "BOS", "QVFA")
    check("over-declaring QVFA on 1 season errors", r is not None and not r.passed and r.level == "error")

    r = decl([("2023-08-01", "sign", "BOS")], "BOS", "QVFA")
    check("a correct QVFA declaration passes", r is not None and r.passed)

    r = decl([("2023-08-01", "sign", "BOS")], "BOS", "Non-QVFA")
    check("under-declaring is allowed (a team may claim less)", r is not None and r.passed)

    r = decl([], "BOS", "QVFA")
    check("unverifiable tenure warns, never errors", r is not None and not r.passed and r.level == "warning")

    r = decl([("2025-06-01", "trade", "MIL")], "MIL", "QVFA")
    check("over-declaring against a trade FLOOR warns, not errors",
          r is not None and not r.passed and r.level == "warning")

    check("no tier and no Bird funding -> no check at all",
          decl([("2023-08-01", "sign", "BOS")], "BOS", None) is None)

    r = decl([("2023-08-01", "sign", "BOS")], "BOS", None, method="bird_rights")
    check("Bird-funded with no tier still gets checked", r is not None)

    r = decl([("2023-08-01", "sign", "BOS")], "LAL", None, method="bird_rights")
    check("Bird Rights for another team's player errors",
          r is not None and not r.passed and r.level == "error")

    print("\n" + ("=" * 40))
    if FAILS:
        print(f"FAILED: {FAILS}")
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
