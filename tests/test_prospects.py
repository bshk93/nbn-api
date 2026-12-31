"""Tests for draft prospects (routers/prospects.py) and the two places that keep
them out of free agency (routers/free_agency.py `_fa_pool`, the signing
validator in routers/txn/signing.py). Written 2026-12-31.

What this pins:

  * **A prospect is a bio, not a type.** `draft_year` set, no pick, no team,
    no salary, and his draft not over yet. The day after the draft, an
    undrafted one is a free agent like anyone else.
  * **Not signable before his draft.** He is left out of the FA pool and a
    signing gets an error check. Tounde Yessoufou, a 2027 prospect, sat in
    the pool as a current UNSIGNED free agent until this.
  * **Members can add and edit prospects, and nothing else.** Only scouting
    fields; only while he is still a prospect; a drafted or signed player is
    a 403 here.

    venv/bin/python -m tests.test_prospects
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import HTTPException  # noqa: E402
import routers.prospects as pp  # noqa: E402
import routers.free_agency as fa  # noqa: E402

TODAY = "2026-12-31"
BIOS = {}
TEAM_MAP = {"signed-guy": "BOS"}
pp.load_player_bios = lambda: BIOS
pp.save_player_bios = lambda b: None
pp._build_team_map = lambda: TEAM_MAP
pp.league_today_str = lambda: TODAY
pp.log_write = lambda info, msg: None
pp.draft_days = lambda season: []
fa.league_today_str = lambda: TODAY
fa.prospects = pp

ME = {"name": "alice", "roles": []}

FAILS = []
def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond: FAILS.append(name)

def http(name, status, fn):
    try:
        fn()
    except HTTPException as e:
        check(f"{name} → {status}", e.status_code == status)
        if e.status_code != status: print("      got:", e.status_code, e.detail)
        return
    check(f"{name} → {status}", False)

# ── the rule ─────────────────────────────────────────────────────────────────
print("the rule")
check("the next draft is 2027 on New Year's Eve", pp.upcoming_draft_year(TODAY) == 2027)
check("and 2028 the day after the 2027 draft", pp.upcoming_draft_year("2027-07-01") == 2028)
p27 = {"name": "YESSOUFOU, TOUNDE", "draft_year": 2027, "draft_pick": None, "type": "", "salaries": {}}
check("an undrafted 2027 bio is a prospect", pp.is_prospect("y", p27, {}, TODAY))
check("not once his draft is over", not pp.is_prospect("y", p27, {}, "2027-07-01"))
check("not with a pick", not pp.is_prospect("y", {**p27, "draft_pick": 3}, {}, TODAY))
check("not on a roster", not pp.is_prospect("y", p27, {"y": "BOS"}, TODAY))
check("not with a salary", not pp.is_prospect("y", {**p27, "salaries": {"27-28": "$1"}}, {}, TODAY))
check("not as draft rights", not pp.is_prospect("y", {**p27, "type": "draft-rights"}, {}, TODAY))
check("not with no draft year", not pp.is_prospect("y", {**p27, "draft_year": None}, {}, TODAY))
check("an undrafted 2026 player is not (he's a free agent)",
      not pp.is_prospect("y", {**p27, "draft_year": 2026}, {}, TODAY))
pp.draft_days = lambda season: ["2027-06-24", "2027-06-25"] if season == "26-27" else []
check("the calendar's draft days set the cutoff", not pp.is_prospect("y", p27, {}, "2027-06-26")
      and pp.is_prospect("y", p27, {}, "2027-06-25"))
pp.draft_days = lambda season: []

# ── free agency ──────────────────────────────────────────────────────────────
print("\nfree agency")
pool_bios = {
    "yessoufou-tounde": dict(p27, cap_holds={}),
    "allen-amari": {"name": "ALLEN, AMARI", "draft_year": 2026, "type": "", "salaries": {}, "cap_holds": {}},
}
fa.years_of_service.years_of_service = lambda *a, **k: 0
fa.years_of_service.experience_basis = lambda *a, **k: "counted"
pool = fa._fa_pool(pool_bios, {}, "26-27", cap_levels={"26-27": {"cap": 1, "min_salary_scale": {"0": 1}}})
check("a 2027 prospect is not in the free-agent pool", "yessoufou-tounde" not in pool)
check("an undrafted 2026 player still is", pool.get("allen-amari", {}).get("hold_type") == "UNSIGNED")

from routers.txn import signing  # noqa: E402
signing.prospects = pp
src = Path(signing.__file__).read_text()
check("the signing validator checks for a prospect", "not_a_draft_prospect" in src)

# ── routes ───────────────────────────────────────────────────────────────────
print("\nroutes")
c = pp.create_prospect(pp.ProspectCreate(first="Tyran", last="Stokes", pos=["SF", "PF"],
                                         college="Kansas", height="6'7\"", photo_url="https://x/y.png"), ME)
check("created with a last-first slug", c["slug"] == "stokes-tyran" and BIOS["stokes-tyran"]["name"] == "STOKES, TYRAN")
check("filed in the next draft", BIOS["stokes-tyran"]["draft_year"] == 2027)
check("no contract fields filled", BIOS["stokes-tyran"]["salaries"] == {} and BIOS["stokes-tyran"]["type"] == "")
check("listed in the class", [p["slug"] for p in pp.list_prospects(None)["prospects"]] == ["stokes-tyran"])
http("a duplicate", 409, lambda: pp.create_prospect(pp.ProspectCreate(first="Tyran", last="Stokes"), ME))
http("a year already drafted", 422, lambda: pp.create_prospect(
    pp.ProspectCreate(first="A", last="B", draft_year=2026), ME))
http("a year too far out", 422, lambda: pp.create_prospect(
    pp.ProspectCreate(first="A", last="B", draft_year=2030), ME))
http("a bad position", 422, lambda: pp.create_prospect(pp.ProspectCreate(first="A", last="B", pos=["G"]), ME))
http("a non-https photo", 422, lambda: pp.create_prospect(
    pp.ProspectCreate(first="A", last="B", photo_url="javascript:alert(1)"), ME))
check("accents fold into the slug", pp._slug_for("Nikola", "Đurišić") == "durisic-nikola")

pp.patch_prospect("stokes-tyran", pp.ProspectPatch(college="Kentucky", first="Ty"), ME)
check("a patch edits scouting fields", BIOS["stokes-tyran"]["college"] == "Kentucky")
check("and the name, keeping the slug", BIOS["stokes-tyran"]["name"] == "STOKES, TY")
BIOS["signed-guy"] = {"name": "GUY, SIGNED", "draft_year": 2027, "type": "", "salaries": {}}
http("a player on a roster", 403, lambda: pp.patch_prospect("signed-guy", pp.ProspectPatch(college="x"), ME))
BIOS["drafted"] = {"name": "D, D", "draft_year": 2026, "draft_pick": 4, "type": "player", "salaries": {"26-27": "$1"}}
http("a drafted player", 403, lambda: pp.patch_prospect("drafted", pp.ProspectPatch(college="x"), ME))
http("an unknown slug", 404, lambda: pp.patch_prospect("nobody", pp.ProspectPatch(), ME))

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("all checks passed")
