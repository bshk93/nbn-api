"""Fair value — the pieces of the DCF, on synthetic inputs.

Pins: a rebuilt day is priced on its own recorded league, never today's
(rosters, contracts and ratings as they stood; the gate so far cut to the
day; nothing missing is quietly read from the data dir); the floored prior lands the simulator on the floored rating; who counts
as under contract or re-signed in a later season; re-signing is a chance
that rises a little with each OVR point, price and need and falls past the
apron, with no jump, and a kept share stays; the tax share by the chance of
staying under the line;
who walks and who signs them in free agency; the staff playoff edge; ageing;
draft pick odds through the conveyance resolver; the bandwagon and playoff
gate on expected finishes; discounting. Nothing reads the data dir: the
recorded-inputs store is a temporary directory.

    venv/bin/python -m tests.test_fair_value
"""
from __future__ import annotations

import inspect
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from routers import fair_value as fv  # noqa: E402
from routers import playoff_odds as po  # noqa: E402
from stats_build import finances as fin_mod  # noqa: E402

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


print("seasons")
check("next season", fv.season_after("26-27") == "27-28")
check("two back", fv.season_after("26-27", -2) == "24-25")
check("20-21 is index 0", fv.season_index("20-21") == 0 and fv.season_index("26-27") == 6)

print("\nthe roster floor")
priors = {"AAA": 6.0, "BBB": -2.0, "CCC": 1.0}
margin = {"AAA": -100, "BBB": 300}
played = {"AAA": 60, "BBB": 60}
fp = fv.floored_priors(priors, margin, played)
K = po.PRIOR_GAMES
for t in ("AAA", "BBB"):
    rating = (fp[t] * K + margin[t]) / (K + played[t])
    want = fv.PRIOR_FLOOR * priors[t] + (1 - fv.PRIOR_FLOOR) * margin[t] / played[t]
    check(f"{t}: the simulator lands on the floored rating", abs(rating - want) < 1e-9)
check("a team with no games keeps its prior", fp["CCC"] == 1.0)
early = fv.floored_priors({"AAA": 6.0}, {"AAA": 10}, {"AAA": 2})
check("early on, the odds model's own fade is stronger, and stands",
      abs(early["AAA"] - 6.0) < 1e-9)

print("\nwho is on the books")
bio_contract = {"type": "player", "salaries": {"26-27": "$10,000,000", "27-28": "$11,000,000"}}
bio_ending = {"type": "player", "salaries": {"26-27": "$20,000,000", "27-28": "$30,000,000"},
              "cap_holds": {"27-28": "UFA"}}
bio_unsigned = {"type": "player", "salaries": {"25-26": "$5,000,000", "26-27": "$8,000,000"},
                "cap_holds": {"26-27": "UFA"}}
check("a salaried season is a contract year", fv.contract_year(bio_contract, "27-28", "26-27") == "contract")
check("past the deal, no hold: gone", fv.contract_year(bio_contract, "28-29", "26-27") is None)
check("a UFA hold season is not a contract year", fv.contract_year(bio_ending, "27-28") is None)
check("but with the window open, he re-signs", fv.contract_year(bio_ending, "27-28", "26-27") == "resigned")
check("and stays re-signed the season after", fv.contract_year(bio_ending, "28-29", "26-27") == "resigned")
check("at his hold amount", fv.hold_amount(bio_ending, "28-29", "26-27") == 30_000_000)
check("an unsigned free agent now is not assumed back", fv.contract_year(bio_unsigned, "27-28", "26-27") is None)
check("draft rights are never on the books",
      fv.contract_year({"type": "draft-rights", "salaries": {"27-28": "$1"}}, "27-28", "26-27") is None)

print("\nre-signing is a chance, not a switch")
bios = {
    "star": {"type": "player", "dob": "2000-01-01", "salaries": {"26-27": "$40,000,000", "27-28": "$50,000,000"},
             "cap_holds": {"27-28": "UFA"}},
    "role": {"type": "player", "dob": "2000-01-01", "salaries": {"26-27": "$10,000,000", "27-28": "$15,000,000"},
             "cap_holds": {"27-28": "UFA"}},
    "vet": {"type": "player", "dob": "1990-01-01", "salaries": {"26-27": "$10,000,000", "27-28": "$20,000,000"},
            "cap_holds": {"27-28": "UFA"}},
    "kid": {"type": "player", "dob": "2005-01-01", "salaries": {"26-27": "$2,000,000", "27-28": "$2,000,000"}},
}
ovr = {"star": 92.0, "role": 78.0, "vet": 85.0, "kid": 70.0}
R = list(bios)
cap = 170_000_000
bk = fv.books("AAA", "27-28", 1, bios, ovr, contracted=150_000_000, ceiling=210_000_000, kept={},
              cap=cap, roster=R, rep_ovr=76.0)
w = {p["slug"]: p["w"] for p in bk["players"]}
check("a star is nearly always kept", w["star"] > 0.9)
check("a role player on a big hold mostly walks", w["role"] < 0.3)
check("but not never", w["role"] > 0.01)
check("contract players are always on, whole", w["kid"] == 1.0)
check("too old to re-sign", "vet" not in w)
check("re-signing money is each hold times its chance",
      abs(bk["resign_money"] - (50e6 * w["star"] + 15e6 * w["role"])) < 1)
role = next(p for p in bk["players"] if p["slug"] == "role")
check("his spot is his OVR that share of the time, a replacement's the rest",
      abs(role["ovr"] - (w["role"] * role["raw"] + (1 - w["role"]) * 76.0)) < 1e-9)
check("standard roster counts him for his share", abs(bk["standard"] - (1 + w["star"] + w["role"])) < 1e-9)
check("the young player is aged up", next(p for p in bk["players"] if p["slug"] == "kid")["ovr"] > 70.0)
check("the rest of him is in the pool, with his team",
      [(p["slug"], p["from"], round(p["w"], 9)) for p in bk["walked"]][-1] == ("role", "AAA", round(1 - w["role"], 9)))

odds = [fv.resign_odds(o, 20e6, cap) for o in range(74, 92)]
check("every OVR point makes him a little more likely", all(b > a for a, b in zip(odds, odds[1:])))
check("and no point moves it more than 10 points of chance", max(b - a for a, b in zip(odds, odds[1:])) < 0.10)
check("a cheaper hold is likelier kept", fv.resign_odds(80, 8e6, cap) > fv.resign_odds(80, 30e6, cap))
check("a thin team keeps more", fv.resign_odds(80, 20e6, cap, need=3) > fv.resign_odds(80, 20e6, cap, need=-3))
near = [fv.resign_odds(80, 20e6, cap, over=x) for x in (-1e6, 0, 1e6, 2e6)]
check("past the second apron it falls, a little a ¥1M", near[0] == near[1] > near[2] > near[3]
      and near[1] - near[2] < 0.05)
check("the hard cap is a wall: no room, no re-signing", fv.resign_odds(95, 20e6, cap, room=0) == 0.0)
check("half his hold fits, half the chance",
      abs(fv.resign_odds(95, 20e6, cap, room=10e6) - fv.resign_odds(95, 20e6, cap) / 2) < 1e-12)
tight = fv.books("AAA", "27-28", 1, bios, ovr, 200_000_000, 210_000_000, {}, cap=cap, roster=R, rep_ovr=76.0)
check("over the apron, fewer are kept",
      next(p["w"] for p in tight["players"] if p["slug"] == "role") < w["role"])

kept = fv.books("AAA", "27-28", 1, bios, ovr, contracted=200_000_000, ceiling=210_000_000,
                kept={"role": 0.4}, cap=cap, roster=R, rep_ovr=76.0)
check("a share kept last season stays, whatever the payroll",
      next(p["w"] for p in kept["players"] if p["slug"] == "role") == 0.4)
check("and isn't weighed again", "role" not in {p["slug"] for p in kept["walked"]})
check("one signed elsewhere, and not kept, is gone",
      "star" not in {p["slug"] for p in fv.books("AAA", "27-28", 1, bios, ovr, 150_000_000, 210_000_000,
                                                  {}, frozenset({"star"}), cap, roster=R)["players"]})

print("\nstars are soft at the line")
league = [(99.0 - i * 0.5, f"T{i}", 1.0) for i in range(30)]
teams = [f"T{i}" for i in range(30)]
st = fv.star_shares(league, teams)
check("the league still has fifteen", abs(sum(st.values()) - fv.STAR_COUNT) < 1e-9)
check("the best is all star", st["T0"] > 0.99)
check("the 15th and 16th are about half each", 0.3 < st["T14"] < 0.7 and 0.3 < st["T15"] < 0.7)
check("well past the line, none", st["T29"] < 0.01)
drop = fv.star_shares([(o - (1 if t == "T14" else 0), t, w) for o, t, w in league], teams)
check("a point off the 15th costs a fraction of a star, not one", 0 < st["T14"] - drop["T14"] < 0.5)
half = fv.star_shares([(o, t, 0.5 if t == "T0" else 1.0) for o, t, w in league], teams)
check("a share of a player is that share of his stardom", abs(half["T0"] - st["T0"] / 2) < 0.05)

print("\nthe tax share goes by the chance of staying under the line")
check("this season: paid any tax, no share", fv.clean_chance(150e6, 1.0, 200e6, None) == 0.0)
check("this season: paid none, a whole share", fv.clean_chance(210e6, 0.0, 200e6, None) == 1.0)
lo, at, hi = (fv.clean_chance(p, 0.0, 200e6, cap) for p in (190e6, 200e6, 210e6))
check("a later season: right at the line is a coin flip", abs(at - 0.5) < 1e-9)
check("and it slides, not jumps", 0.9 < lo < 1 and 0 < hi < 0.1)
check("¥1M over the line costs a few points of the share, not all of it",
      fv.clean_chance(200e6, 0.0, 200e6, cap) - fv.clean_chance(201e6, 0.0, 200e6, cap) < 0.1)

print("\nreplacement pay")


def bench_pay(pays):
    """replacement()'s salary for three teams whose 6th to 8th men earn `pays` (¥M)."""
    bios, ovr, rosters = {}, {}, {}
    for i in range(3):
        slugs = [f"t{i}p{n}" for n in range(8)]
        rosters[f"T{i}"] = slugs
        for n, s in enumerate(slugs):
            pay = 30 if n < 5 else pays[i * 3 + n - 5]
            bios[s] = {"type": "player", "salaries": {"26-27": f"${int(pay * 1e6):,}"}, "cap_holds": {}}
            ovr[s] = 90.0 - n
    return fv.replacement(list(rosters), bios, ovr, "26-27", rosters)[1]


before, after = bench_pay([2, 3, 6, 7, 8, 9.5, 10, 12, 20]), bench_pay([2, 3, 6, 7, 9.5, 9.5, 10, 12, 20])
check("the middle half's mean", before == 8_100_000)
check("one salary crossing a gap moves it by its share, not by the gap", 0 < after - before <= 300_000)
check("one star's salary on a bench doesn't move it", bench_pay([2, 3, 6, 7, 8, 9.5, 10, 12, 50]) == before)

print("\nfree agency")
cap = 170_000_000
check("a better player asks more", fv.fa_ask(85, cap) > fv.fa_ask(80, cap))
check("an 84 asks about ¥18M", 16e6 < fv.fa_ask(84, cap) < 20e6)
check("never past the max", fv.fa_ask(99, cap) == cap * fv.FA_MAX_SHARE)
exc = {"ntmle_amount": 15e6, "tmle_amount": 6e6}
check("room is the budget", fv.fa_budget(130e6, cap, 210e6, 220e6, exc) == 40e6)
check("a little room still has the MLE", fv.fa_budget(165e6, cap, 210e6, 220e6, exc) == 15e6)
check("over the cap, the MLE", fv.fa_budget(200e6, cap, 210e6, 220e6, exc) == 15e6)
check("over the first apron, the taxpayer MLE", fv.fa_budget(215e6, cap, 210e6, 220e6, exc) == 6e6)
check("over the second, nothing", fv.fa_budget(225e6, cap, 210e6, 220e6, exc) == 0)
pool = [{"slug": "a", "ovr": 88.0, "from": "AAA"}, {"slug": "b", "ovr": 80.0, "from": "BBB"},
        {"slug": "c", "ovr": 70.0, "from": "BBB"}]
got = fv.free_agency(pool, {"AAA": 60e6, "BBB": 25e6, "CCC": 15e6}, {"AAA": 2, "BBB": 2, "CCC": 2},
                     cap, 77, 5e6, {"BBB": 5.0, "CCC": -3.0})
check("nobody signs back with the team that let him walk", not any(p["slug"] == "a" for p in got["AAA"]))
check("the star goes where the money is", [p["slug"] for p in got["BBB"]] == ["a"])
check("taking less than his price", got["BBB"][0]["money"] == 25e6 < fv.fa_ask(88, cap))
half = fv.free_agency([{**pool[0], "w": 0.5}], {"BBB": 25e6}, {"BBB": 2}, cap, 77, 5e6)["BBB"][0]
check("half of him walked: half his salary, half a spot", half["money"] == 12.5e6 and half["salary"] == 25e6)
check("an equal offer goes to the better team, not the alphabet",
      [p["slug"] for p in fv.free_agency(pool[1:2], {"BBB": 0, "CCC": 15e6, "DDD": 15e6},
                                         {"BBB": 1, "CCC": 1, "DDD": 1}, cap, 77, 5e6,
                                         {"CCC": 4.0, "DDD": -4.0})["CCC"]] == ["b"])
check("a replacement-level player is left to the roster fill", not any(p["slug"] == "c" for v in got.values() for p in v))
check("no roster spot, no signing",
      fv.free_agency(pool[1:2], {"AAA": 60e6}, {"AAA": 0}, cap, 77, 5e6) == {"AAA": []})
check("an offer far under his price is turned down",
      fv.free_agency(pool[:1], {"BBB": 10e6}, {"BBB": 1}, cap, 77, 5e6) == {"BBB": []})

print("\nplayoff edge")
members = {
    "owner": {"tenures": [{"team": "AAA", "start": "2020-07-01", "end": None, "position": "owner"}]},
    "coach": {"tenures": [{"team": "AAA", "start": "2020-07-01", "end": "2022-06-30", "position": "coach"},
                          {"team": "BBB", "start": "2022-07-01", "end": None, "position": "owner"}]},
    "rival": {"tenures": [{"team": "CCC", "start": "2020-07-01", "end": None, "position": "gm"}]},
}
check("a staff is everyone on it that day, coach included", fv.staff_on(members, "AAA", "2021-05-01") == ["coach", "owner"])
check("and not after he left", fv.staff_on(members, "AAA", "2023-05-01") == ["owner"])
check("the playoff staff is read in May of the season's second year", fv.playoff_day("21-22") == "2022-05-01")
standings = [{"SEASON": s_, "TEAM": t, "DIFF": "0"} for s_ in ("20-21", "21-22", "22-23") for t in ("AAA", "BBB", "CCC")]
brackets = [{"SEASON": "20-21", "T1": "AAA", "T2": "CCC", "WINNER": "AAA"},
            {"SEASON": "21-22", "T1": "CCC", "T2": "AAA", "WINNER": "AAA"},
            {"SEASON": "22-23", "T1": "AAA", "T2": "CCC", "WINNER": "CCC"}]
rec = fv.playoff_records(members, brackets, standings, "22-23")
check("an even series won is +0.5 to everyone on the staff", rec["owner"] == [0.5, 0.5] and rec["coach"] == [0.5, 0.5])
check("and lost is -0.5", rec["rival"] == [-0.5, -0.5])
check("the season being priced, and later, don't count", len(fv.playoff_records(members, brackets, standings, "21-22")["owner"]) == 1)
check("a record is shrunk", 0 < fv.person_edge(rec["owner"]) < 0.5 and fv.person_edge([]) == 0)
ed = fv.playoff_edges("22-23", "2022-07-15", ["AAA", "BBB", "CCC", "DDD"], members, brackets, standings)
check("the coach's record goes with him to his new team", ed["BBB"]["edge"] == round(fv.person_edge(rec["coach"]), 4))
check("a team's edge is its staff's average", ed["AAA"]["edge"] == ed["BBB"]["edge"] > 0 > ed["CCC"]["edge"])
check("no staff, no edge", ed["DDD"] == {"edge": 0.0, "points": 0.0, "staff": []})
check("points are the edge at PLAYOFF_EDGE_POINTS",
      ed["AAA"]["points"] == round(fv.PLAYOFF_EDGE_POINTS * ed["AAA"]["edge"], 2))
lg = sorted(po.EAST)[:10] + sorted(po.WEST)[:10]
flat = {t: 0.0 for t in lg}
sched = [{"date": "2026-11-01", "home_team": a, "away_team": b} for a in lg for b in lg if a != b and (a in po.EAST) == (b in po.EAST)][:200]
plain = po.simulate([], sched, flat, sims=3000, seed=7)
same = po.simulate([], sched, flat, sims=3000, seed=7, playoff_bonus={})
boosted = po.simulate([], sched, flat, sims=3000, seed=7, playoff_bonus={lg[0]: 3.0})
title = lambda r, t: next(x for x in r["teams"] if x["team"] == t)["title"]
check("no bonus, the same simulation", plain == same)
check("a playoff bonus wins more titles", title(boosted, lg[0]) > title(plain, lg[0]))
check("but not more regular-season games", next(x for x in boosted["teams"] if x["team"] == lg[0])["proj_w"]
      == next(x for x in plain["teams"] if x["team"] == lg[0])["proj_w"])

print("\nageing")
check("young players improve", fv.aged_ovr(70, 21.0, 2) > 70)
check("prime players move under a point", abs(fv.aged_ovr(85, 28.0, 1) - 85) < 1)
check("old players decline", fv.aged_ovr(85, 33.5, 2) < 85)
check("a 21-year-old gains more than a 33-year-old loses in a year",
      fv.aged_ovr(80, 21.0, 1) - 80 > 0 and fv.aged_ovr(80, 33.0, 1) - 80 < 0)
check("unknown age: unchanged", fv.aged_ovr(80, None, 2) == 80)
check("never above 99", fv.aged_ovr(98, 20.0, 2) == 99)

print("\nrevenue on expected inputs")
row = {"playoffs": 1.0, "second_round": 1.0, "conf_finals": 1.0, "finals": 1.0, "title": 1.0}
none = dict.fromkeys(row, 0.0)
check("no playoffs, no playoff gate", fv.playoff_gate(none) == 0)
check("a certain title run pays every round", fv.playoff_gate(row) > fv.playoff_gate({**row, "finals": 0.0, "title": 0.0}))
fp_ = fv.finish_probs({"title": 0.2, "finals": 0.5, "conf_finals": 0.7, "second_round": 0.9})
check("finishes are the gaps between rounds",
      abs(fp_["Champion"] - 0.2) < 1e-9 and abs(fp_["Runner-Up"] - 0.3) < 1e-9
      and abs(fp_["Conf Finals"] - 0.2) < 1e-9 and abs(fp_["Second Round"] - 0.2) < 1e-9)
champ = fv.expected_bandwagon([{"Champion": 1.0}])
check("an actual title is the ledger's full bandwagon", abs(champ - 0.10) < 1e-9)
check("a half chance of a title is half of it", abs(fv.expected_bandwagon([{"Champion": 0.5}]) - 0.05) < 1e-9)
check("an older title fades", fv.expected_bandwagon([{}, {"Champion": 1.0}]) < champ)
check("better form, bigger gate", fv.gate_per_game(0.8, 0, 0.5, 0) > fv.gate_per_game(0.3, 0, 0.5, 0))
check("never past a sellout", fv.gate_per_game(1.0, 2, 2, 1.0) == 19_000 * 120)

print("\ndiscounting")
check("now is worth face value", fv.discount(0) == 1)

# value_parts: fair value line by line, summing to the value.
_yr = {"gate": 100e6, "playoff_gate": 20e6, "concessions": 30e6, "merch": 50e6, "media": 250e6,
       "title_bonus": 5e6, "tax_share": 0, "payroll": 250e6, "tax": 0, "ops": 130e6}


def _years_with(**over):
    y = dict(_yr, **over)
    y["revenue"] = sum(y[k] for k in fv.SALE_REVENUE_PARTS)
    y["profit"] = y["revenue"] + y["tax_share"] - sum(y[k] for k in fv.COST_PARTS)
    return [y] * fv.HORIZON


for _label, _years in (("a profit", _years_with()), ("a loss", _years_with(tax=140e6)),
                       ("a loss past the floor", _years_with(tax=900e6))):
    _parts = fv.value_parts(_years, 470e6, 7.0, 1.08)
    _profit = _years[0]["profit"]
    _trailing = (sum(y["revenue"] for y in _years) + 470e6) / (len(_years) + 1)
    _want = (sum(_profit * fv.discount(k + 0.5) for k in range(len(_years)))
             + fv.fin.sale_price(7.0, 1.08, _trailing, _profit) * fv.discount(fv.HORIZON))
    check(f"value parts sum to the value ({_label})", abs(sum(_parts.values()) - _want) < 1)
check("the tax is a cost", fv.value_parts(_years_with(tax=140e6), 470e6, 7.0, 1.0)["tax"] < 0)
check("a loss past the floor gets some back", fv.value_parts(_years_with(tax=900e6), 470e6, 7.0, 1.0)["loss_floor"] > 0)
check("no floor without a deep loss", fv.value_parts(_years_with(), 470e6, 7.0, 1.0)["loss_floor"] == 0)
check("no titles, no brand part", fv.value_parts(_years_with(), 470e6, 7.0, 1.0)["titles"] == 0)
check("a season out is worth less", abs(fv.discount(1) - 1 / 1.08) < 1e-12)

print("\nthe seed")
check("one seed for the whole season", fv.season_seed("26-27") == fv.season_seed("26-27"))
check("a different seed each season", fv.season_seed("26-27") != fv.season_seed("27-28"))
src = Path(fv.__file__).read_text()
check("compute does not seed off the date", "today.replace" not in src)

print("\nlate box scores land on their own day")
def _row(d, w):
    return {"date": d, "season": "26-27", "teams": {"AAA": {"w": w}, "BBB": {"w": 0}}}
games = [{"date": "2026-10-20"}, {"date": "2026-10-21"}, {"date": "2026-10-21"}]
with mock.patch.object(fv, "read_history", lambda season=None: [_row("2026-10-20", 1), _row("2026-10-21", 1), _row("2026-10-23", 3)]):
    st = fv.stale_days("26-27", "2026-10-23", games)
check("a day short of its own games is redone", "2026-10-21" in st)
check("a missing day is filled", "2026-10-22" in st)
check("a complete day is left alone", "2026-10-20" not in st)
check("today is the hourly run's, not a late day", "2026-10-23" not in st)
with mock.patch.object(fv, "read_history", lambda season=None: []):
    check("no history, nothing to redo", fv.stale_days("26-27", "2026-10-23", games) == [])

print("\nlate injury reports")
_out = lambda d, slug: {"date": d, "slug": slug, "kind": "new", "after": {"status": "Out", "duration": "2-4 weeks"}}
on_time = [_out("2026-10-20", "a")]
def _signed(d):
    return {**_row(d, 0), "injuries": fv.injury_signature(fv.injuries_as_of(d, on_time))}
def _stale(rows, log):
    with mock.patch.object(fv, "read_history", lambda season=None: rows), \
            mock.patch.object(fv.inj, "load_history", lambda: log):
        return fv.stale_days("26-27", "2026-10-23", [])
signed = [_signed(d) for d in ("2026-10-20", "2026-10-21", "2026-10-22")]
check("the list each day was priced on still stands: nothing to redo", _stale(signed, on_time) == [])
check("a late report redoes its own day and those since",
      _stale(signed, on_time + [_out("2026-10-21", "b")]) == ["2026-10-21", "2026-10-22"])
check("today's report redoes no earlier day", _stale(signed, on_time + [_out("2026-10-23", "b")]) == [])
check("a row from before signatures is left alone",
      _stale([_row(r["date"], 0) for r in signed], on_time + [_out("2026-10-21", "b")]) == [])

print("\nhistory since")
with mock.patch.object(fv, "read_history", lambda season=None: [_row("2026-10-20", 1), _row("2026-10-21", 1), _row("2026-10-23", 3)]):
    got = fv.get_fair_value_history(season="26-27", since="2026-10-21")
    check("since keeps that day and later", [d["date"] for d in got["days"]] == ["2026-10-21", "2026-10-23"])
    check("no since is the whole season", len(fv.get_fair_value_history(season="26-27")["days"]) == 3)

print("\nthe price series")
def _priced(d, season, **prices):
    return {"date": d, "season": season, "teams": {t: {"price": p, "w": 0} for t, p in prices.items()}}
with mock.patch.object(fv, "read_history", lambda season=None: [
        _priced("2026-10-20", "26-27", AAA=100.123456, BBB=90), _priced("2027-10-19", "27-28", AAA=110)]):
    got = fv.get_fair_value_series()
check("every season's days, in order", got["days"] == [{"date": "2026-10-20", "season": "26-27"}, {"date": "2027-10-19", "season": "27-28"}])
check("one price per day per team, rounded", got["teams"]["AAA"] == [100.1235, 110])
check("a team missing from a day is null there", got["teams"]["BBB"] == [90, None])
check("shares come along, for the value", got["shares"] == fv.SHARES)
with mock.patch.object(fv, "read_history", lambda season=None: [
        {"date": "2026-10-20", "season": "26-27", "teams": {"AAA": {"price": 100, "market": 104.5, "w": 0}}}]):
    check("the market price, not fair value, when the day has one", fv.get_fair_value_series()["teams"]["AAA"] == [104.5])

print("\ninjuries")
check("a range is its middle", fv.injury_days("6-8 weeks") == 49)
check("day-to-day is short", fv.injury_days("Day-To-Day") == fv.INJURY_DAYS_SHORT)
check("career never ends", fv.injury_days("Career") == float("inf"))
check("unreadable is left out", fv.injury_days("soon") is None)
log = [
    {"date": "2026-10-20", "slug": "a", "kind": "new", "after": {"status": "Out", "duration": "2-4 weeks"}},
    {"date": "2026-10-22", "slug": "a", "kind": "changed", "after": {"status": "Hurt", "duration": "1-2 weeks"}},
    {"date": "2026-10-23", "slug": "a", "kind": "healed", "before": {}},
]
check("the list folds to a day", fv.injuries_as_of("2026-10-21", log)["a"]["status"] == "Out")
check("a change dates the injury from its report", fv.injuries_as_of("2026-10-22", log)["a"]["date"] == "2026-10-22")
check("healed is off the list", fv.injuries_as_of("2026-10-23", log) == {})
sched = [{"date": f"2026-11-{d:02d}", "home_team": "AAA", "away_team": "BBB"} for d in range(1, 11)]
check("a played game is not left", len(fv.unplayed_games(sched, [{"date": "2026-11-01", "home": "BBB", "away": "AAA"}])) == 9)
ovrs = {f"p{i}": 90 - i for i in range(10)}
full = fv._strength(list(ovrs.values()))
out = {"p0": {"status": "Out", "duration": "5 days", "date": "2026-11-01"}}
st, hurt = fv.injured_strength("AAA", ovrs, out, sched)
check("out for half the games costs half his drop",
      abs((full - st) - (full - fv._strength([v for k, v in ovrs.items() if k != "p0"])) * 0.5) < 1e-9)
check("and says how many he misses", hurt[0]["games"] == 5 and hurt[0]["of"] == 10)
hurt_only = {"p0": {"status": "Hurt", "duration": "5 days", "date": "2026-11-01", "ovr_delta": -4}}
check("hurt costs less than out", full - fv.injured_strength("AAA", ovrs, hurt_only, sched)[0] < full - st)
check("a bench player out costs nothing", fv.injured_strength("AAA", ovrs, {"p9": {**out["p0"]}}, sched)[0] == full)
check("a healed-by-now injury costs nothing",
      fv.injured_strength("AAA", ovrs, {"p0": {**out["p0"], "date": "2026-09-01"}}, sched)[0] == full)

print("\nbuzz")
check("an average team settles at no buzz", fv.rating_buzz(0) == 0)
check("a good one above it, inside the band", 0 < fv.rating_buzz(8) <= fin_mod.BUZZ_MAX)
check("the next ten games keep today's buzz", fv.rest_of_season_buzz(0.15, 0, 10) == 0.15)
check("then it runs to the rating's", abs(fv.rest_of_season_buzz(0.15, 0, 70) - 0.15 * 10 / 70) < 1e-12)
check("no games left, today's", fv.rest_of_season_buzz(0.1, 5, 0) == 0.1)

print("\ndraft picks")
check("the top pick is the best", fv.rookie_ovr(1) > fv.rookie_ovr(10) > fv.rookie_ovr(45))
check("a top pick is near 81", abs(fv.rookie_ovr(1) - 80.74) < 1e-9)
check("the 2027 draft follows 26-27", fv.draft_after(2027) == "26-27")
store = {"picks": [
    {"year": 2027, "round": 1, "orig": "AAA", "conveyance": {"type": "settled", "team": "BBB"}},
    {"year": 2027, "round": 1, "orig": "BBB", "conveyance": {"type": "settled", "team": "BBB"}},
    {"year": 2027, "round": 1, "orig": "CCC", "conveyance": {
        "type": "protected", "id": "p", "on": {"year": 2027, "round": 1, "orig": "CCC"},
        "bands": [{"min": 1, "max": 1, "to": "CCC"}, {"min": 2, "max": 6, "to": "AAA"}]}},
]}
orders = [[["CCC", "AAA", "BBB"]] * 3 + [["AAA", "CCC", "BBB"]]]
odds = fv.pick_odds(store, 2027, orders)[0]
check("a traded pick is its owner's", odds["BBB"][(2027, 1, "AAA")] == {2: 0.75, 1: 0.25})
check("a protected pick stays when it lands in the band", odds["CCC"][(2027, 1, "CCC")] == {1: 0.75})
check("and conveys when it doesn't", odds["AAA"][(2027, 1, "CCC")] == {2: 0.25})
check("round two slots follow round one", fv.pick_odds(
    {"picks": [{"year": 2027, "round": 2, "orig": "AAA", "conveyance": {"type": "settled", "team": "AAA"}}]},
    2027, [[["AAA", "BBB", "CCC"]]])[0]["AAA"][(2027, 2, "AAA")] == {4: 1.0})
check("no store, no picks", fv.pick_odds(None, 2027, orders) == [{}])
sim_rows = [{"date": "2026-11-01", "home_pts": 100, "away_pts": 90, "home": "AAA", "away": "BBB"}]
sched_po = [{"date": "2026-11-02", "home_team": a, "away_team": b} for a, b in (("AAA", "BBB"), ("BBB", "CCC"), ("CCC", "AAA"))] * 5
pri = {"AAA": 3.0, "BBB": -1.0, "CCC": 0.0}
plain = po.simulate(sim_rows, sched_po, pri, sims=200, seed=7)
drafty = po.simulate(sim_rows, sched_po, pri, sims=200, seed=7, draft_samples=50)
check("sampling draft orders leaves the odds alone", plain["teams"] == drafty["teams"])
check("and keeps as many as asked, every team once",
      len(drafty["draft_orders"]) == 50 and all(sorted(o) == ["AAA", "BBB", "CCC"] for o in drafty["draft_orders"]))

print("\nthe lottery")
import random as _random  # noqa: E402
# Two conferences of 15, best first; team names sort worst first by their number.
conf = {c: [f"{c}{i:02d}" for i in range(15)] for c in "EW"}
wins_of = {t: 60 - 3 * int(t[1:]) - (c == "W") for c, ts in conf.items() for t in ts}
worst = lambda t: (wins_of[t], t)
losers = {"E": "E07", "W": "W06"}
order = po.lottery_order(conf, losers, worst, _random.Random(1).random)
lottery = set(order[:16])
check("16 teams in the lottery: ten below the play-in, the 9s and 10s, the 7-v-8 losers",
      lottery == {f"{c}{i:02d}" for c in "EW" for i in range(8, 15)} | {"E07", "W06"})
check("the rest follow worst first", order[16:] == sorted(set(order) - lottery, key=worst))
first = {}
rnd = _random.Random(2).random
for _ in range(20000):
    t = po.lottery_order(conf, losers, worst, rnd)[0]
    first[t] = first.get(t, 0) + 1
check("the three worst have 2 balls in 37, the next seven 3", abs(first.get("W14", 0) / 20000 - 2 / 37) < 0.01
      and abs(first.get("E12", 0) / 20000 - 3 / 37) < 0.01)
check("a 7-v-8 loser has 1", abs(first.get("W06", 0) / 20000 - 1 / 37) < 0.008)

print("\nthe market price")
def days(prices, wl=None, proj=41.0):
    wl = wl or [(0, 0)] * len(prices)
    return [{"season": "26-27", "date": f"2026-11-{i + 1:02d}",
             "teams": {"AAA": {"price": p, "w": w, "l": l, "proj_w": proj}}}
            for i, (p, (w, l)) in enumerate(zip(prices, wl))]
mkt = lambda rows: [r["teams"]["AAA"]["market"] for r in rows]
calm = fv.market_series(days([100.0] * 5))
check("no news, no games: the market sits at fair value", all(m == 100.0 for m in mkt(calm)))
m = mkt(fv.market_series(days([100.0, 110.0] + [110.0] * 40)))
check("news is overdone", m[1] > 110.0)
check("and given back", m[1] > m[10] > m[-1] > 110.0)
check("a quiet day after it moves less than the news day", abs(m[2] / m[1] - 1) < 0.01)
# Ten straight wins for a .500 team: form is +5 wins over expected, the streak is 7 past 3.
hot = fv.market_series(days([100.0] * 11, [(i, 0) for i in range(11)]))
parts = hot[-1]["teams"]["AAA"]["mood_parts"]
check("form counts wins over what was expected", abs(parts["form"] - 0.05) < 1e-9)
check("a long streak is capped", parts["streak"] == fv.STREAK_CAP)
check("the whole mood is capped", hot[-1]["teams"]["AAA"]["mood"] <= fv.MOOD_CAP)
cold = fv.market_series(days([100.0] * 6, [(0, i) for i in range(6)]))
check("a losing streak prices below fair", cold[-1]["teams"]["AAA"]["market"] < 100.0)
check("a three-game streak is nothing yet", cold[3]["teams"]["AAA"]["mood_parts"]["streak"] == 0)
good = fv.market_series(days([100.0] * 11, [(i, 0) for i in range(11)], proj=74.0))
check("winning is less of a surprise for a team expected to",
      good[-1]["teams"]["AAA"]["mood_parts"]["form"] < parts["form"])
lit = fv.market_series(days([100.0] * 2, [(0, 0), (1, 0)]), {"AAA": 0.05})
check("last season's champion starts with its glow", abs(lit[0]["teams"]["AAA"]["mood_parts"]["glow"] - 0.05) < 1e-9)
check("and it fades with games played", lit[1]["teams"]["AAA"]["mood_parts"]["glow"] < 0.05)
br = [{"SEASON": "25-26", "ROUND": "4", "T1": "AAA", "T2": "BBB", "WINNER": "BBB"},
      {"SEASON": "25-26", "ROUND": "3", "T1": "BBB", "T2": "CCC", "WINNER": "BBB"}]
check("the glow goes to last season's finalists",
      fv.title_glow("26-27", br) == {"BBB": fv.GLOW["Champion"], "AAA": fv.GLOW["Runner-Up"]})
check("nothing random: the same history gives the same series",
      mkt(fv.market_series(days([100.0, 101.0, 99.0]))) == mkt(fv.market_series(days([100.0, 101.0, 99.0]))))

print("\nratings on file")
hist = {"a": [{"date": "2026-10-01", "ovr": 80}, {"date": "2026-11-07", "ovr": 84}],
        "c": [{"date": "2026-10-01", "ovr": 75}, {"date": "2026-10-05", "ovr": None}]}
check("the last entry on file, even one dated tomorrow (the 2K sync dates in UTC), with where it came from",
      fv.ovr_refs(hist) == {"a": [1, "2026-11-07", 84.0]})
check("a last entry with no OVR leaves none", "c" not in fv.ovr_refs(hist))
rec = {"ovr": {"a": [1, "2026-11-07", 84.0]}}
fv.resolve_ovr(rec, {"a": hist["a"] + [{"date": "2026-11-21", "ovr": 86}]})
check("a rating added since is a later update, not this day's", rec["ovr"]["a"][2] == 84.0)
rec = {"ovr": {"a": [1, "2026-11-07", 84.0]}}
fv.resolve_ovr(rec, {"a": [hist["a"][0], {"date": "2026-11-07", "ovr": 82}]})
check("an entry fixed in place reaches the day that used it", rec["ovr"]["a"][2] == 82.0)
rec = {"ovr": {"a": [1, "2026-11-07", 84.0]}}
fv.resolve_ovr(rec, {"a": [hist["a"][0], {"date": "2026-11-08", "ovr": 83}]})
check("so does one replaced in place (--replace-last-ovr)", rec["ovr"]["a"][2] == 83.0)
rec = {"ovr": {"a": [1, "2026-11-07", 84.0]}}
fv.resolve_ovr(rec, {"a": [hist["a"][0], {"date": "2026-10-15", "ovr": 81}, hist["a"][1]]})
check("an older entry inserted before it is not mistaken for a fix", rec["ovr"]["a"][2] == 84.0)

print("\nthe inputs a day is priced on")
teams3 = {"AAA": ["a", "b"], "BBB": ["c"]}
full_bios = {s: {"name": s.upper(), "type": "player", "dob": "2000-01-01", "salaries": {"26-27": "$1"},
                 "cap_holds": {}, "pos": ["PG"], "college": "X"} for s in ("a", "b", "c", "z")}
g = fv.gather_inputs(teams3, {"AAA": [], "BBB": [{"SLUG": "d", "26-27": "5"}]}, full_bios, fv.ovr_refs(hist),
                     {"picks": []}, {"26-27": {"cap": 1}}, [{"date": "2026-11-21", "home_team": "AAA",
                                                          "away_team": "BBB", "stream": True}])
check("every part is there", set(fv.INPUT_PARTS) <= set(g))
check("only rostered players' bios, only the fields the model reads",
      set(g["bios"]) == {"a", "b", "c"} and set(g["bios"]["a"]) == set(fv.BIO_FIELDS))
check("ratings are the day's", g["ovr"] == {"a": [1, "2026-11-07", 84.0]})
check("the schedule keeps what the simulator reads", g["schedule"] == [{"date": "2026-11-21", "home_team": "AAA",
                                                                       "away_team": "BBB"}])
check("injuries and staff are not recorded: they are dated", "injuries" not in g and "edges" not in g)

with tempfile.TemporaryDirectory() as tmp, mock.patch.object(fv, "INPUTS_DIR", Path(tmp)):
    fv.record_inputs("26-27", "2026-11-20", g)
    back = fv.recorded_inputs("26-27", "2026-11-20")
    check("a recorded day reads back exactly", {k: back[k] for k in fv.INPUT_PARTS} == g)
    check("and says it was recorded", back.get("recorded") is True)
    fv.record_inputs("26-27", "2026-11-21", g)
    check("an unchanged part is stored once", len(list((Path(tmp) / "objects").iterdir())) == len(fv.INPUT_PARTS))
    traded = {**g, "rosters": {"AAA": ["a"], "BBB": ["c", "b"]}}
    fv.record_inputs("26-27", "2026-11-22", traded)
    check("a changed roster is its own record",
          fv.recorded_inputs("26-27", "2026-11-22")["rosters"]["BBB"] == ["c", "b"]
          and fv.recorded_inputs("26-27", "2026-11-21")["rosters"]["BBB"] == ["c"])
    check("the days on record", fv.recorded_days("26-27") == {"2026-11-20", "2026-11-21", "2026-11-22"})
    try:
        fv.recorded_inputs("26-27", "2026-11-19")
        check("a day never recorded raises", False)
    except fv.MissingInputs:
        check("a day never recorded raises", True)
    try:
        fv.compute("26-27", "2026-11-20", {**back, "injuries": {}, "edges": {}})
        check("a recorded day without its games and ledger is refused", False)
    except fv.MissingInputs:
        check("a recorded day without its games and ledger is refused", True)
    try:
        fv.compute("26-27", "2026-11-20", {"results": [], "ledger": []})
        check("compute refuses a partial league rather than read today's files", False)
    except fv.MissingInputs:
        check("compute refuses a partial league rather than read today's files", True)

    # The rebuild: every day priced on its own record, nothing on today's files.
    seen = {}

    def fake_compute(season, day, inputs):
        seen[day] = inputs
        return {"date": day, "season": season, "model": fv.MODEL, "teams": []}

    edge_days = []
    with mock.patch.object(fv, "compute", fake_compute), \
            mock.patch.object(fv, "load_edits", lambda: []), \
            mock.patch("routers.auth.load_members", lambda: {}), \
            mock.patch.object(fv, "playoff_edges", lambda season, day, teams, members=None: edge_days.append(day) or {}), \
            mock.patch.object(fv, "load_ledger", lambda: []), \
            mock.patch.object(fv, "read_history", lambda season=None: []), \
            mock.patch.object(fv, "ATTENDANCE_CSV", Path(tmp) / "none.csv"), \
            mock.patch.object(fv.inj, "load_history", lambda: [
                {"date": "2026-11-22", "slug": "b", "kind": "new", "after": {"status": "Out"}}]), \
            mock.patch.object(fv, "_history_row", lambda run: {"date": run["date"], "teams": {}}), \
            mock.patch.object(fv, "_roster", side_effect=AssertionError("read today's roster")), \
            mock.patch.object(fv, "load_player_bios", side_effect=AssertionError("read today's bios")), \
            mock.patch.object(fv, "load_ovr", lambda: {"a": hist["a"] + [{"date": "2026-11-28", "ovr": 99}]}):
        redone = fv.rebuild_history("26-27", ["2026-11-21", "2026-11-22"], results=[], write=False)
        check("a redone day carries the signature of its own list, so it isn't redone again",
              [r["injuries"] for r in redone] == [fv.injury_signature(fv.injuries_as_of(r["date"])) for r in redone])
        check("the day before the trade is priced on the roster before it", seen["2026-11-21"]["rosters"]["BBB"] == ["c"])
        check("the day of the trade on the roster after it", seen["2026-11-22"]["rosters"]["BBB"] == ["c", "b"])
        check("each with the games and ledger of its own day",
              all("results" in i and "ledger" in i and i.get("recorded") for i in seen.values()))
        check("and the injury list by report date",
              seen["2026-11-21"]["injuries"] == {} and set(seen["2026-11-22"]["injuries"]) == {"b"})
        check("and staff by tenure dates, for each day", edge_days == ["2026-11-21", "2026-11-22"])
        check("a rating update since is not read back into the day", seen["2026-11-21"]["ovr"]["a"][2] == 84.0)
        seen.clear()
        try:
            fv.rebuild_history("26-27", ["2026-11-19", "2026-11-21"], results=[], write=False)
            check("a rebuild with an unrecorded day stops before computing anything", False)
        except fv.MissingInputs:
            check("a rebuild with an unrecorded day stops before computing anything", not seen)

body = inspect.getsource(fv.compute)
check("compute reads no league file except through live_inputs",
      not any(f in body for f in ("_roster(", "load_player_bios", "load_ovr", "load_pick_store", "injuries_as_of",
                                  "playoff_edges(", "_load_json", "read_csv", "load_schedule")))
check("payroll in compute is the day's roster and dead cap", "_payroll(t, bios, s, rosters[t], deadcap[t])" in body)

print("\ncorrections count back to the start")
check("a script is a correction", fv.is_correction({"method": "SCRIPT", "path": "reprice"}))
check("so is the office CLI", fv.is_correction({"method": "CLI", "path": "fix hold tags"}))
check("so is a direct bio edit", fv.is_correction({"method": "PUT", "path": "/api/players/slawson-jalen"}))
check("so is the pick-structure tool", fv.is_correction({"method": "POST", "path": "/api/picks/structure/apply"}))
for m, path in (("POST", "/api/transactions"), ("POST", "/api/fa/players/x/declare-winner"),
                ("POST", "/api/trade-requests/1/finalize"), ("POST", "/api/self/release"), (None, None),
                ("PUT", "/api/roster/TOR"), ("PUT", "/api/players/x/team-settings")):
    check(f"{m} {path} is a move", not fv.is_correction({"method": m, "path": path}))

def edit(ts, method, path, file, diff, ledger=()):
    return fv.classify([{"ts": ts, "method": method, "path": path, "file": file, "diff": diff}], list(ledger))[0]

def rec():
    return {"rosters": {"AAA": ["a", "b"], "BBB": ["c"]},
            "deadcap": {"AAA": [{"SLUG": "x", "26-27": "$1,000"}], "BBB": []},
            "bios": {"a": {"type": "player", "salaries": {"26-27": "$1,342,157"}, "cap_holds": {"27-28": "RFA"}},
                     "b": {"type": "player", "salaries": {"26-27": "$5"}, "cap_holds": {}},
                     "c": {"type": "player", "salaries": {"26-27": "$9"}, "cap_holds": {}}}}

reprice = edit("2026-11-14T03:47:00+00:00", "SCRIPT", "reprice", "player-bios.json",
               [{"key": "a.salaries.26-27", "from": "$1,342,157", "to": "$2,160,000"},
                {"key": "a.cap_holds.27-28", "from": "RFA", "to": "UFA"}])
signing = edit("2026-11-14T05:00:00+00:00", "POST", "/api/fa/players/b/declare-winner", "player-bios.json",
               [{"key": "b.salaries.26-27", "from": "$5", "to": "$7"}])
dead = edit("2026-11-14T03:48:00+00:00", "SCRIPT", "dead cap follows", "aaa-deadcap.csv",
            [{"key": "x.26-27", "from": "$1,000", "to": "$2,000"}])
early = rec()
done = fv.apply_field_corrections(early, "2026-10-25", [reprice, signing, dead])
check("a contract fix reaches a day before it", early["bios"]["a"]["salaries"]["26-27"] == "$2,160,000"
      and early["bios"]["a"]["cap_holds"]["27-28"] == "UFA")
check("a dead cap fix too", early["deadcap"]["AAA"][0]["26-27"] == "$2,000")
check("a real move does not", early["bios"]["b"]["salaries"]["26-27"] == "$5")
check("and says what it applied", len(done) == 3)
other = rec()
other["bios"]["a"]["salaries"]["26-27"] = "$3"
fv.apply_field_corrections(other, "2026-10-25", [reprice])
check("a day when the field held something else is left alone", other["bios"]["a"]["salaries"]["26-27"] == "$3")
office = edit("2026-11-04T01:13:53+00:00", "CLI", "reverse auto-declined team options", "player-bios.json",
              [{"key": "a.cap_holds.27-28", "from": "RFA"}], ledger=["2026-11-04T01:13:54Z"])
kept = rec()
fv.apply_field_corrections(kept, "2026-10-25", [office])
check("a script that writes a new ledger transaction is a move, not a fix",
      not office["correction"] and kept["bios"]["a"]["cap_holds"]["27-28"] == "RFA")
late = rec()
fv.apply_field_corrections(late, "2026-11-15", [reprice])
check("a fix made before the day is already in its record, not applied again",
      late["bios"]["a"]["salaries"]["26-27"] == "$1,342,157")
moved = rec()
fv.apply_field_corrections(moved, "2026-10-25", [edit("2026-11-01T12:00:00+00:00", "SCRIPT", "fix", "bbb-roster.csv",
                                                     [{"key": "z", "to": '{"SLUG":"z"}'}, {"key": "c", "from": '{"SLUG":"c"}'}])])
check("a roster fix adds and removes back to the start", moved["rosters"]["BBB"] == ["z"])
caps = lambda: {**rec(), "cap_levels": {"26-27": {"cap": 100}, "27-28": {"cap": 0, "apron1": 0}}}
estimates = [edit("2026-12-25T11:30:19+00:00", "PUT", "/api/cap-levels/27-28", "cap-levels.json",
                  [{"key": "27-28.cap", "from": 0, "to": 107}, {"key": "27-28.early_bird_amount", "to": 9}]),
             edit("2026-12-25T11:30:19+00:00", "PUT", "/api/cap-levels/30-31", "cap-levels.json",
                  [{"key": "30-31", "to": '{"cap": 130, "ntmle_amount": 0}'}])]
blank = caps()
fv.apply_field_corrections(blank, "2026-10-25", estimates)
check("a cap level entered where there was none reaches a day before it",
      blank["cap_levels"]["27-28"] == {"cap": 107, "apron1": 0, "early_bird_amount": 9})
check("so does a whole season added", blank["cap_levels"]["30-31"] == {"cap": 130})
changed = edit("2026-12-28T12:00:00+00:00", "PUT", "/api/cap-levels/27-28", "cap-levels.json",
               [{"key": "27-28.cap", "from": 107, "to": 111}])
later = caps()
fv.apply_field_corrections(later, "2026-10-25", estimates + [changed])
check("a level changed later does not", later["cap_levels"]["27-28"]["cap"] == 107)

store = lambda t: {"version": 0, "picks": [{"year": 2027, "round": 2, "orig": "DEN", "conveyance": {"team": t}},
                                           {"year": 2027, "round": 1, "orig": "SAS", "conveyance": {"team": "SAS"}}],
                   "ladders": [{"id": "l1", "to": "TOR"}], "swap_groups": {}, "binary_swaps": {}, "chains": {}}
records = {"2026-10-28": {"picks": store("MEM")}, "2026-10-29": {"picks": store("GSW")}}
fix = edit("2026-10-29T15:50:00+00:00", "SCRIPT", "restructure_picks.py x.json", "draft-conveyance-registry.json", [])
fixes, notes = fv.pick_corrections("26-27", [fix], sorted(records), records.__getitem__)
check("a pick correction is the entries it changed", [list(f["after"]) for f in fixes] == [[("pick", 2027, 2, "DEN")]])
old = {"picks": store("MEM")}
fv.apply_pick_corrections(old, "2026-10-21", fixes)
check("and reaches the days before it", old["picks"]["picks"][0]["conveyance"]["team"] == "GSW")
check("leaving the rest of the store as it was", old["picks"]["picks"][1] == store("MEM")["picks"][1]
      and old["picks"]["ladders"] == store("MEM")["ladders"])
traded = {"picks": store("BOS")}
fv.apply_pick_corrections(traded, "2026-10-21", fixes)
check("an entry that held something else that day is left alone", traded["picks"]["picks"][0]["conveyance"]["team"] == "BOS")
trade = edit("2026-10-29T16:00:00+00:00", "POST", "/api/trade-requests/1/finalize", "draft-picks.csv", [])
fixes, notes = fv.pick_corrections("26-27", [fix, trade], sorted(records), records.__getitem__)
check("a day with a real pick move too is not applied back, and says so", not fixes and "real pick move" in notes[0])

print("\nthe gate so far, cut to the day")
att = [{"SEASON": "26-27", "DATE": "2026-11-01", "gametype": "REG", "HOME": "AAA", "AWAY": "BBB", "HOME_KNOWN": "TRUE",
        "ATTENDANCE": "19000"},
       {"SEASON": "26-27", "DATE": "2026-11-03", "gametype": "REG", "HOME": "AAA", "AWAY": "BBB", "HOME_KNOWN": "TRUE",
        "ATTENDANCE": "9500"},
       {"SEASON": "25-26", "DATE": "2026-04-01", "gametype": "REG", "HOME": "BBB", "AWAY": "AAA", "HOME_KNOWN": "TRUE",
        "ATTENDANCE": "1"}]
gate = fv.gate_as_of("26-27", "2026-11-02", {"AAA": 1.0, "BBB": 1.0}, {}, 1.0, att)
check("a later game is left out", gate["AAA"] == 19000 * fin_mod.TICKET * fin_mod.REG_HOME_GAMES)
check("a team with no home game yet takes the league's", gate["BBB"] == gate["AAA"])
both = fv.gate_as_of("26-27", "2026-11-03", {"AAA": 1.2, "BBB": 1.0}, {("26-27", "2026-11-03", "AAA"): 0.1}, 2.0, att)
check("market, buzz going in and the money level, as the ledger books it",
      abs(both["AAA"] - 2.0 * (19000 * 120 * 1.2 + 9500 * 120 * 1.2 * 1.1) / 2 * 41) < 1e-6)

led = [{"SEASON": "25-26", "TEAM": "AAA", "AVG_ATTENDANCE": "19000"}, {"SEASON": "25-26", "TEAM": "BBB", "AVG_ATTENDANCE": "15000"},
       {"SEASON": "26-27", "TEAM": "AAA", "MARKET": "1.5"}, {"SEASON": "26-27", "TEAM": "BBB", "MARKET": "1.0"}]
mult = fv.ticket_multipliers(led, "26-27")
check("the ticket is market times last season's demand, as the ledger sets it",
      abs(mult["AAA"] - 1.5 * fin_mod.ticket_demand(1.0, 34000 / 2 / 19000)) < 1e-9 and mult["BBB"] < 1.0)
check("a dearer seat fills fewer", fv.game_fill(0.6, 1, 0.5, 0.0, 1.1) < fv.game_fill(0.6, 1, 0.5, 0.0, 1.0))

if FAILS:
    print(f"\n{len(FAILS)} FAILED")
    sys.exit(1)
print("\nall passed")
