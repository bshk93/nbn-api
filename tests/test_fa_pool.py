"""Regression tests for the server-side FA pool derivation —
routers.free_agency._fa_pool (PDC free-agency spec § 7.1, Phase 1).

Pins behavioural parity with the page-JS rule it replaces
(free-agency/index.html): one FA class per player (earliest actionable
cap_holds year with a matching salaries entry), renounced/unsigned bucketing,
and the § 3.9 QO amount formula for RFAs.

    venv/bin/python -m tests.test_fa_pool
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests import _yos  # noqa: E402
_yos.pin()
from routers.free_agency import _fa_pool  # noqa: E402

FAILS = []

CAP_LEVELS = {
    "26-27": {"cap": 164961000, "min_salary_scale": {"0": 1357763, "1": 2200000, "2": 2500000}},
}


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def main():
    print("Basic UFA/RFA/option bucketing")
    bios = {
        "ufa-guy": {
            "type": "player", "draft_round": 1,
            "cap_holds": {"26-27": "UFA"}, "salaries": {"26-27": "$18,000,000"},
        },
        "rfa-2nd-round": {
            "type": "player", "draft_round": 2, "draft_year": 2024, "qualifying_offers": {"26-27": {"status": "extended"}},
            # 26-27 is the hold; the QO prices off 25-26, the year actually played.
            "cap_holds": {"26-27": "RFA"},
            "salaries": {"25-26": "$2,000,000", "26-27": "$2,400,000"},
        },
        "rfa-hold-above-salary": {
            "qualifying_offers": {"26-27": {"status": "extended"}},
            # Hardy's shape: a hold three times the last salary. The QO must
            # come from the $1.6M salary, not the $4.8M hold.
            "type": "player", "draft_round": 2, "draft_year": 2024,
            "cap_holds": {"26-27": "RFA"},
            "salaries": {"25-26": "$1,600,000", "26-27": "$4,800,000"},
        },
        "rfa-1st-round": {
            # Jaden Hardy's shape: finishing a 2022 rookie deal at pick 21.
            "type": "player", "draft_round": 1, "draft_year": 2022, "draft_pick": 21,
            "qualifying_offers": {"26-27": {"status": "extended"}},
            "cap_holds": {"26-27": "RFA"},
            "salaries": {"25-26": "$4,101,338", "26-27": "$12,304,014"},
        },
        "rfa-lapsed": {
            # Tagged RFA, but nobody extended a QO by July 1.
            "type": "player", "draft_round": 2, "draft_year": 2024,
            "cap_holds": {"26-27": "RFA"},
            "salaries": {"25-26": "$2,000,000", "26-27": "$2,400,000"},
        },
        "team-opt-guy": {
            "type": "player",
            "cap_holds": {"26-27": "TEAM_OPT"}, "salaries": {"26-27": "$4,000,000"},
        },
        "non-gtd-then-ufa": {
            # NON_GTD year should be skipped in favor of the next actionable year.
            "type": "player",
            "cap_holds": {"26-27": "NON_GTD", "27-28": "UFA"},
            "salaries": {"26-27": "$1,000,000", "27-28": "$3,000,000"},
        },
        "no-salary-for-hold": {
            # Hold exists but no matching salaries entry -> not actionable, no fallback -> excluded.
            "type": "player", "cap_holds": {"26-27": "UFA"}, "salaries": {},
        },
        "renounced-guy": {
            "type": "", "cap_holds": {}, "salaries": {"25-26": "$8,000,000"},
        },
        "unsigned-guy": {
            "type": "", "cap_holds": {}, "salaries": {},
        },
        "no-type-key-guy": {
            # A bio created without a `type` key at all is unset too, not
            # excluded (Oscar Tshiebwe and 89 others went missing this way).
            "name": "GUY, NO-TYPE",
        },
        "still-rostered-no-hold": {
            # On a roster, no cap hold at all -> not a free agent, excluded entirely.
            "type": "player", "cap_holds": {}, "salaries": {"26-27": "$5,000,000"},
        },
        "retired-guy": {
            "type": "", "cap_holds": {}, "salaries": {}, "retired": True,
        },
    }
    team_map = {"still-rostered-no-hold": "PHX"}

    pool = _fa_pool(bios, team_map, "26-27", CAP_LEVELS)

    check("ufa-guy: class_year 26-27, hold_type UFA, not rfa",
          pool["ufa-guy"]["class_year"] == "26-27"
          and pool["ufa-guy"]["hold_type"] == "UFA"
          and pool["ufa-guy"]["rfa"] is False
          and pool["ufa-guy"]["qo_amount"] is None)

    check("rfa-2nd-round: rfa true, qo = greater of min scale / 125% prior",
          pool["rfa-2nd-round"]["rfa"] is True
          and pool["rfa-2nd-round"]["qo_amount"] == 2500000)  # 125% of 2,000,000

    check("rfa-2nd-round: hold_amount is the hold, prior_salary the year before",
          pool["rfa-2nd-round"]["hold_amount"] == 2400000
          and pool["rfa-2nd-round"]["prior_salary"] == 2000000)

    check("rfa-hold-above-salary: QO prices off the salary, not the hold",
          pool["rfa-hold-above-salary"]["qo_amount"] == 2500000)  # min 2.5M > 125% of 1.6M

    check("rfa-1st-round: rookie-scale QO, 4th-year salary + the slot's raise",
          pool["rfa-1st-round"]["rfa"] is True
          and pool["rfa-1st-round"]["qo_amount"] == round(4_101_338 * 1.441))

    check("rfa-lapsed: an RFA tag with no QO by the deadline is not an RFA",
          pool["rfa-lapsed"]["rfa"] is False
          and pool["rfa-lapsed"]["qo_amount"] is None
          and pool["rfa-lapsed"]["qo_status"] is None)

    check("team-opt-guy: hold_type TEAM_OPT, not rfa",
          pool["team-opt-guy"]["hold_type"] == "TEAM_OPT"
          and pool["team-opt-guy"]["rfa"] is False)

    check("non-gtd-then-ufa: skips NON_GTD year, lands on 27-28 UFA",
          pool["non-gtd-then-ufa"]["class_year"] == "27-28"
          and pool["non-gtd-then-ufa"]["hold_type"] == "UFA"
          and pool["non-gtd-then-ufa"]["hold_amount"] == 3000000
          and pool["non-gtd-then-ufa"]["prior_salary"] == 1000000)

    check("no-salary-for-hold: excluded (hold with no priced salary, not renounced/unsigned)",
          "no-salary-for-hold" not in pool)

    check("renounced-guy: bucketed RENOUNCED with latest known salary",
          pool["renounced-guy"]["hold_type"] == "RENOUNCED"
          and pool["renounced-guy"]["prior_salary"] == 8000000
          and pool["renounced-guy"]["rfa"] is False)

    check("unsigned-guy: bucketed UNSIGNED with zero prior salary",
          pool["unsigned-guy"]["hold_type"] == "UNSIGNED"
          and pool["unsigned-guy"]["prior_salary"] == 0)
    check("no-type-key-guy: a bio with no `type` key is bucketed UNSIGNED too",
          pool.get("no-type-key-guy", {}).get("hold_type") == "UNSIGNED")

    check("still-rostered-no-hold: excluded (on a roster, no actionable hold)",
          "still-rostered-no-hold" not in pool)

    check("retired-guy: excluded",
          "retired-guy" not in pool)

    check("renounced/unsigned bucket into the earliest real FA class year seen",
          pool["renounced-guy"]["class_year"] == "26-27"
          and pool["unsigned-guy"]["class_year"] == "26-27")

    # The pool spans future league years by design — /free-agency's year chips
    # are built from it — so it answers "who has a hold on file", never "who can
    # be signed today". `current` is that second question, stamped once here so
    # no picker or menu re-derives it (§ 4.1).
    print("\n`current`: who has actually reached free agency")
    for slug, entry in pool.items():
        expect = entry["hold_type"] in ("RENOUNCED", "UNSIGNED") or entry["class_year"] <= "26-27"
        if entry["current"] is not expect:
            check(f"{slug}: current flag matches class year", False)
    check("every entry carries the flag", all("current" in e for e in pool.values()))
    check("a hold landing in a later league year is not current",
          all(e["current"] is False for e in pool.values()
              if e["class_year"] > "26-27" and e["hold_type"] not in ("RENOUNCED", "UNSIGNED")))
    check("renounced is current — no cap hold at all, signable now",
          pool["renounced-guy"]["current"] is True)
    check("unsigned likewise", pool["unsigned-guy"]["current"] is True)

    # Renounced/unsigned are filed under the pool's earliest class year, which is
    # a bucket rather than a date they are waiting on. If every real hold landed
    # in a future year, a class-year test alone would call them "not yet free
    # agents" — which inverts the truth for the one group that has no hold.
    future_only = {
        "future-hold": {"type": "player", "cap_holds": {"29-30": "UFA"},
                        "salaries": {"29-30": "$5,000,000"}},
        "renounced-now": {"type": "", "cap_holds": {}, "salaries": {"25-26": "$2,000,000"}},
    }
    pool3 = _fa_pool(future_only, {}, "26-27", CAP_LEVELS)
    check("a renounced player stays current even when bucketed to a future year",
          pool3["renounced-now"]["class_year"] == "29-30"
          and pool3["renounced-now"]["current"] is True)
    check("…while the future hold beside him is not",
          pool3["future-hold"]["current"] is False)

    print("\nFallback bucket year when no actionable holds exist at all")
    only_renounced = {
        "solo-renounced": {"type": "", "cap_holds": {}, "salaries": {"25-26": "$1,000,000"}},
    }
    pool2 = _fa_pool(only_renounced, {}, "26-27", CAP_LEVELS)
    check("falls back to the passed-in season", pool2["solo-renounced"]["class_year"] == "26-27")

    print("\nExperience, minimum and maximum for the season he signs into")
    levels = {"26-27": {"cap": 100_000_000, "min_salary_scale": {"0": 1_000_000, "7": 3_000_000, "10+": 4_000_000}},
              "27-28": {"cap": 0, "min_salary_scale": {"0": 1_100_000, "7": 3_300_000, "10+": 4_400_000}}}
    exp_bios = {
        "vet-now": {"type": "player", "draft_year": 2010,
                    "cap_holds": {"26-27": "UFA"}, "salaries": {"26-27": "$5,000,000"}},
        "mid-next": {"type": "player", "draft_year": 2020,
                     "cap_holds": {"27-28": "UFA"}, "salaries": {"27-28": "$5,000,000"}},
        "young": {"type": "player", "draft_year": 2025,
                  "cap_holds": {"26-27": "RFA"}, "salaries": {"26-27": "$2,000,000"}},
        "undrafted": {"type": "player",
                      "cap_holds": {"26-27": "UFA"}, "salaries": {"26-27": "$1,000,000"}},
    }
    pe = _fa_pool(exp_bios, {}, "26-27", levels)
    v, m, yg, u = pe["vet-now"], pe["mid-next"], pe["young"], pe["undrafted"]
    check("10+ years: the 10+ minimum and 35% of the cap",
          v["years_exp"] == 16 and v["min_salary"] == 4_000_000 and v["max_salary"] == 35_000_000
          and v["max_cap_season"] is None and v["min_scale_season"] is None)
    check("priced in his class year: 27-28's scale, at 7 years",
          m["years_exp"] == 7 and m["min_salary"] == 3_300_000)
    check("…and 27-28 has no cap yet, so 26-27's stands in and is named",
          m["max_salary"] == 30_000_000 and m["max_cap_season"] == "26-27")
    check("1 year: two-way eligible, 25% max", yg["two_way_eligible"] is True and yg["max_salary"] == 25_000_000)
    check("no draft year: no experience, no figures",
          u["years_exp"] is None and u["min_salary"] is None and u["max_salary"] is None
          and u["two_way_eligible"] is False)

    print("\n" + ("=" * 40))
    if FAILS:
        print(f"FAILURES: {FAILS}")
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
