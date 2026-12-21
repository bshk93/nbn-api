"""Years of experience, the NBN way (league ruling 2026-11-10): NBA years
before 2020-21, plus each NBN regular season with a day on a roster.

    venv/bin/python -m tests.test_years_of_service
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import routers.years_of_service as y  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}{(' — ' + str(extra)) if extra and not cond else ''}")
    if not cond:
        FAILS.append(name)


BOUNDS = {"24-25": ("2024-10-22", "2025-04-13"), "25-26": ("2025-10-21", "2026-04-12"),
          "26-27": ("2026-10-20", "2027-04-11")}


def season_for(d):
    yy, mm = int(d[2:4]), int(d[5:7])
    return f"{yy - 1:02d}-{yy:02d}" if mm < 7 else f"{yy:02d}-{yy + 1:02d}"


def build(games=(), txns=(), rostered=(), today="2026-11-10", contracted=None):
    return y.build_service(list(games), list(txns), set(rostered), today,
                           bounds_for=BOUNDS.get, season_for_date=season_for,
                           contracted=contracted)


def sign(player, date, salaries=None, holds=None, kind="sign"):
    return {"type": kind, "date": date,
            "details": {"player": player, "contract": {"salaries": salaries or {},
                                                       "cap_holds": holds or {}}}}


print("build_service")
s = build(games=[("a", "24-25", "2024-11-01")])
check("a regular-season game counts that season", s["a"] == {"24-25"}, s["a"])

s = build(txns=[sign("b", "2025-08-01")])
check("an offseason signing counts the season it leads into", s["b"] == {"25-26"}, s["b"])

s = build(txns=[sign("c", "2025-08-01"), {"type": "release", "date": "2025-09-01",
                                          "details": {"player": "c"}}])
check("released before opening night: no season", "25-26" not in s["c"], s["c"])

s = build(txns=[sign("d", "2025-11-01"), {"type": "release", "date": "2025-12-01",
                                          "details": {"player": "d"}}])
check("released mid-season still counts", s["d"] == {"25-26"}, s["d"])

s = build(txns=[sign("e", "2025-05-01")])
check("signed after the regular season ended: not that season", "24-25" not in s["e"], s["e"])

s = build(txns=[sign("f", "2024-08-01", {"24-25": "$1", "25-26": "$1", "26-27": "$1"},
                     {"26-27": "UFA"})])
check("later contract years count; a trailing hold does not",
      s["f"] == {"24-25", "25-26"}, s["f"])

s = build(txns=[sign("g", "2025-08-01", {"25-26": "$1", "26-27": "$1", "27-28": "$1"})])
check("a season that hasn't started doesn't count", "27-28" not in s["g"], s["g"])

s = build(rostered={"h"})
check("on a roster after opening night counts this season", s["h"] == {"26-27"}, s["h"])
s = build(rostered={"h"}, today="2026-09-01")
check("before opening night it doesn't", "26-27" not in s["h"], s["h"])

s = build(txns=[sign("i", "2024-08-01", holds="25-26:RFA", salaries={"24-25": "$1", "25-26": "$1"})])
check("old string-form cap holds are read", s["i"] == {"24-25"}, s["i"])

s = build(contracted={"j": {"25-26", "27-28"}})
check("a salary on the bio counts a season that has started", s["j"] == {"25-26"}, s["j"])

row = {"type": "sign", "date": "2023-06-29",
       "description": "The Indiana Pacers sign Craig Porter Jr. to a 2yr 2-way contract",
       "details": {"player": "k", "contract": {"salaries": {}}}}
BOUNDS.update({"22-23": ("2022-10-18", "2023-04-09"), "23-24": ("2023-10-24", "2024-04-14")})
s = build(txns=[row])
check("an old 2yr row signed in June counts the next two seasons",
      s["k"] == {"23-24", "24-25"}, s["k"])
check("2+1 reads as three years", y._described_length("a 2+1 TO minimum contract") == 3)
check("no length in the prose: None", y._described_length("agrees to sign with the Suns") is None)

print("years_of_service")
SERVICE = {"vet": {"20-21", "21-22", "22-23", "23-24", "24-25", "25-26"},
           "gap": {"24-25"}, "rookie": set()}
real, real_begun = y.service_seasons, y.begun_seasons
y.service_seasons = lambda slug: SERVICE.get(slug, set())
y.begun_seasons = lambda: {"20-21", "21-22", "22-23", "23-24", "24-25", "25-26"}
try:
    check("2007 draftee who played every NBN season: NBA years",
          y.years_of_service({"draft_year": 2007}, "26-27", "vet") == 19)
    check("2016 draftee with one NBN season: 4 before 2020 + 1",
          y.years_of_service({"draft_year": 2016}, "26-27", "gap") == 5)
    check("2024 draftee never on a roster: 0",
          y.years_of_service({"draft_year": 2024}, "26-27", "rookie") == 0)
    check("only seasons before the one asked about count",
          y.years_of_service({"draft_year": 2007}, "23-24", "vet") == 16)
    check("no draft year: None", y.years_of_service({}, "26-27", "vet") is None)
    check("seasons not yet started count as served, so later years climb",
          y.years_of_service({"draft_year": 2024}, "28-29", "rookie") == 2)
    stated = {"draft_year": 2023, "contracts": [
        {"years_experience": 1, "salaries": {"26-27": "$1", "27-28": "$1"},
         "cap_holds": {"28-29": "UFA"}}]}
    SERVICE["tshiebwe"] = {"26-27"}
    y.begun_seasons = lambda: {"20-21", "21-22", "22-23", "23-24", "24-25", "25-26", "26-27"}
    check("a stated figure holds for the season it was stated in",
          y.years_of_service(stated, "26-27", "tshiebwe") == 1)
    check("and carries forward a year per season served after it",
          y.years_of_service(stated, "27-28", "tshiebwe") == 2)
    check("a stated figure never reaches back before its contract",
          y.years_of_service(stated, "25-26", "tshiebwe") == 0)
    check("a count above the stated floor wins",
          y.years_of_service({"draft_year": 2007, "contracts": [
              {"years_experience": 3, "salaries": {"24-25": "$1"}}]}, "26-27", "vet") == 19)

    print("experience_basis")
    check("a contract that states it: stated",
          y.experience_basis(stated, "26-27", "tshiebwe") == "stated")
    check("NBA years read from a pre-2020 draft year: estimated",
          y.experience_basis({"draft_year": 2016}, "26-27", "gap") == "estimated")
    SERVICE["nbn-only"] = {"21-22", "22-23", "23-24", "24-25", "25-26", "26-27"}
    check("NBN seasons only, all played: counted",
          y.experience_basis({"draft_year": 2021}, "27-28", "nbn-only") == "counted")
    check("a season not yet started counted as served: estimated",
          y.experience_basis({"draft_year": 2021}, "28-29", "nbn-only") == "estimated")
    check("a stated figure below the count: the count's basis",
          y.experience_basis({"draft_year": 2007, "contracts": [
              {"years_experience": 3, "salaries": {"24-25": "$1"}}]}, "26-27", "vet") == "estimated")
    check("no draft year: None", y.experience_basis({}, "26-27", "vet") is None)
finally:
    y.service_seasons, y.begun_seasons = real, real_begun

print("one_snapshot")
# GET /api/years-of-service asked for ~1,040 players and checked the cache key
# (stats of every box score, roster and deadcap file) twice per player: 10 to
# 20 seconds on the box. Inside one_snapshot the key is checked once.
refreshes = []
real_refresh, real_cache = y._refresh, dict(y._cache)


def fake_refresh():
    refreshes.append(1)
    y._cache.update(key="k", service={"vet": {"24-25"}}, begun={"24-25", "25-26"})


y._refresh = fake_refresh
try:
    with y.one_snapshot():
        for _ in range(50):
            y.years_of_service({"draft_year": 2007}, "26-27", "vet")
        with y.one_snapshot():
            y.service_seasons("vet")
    check("one cache check for a whole block of lookups", len(refreshes) == 1, len(refreshes))
    check("the snapshot answers the lookups", y.years_of_service({"draft_year": 2007}, "26-27", "vet") == 18)
    refreshes.clear()
    y.service_seasons("vet")
    y.begun_seasons()
    check("outside a block, every lookup checks the cache", len(refreshes) == 2, len(refreshes))
    refreshes.clear()
    with y.one_snapshot():
        pass
    check("a block that looks nothing up checks nothing", refreshes == [], len(refreshes))
    y._cache.update(service={"vet": {"24-25"}})
    with y.one_snapshot():
        before = y.service_seasons("vet")
        y._cache["service"] = {"vet": {"20-21", "24-25"}}
        check("a rebuild mid-block doesn't change what the block reads",
              y.service_seasons("vet") == before, y.service_seasons("vet"))
finally:
    y._refresh = real_refresh
    y._cache.clear()
    y._cache.update(real_cache)

if FAILS:
    print(f"\n{len(FAILS)} failed")
    sys.exit(1)
print("\nall passed")
