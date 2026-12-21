"""Trading-block stances, off-limits assets and the team motive.

A listed player or pick is "shopping" or "listening" (old entries read as
listening). Off-limits assets live in their own lists so nothing that reads the
block as "available" sees them. The motive is a team-wide direction and salary
aim, set on its own endpoint.

Every read and write goes through patched loaders, so nothing touches the live
data directory.

    venv/bin/python -m tests.test_tradeblock_stance
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import HTTPException  # noqa: E402
from pydantic import ValidationError  # noqa: E402

import routers.players as pl  # noqa: E402
import routers.roster_picks as rp  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}{(' — ' + str(extra)) if extra else ''}")
    if not cond:
        FAILS.append(name)


BIOS = {"mccain-jared": {"name": "MCCAIN, JARED"}, "okoro-isaac": {"name": "OKORO, ISAAC"}}
STORE: dict = {}
INFO = {"name": "Tester", "roles": ["admin"]}

rp.load_trading_block = lambda: {t: rp._normalize_team_block(v) for t, v in STORE.items()}
rp.save_trading_block = lambda data: STORE.update(data)
rp.log_write = lambda *a, **k: None
rp.read_csv = lambda path: (["SLUG"], [{"SLUG": s} for s in BIOS])
_tmp = Path(tempfile.mkdtemp())
(_tmp / "gsw-roster.csv").write_text("SLUG\n")
rp.DATA_DIR = _tmp
pl.load_player_bios = lambda: BIOS


def gsw():
    return rp._normalize_team_block(STORE["GSW"])


print("\nold entries")
STORE.clear()
STORE["GSW"] = {"players": [{"player": "Jared McCain", "notes": ""}], "picks": [{"year": 2027, "round": "1st", "team": "Own"}]}
b = gsw()
check("a player saved before stances reads as listening", b["players"][0]["stance"] == "listening")
check("so does a pick", b["picks"][0]["stance"] == "listening")
check("off limits is empty, not missing", b["off_limits"] == {"players": [], "picks": []})
check("no motive reads as None", b["motive"] is None)

print("\nwhole-block save")
STORE.clear()
rp.put_trading_block("GSW", rp.TeamTradeBlock(
    players=[{"player": "Jared McCain", "stance": "shopping"}],
    picks=[{"year": 2027, "round": "2nd", "stance": "shopping"}],
    off_limits={"players": [{"player": "Isaac Okoro"}], "picks": [{"year": 2028, "round": "1st"}]},
), INFO)
b = gsw()
check("stance is kept", b["players"][0]["stance"] == "shopping" and b["picks"][0]["stance"] == "shopping")
check("off-limits player is stored apart from the listing",
      [e["player"] for e in b["off_limits"]["players"]] == ["Isaac Okoro"] and len(b["players"]) == 1)
check("off-limits entries are dated", bool(b["off_limits"]["players"][0].get("added_at")))
check("off-limits pick is stored", b["off_limits"]["picks"][0]["year"] == 2028)

try:
    rp.TeamTradeBlock(players=[{"player": "Jared McCain", "stance": "desperate"}])
    check("an unknown stance is rejected", False)
except ValidationError:
    check("an unknown stance is rejected", True)

rp.put_trading_block("GSW", rp.TeamTradeBlock(players=[{"player": "Jared McCain"}]), INFO)
check("a save that sends no off_limits keeps them", len(gsw()["off_limits"]["players"]) == 1)

try:
    rp.put_trading_block("GSW", rp.TeamTradeBlock(
        players=[{"player": "Isaac Okoro"}], off_limits={"players": [{"player": "isaac okoro"}]}), INFO)
    check("listed and off limits at once is refused", False)
except HTTPException as e:
    check("listed and off limits at once is refused", e.status_code == 422)

print("\nmotive")
rp.put_trading_block_motive("GSW", rp.TeamMotiveIn(direction="selling", salary="shed", note=" vets for picks "), INFO)
m = gsw()["motive"]
check("motive is stored", m["direction"] == "selling" and m["salary"] == "shed" and m["note"] == "vets for picks", m)
check("motive is dated", bool(m.get("updated_at")))
rp.put_trading_block("GSW", rp.TeamTradeBlock(players=[]), INFO)
check("a block save keeps the motive", gsw()["motive"] and gsw()["motive"]["direction"] == "selling")
rp.put_trading_block_motive("GSW", rp.TeamMotiveIn(), INFO)
check("clearing every field clears the motive", gsw()["motive"] is None)
try:
    rp.TeamMotiveIn(salary="hoard")
    check("an unknown salary aim is rejected", False)
except ValidationError:
    check("an unknown salary aim is rejected", True)
rp.put_trading_block_motive("GSW", rp.TeamMotiveIn(
    wants_positions=["C", "PG", "C"], wants_assets=["cap_relief", "picks"]), INFO)
m = gsw()["motive"]
check("wants alone set a motive, deduped in canonical order",
      m and m["wants_positions"] == ["PG", "C"] and m["wants_assets"] == ["picks", "cap_relief"], m)
for bad in ({"wants_positions": ["G"]}, {"wants_assets": ["vibes"]}):
    try:
        rp.TeamMotiveIn(**bad)
        check(f"an unknown want is rejected {bad}", False)
    except ValidationError:
        check(f"an unknown want is rejected {bad}", True)

print("\nper-player endpoints")
STORE.clear()
STORE["GSW"] = {"players": [], "picks": [], "off_limits": {"players": [{"player": "Jared McCain"}], "picks": []}}
rp.put_trading_block_player("GSW", "mccain-jared", rp.TradingBlockPlayerIn(stance="shopping"), INFO)
b = gsw()
check("listing an off-limits player lifts the tag", b["off_limits"]["players"] == [])
check("and lists him with the stance given", b["players"][0]["stance"] == "shopping")

STORE["GSW"] = {"players": [], "picks": [], "off_limits": {"players": [{"player": "Jared McCain"}], "picks": []}}
rp.delete_trading_block_player("GSW", "mccain-jared", INFO)
check("removing a player clears off limits too", gsw()["off_limits"]["players"] == [])

print("\nstance dates")
STORE.clear()
STORE["GSW"] = {"players": [{"player": "Jared McCain", "notes": "", "added_at": "2026-10-01"}],
                "picks": [{"year": 2027, "round": "1st", "team": "Own", "added_at": "2026-10-02", "stance": "listening"}]}
rp.league_today_str = lambda: "2026-12-15"
rp.put_trading_block("GSW", rp.TeamTradeBlock(
    players=[{"player": "Jared McCain", "notes": "new note"}],
    picks=[{"year": 2027, "round": "1st", "team": "GSW"}]), INFO)
b = gsw()
check("a note edit moves neither date", b["players"][0]["added_at"] == "2026-10-01" and "stance_at" not in b["players"][0], b["players"][0])
check("a pick keeps its listed date across Own / GSW", b["picks"][0]["added_at"] == "2026-10-02", b["picks"][0])
check("and is stored by its orig", b["picks"][0]["team"] == "GSW")
rp.put_trading_block("GSW", rp.TeamTradeBlock(
    players=[{"player": "Jared McCain", "stance": "shopping"}],
    picks=[{"year": 2027, "round": "1st", "team": "Own", "stance": "shopping"}]), INFO)
b = gsw()
check("a stance change is dated today", b["players"][0]["stance_at"] == "2026-12-15", b["players"][0])
check("listed date stays", b["players"][0]["added_at"] == "2026-10-01")
check("same for a pick", b["picks"][0]["stance_at"] == "2026-12-15" and b["picks"][0]["added_at"] == "2026-10-02", b["picks"][0])
rp.league_today_str = lambda: "2026-12-20"
rp.put_trading_block("GSW", rp.TeamTradeBlock(
    players=[{"player": "Jared McCain", "stance": "shopping", "notes": "edited"}],
    picks=[{"year": 2027, "round": "1st", "team": "GSW", "stance": "shopping"}]), INFO)
b = gsw()
check("the stance date holds while the stance does", b["players"][0]["stance_at"] == "2026-12-15" and b["picks"][0]["stance_at"] == "2026-12-15")
rp.put_trading_block_player("GSW", "mccain-jared", rp.TradingBlockPlayerIn(stance="listening"), INFO)
check("the per-player endpoint dates a change too", gsw()["players"][0]["stance_at"] == "2026-12-20", gsw()["players"][0])

print("\nscrub after a trade")
STORE.clear()
STORE["GSW"] = {"players": [{"player": "Isaac Okoro"}], "picks": [],
                "off_limits": {"players": [{"player": "Jared McCain"}], "picks": []},
                "motive": {"direction": "buying", "salary": None, "note": ""}}
pl._scrub_trading_block({"GSW": {"mccain-jared"}}, BIOS)
b = gsw()
check("a traded off-limits player comes off", b["off_limits"]["players"] == [])
check("the listing and motive are untouched",
      [e["player"] for e in b["players"]] == ["Isaac Okoro"] and b["motive"]["direction"] == "buying")

print("\nannounce: what changed since the desk loaded")
SENT = []
rp.tradeblock_notify.notify_tradeblock_change = lambda **kw: SENT.append(kw)
STORE.clear()
STORE["GSW"] = {"players": [{"player": "Isaac Okoro"}], "picks": [{"year": 2028, "round": "2nd", "team": "NYK"}],
                "off_limits": {"players": [{"player": "Jared McCain"}], "picks": []}}
since = rp.BlockSince(players=["jared mccain"], picks=[rp.PickEntry(year=2027, round="1st", team="Own")])
r = rp.announce_trading_block("gsw", rp.BlockAnnounceIn(since=since), INFO)
check("posts once", r["posted"] and len(SENT) == 1)
check("the new listing is added", r["added_players"] == ["Isaac Okoro"], r)
check("a player moved to off limits reads as removed", r["removed_players"] == ["jared mccain"], r)
check("the new pick is added and the old one removed",
      [p["year"] for p in r["added_picks"]] == [2028] and [p["year"] for p in r["removed_picks"]] == [2027], r)
since = rp.BlockSince(players=["isaac okoro"], picks=[rp.PickEntry(year=2028, round="2nd", team="from NYK")])
r = rp.announce_trading_block("GSW", rp.BlockAnnounceIn(since=since), INFO)
check("nothing changed (any casing, any orig form) posts nothing", not r["posted"] and len(SENT) == 1, r)

print("\nannounce: stance and note changes")
STORE["GSW"] = {"players": [{"player": "Isaac Okoro", "stance": "shopping", "notes": "salary filler"},
                            {"player": "Buddy Hield", "stance": "listening", "notes": ""}],
                "picks": [{"year": 2028, "round": "2nd", "team": "NYK", "stance": "listening", "notes": "ask"}]}
since = rp.BlockSince(
    players=[{"player": "isaac okoro", "stance": "listening", "notes": "salary filler"},
             {"player": "Buddy Hield", "stance": "listening", "notes": "  "}],
    picks=[rp.PickEntry(year=2028, round="2nd", team="from NYK", stance="listening", notes="")])
r = rp.announce_trading_block("GSW", rp.BlockAnnounceIn(since=since), INFO)
check("a stance change posts", r["posted"] and len(SENT) == 2, r)
check("the changed player carries his old stance",
      [(e["player"], e["stance"], e["was_stance"]) for e in r["changed_players"]]
      == [("Isaac Okoro", "shopping", "listening")], r["changed_players"])
check("a blank note against no note is no change", all(e["player"] != "Buddy Hield" for e in r["changed_players"]))
check("a pick whose note changed is changed", [p["notes"] for p in r["changed_picks"]] == ["ask"], r["changed_picks"])
check("the post was handed the changes", SENT[-1]["changed_players"] and SENT[-1]["changed_picks"])
since = rp.BlockSince(players=["Isaac Okoro", "Buddy Hield"],
                      picks=[rp.PickEntry(year=2028, round="2nd", team="NYK")])
r = rp.announce_trading_block("GSW", rp.BlockAnnounceIn(since=since), INFO)
check("names alone (an old page) never read as changed", not r["posted"] and len(SENT) == 2, r)
try:
    rp.announce_trading_block("GSW", rp.BlockAnnounceIn(since=since), {"name": "X", "roles": ["bos"]})
    check("another team's member can't announce", False)
except HTTPException as e:
    check("another team's member can't announce", e.status_code == 403)

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("all passed")
