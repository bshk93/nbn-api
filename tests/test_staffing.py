"""The team page's Front Office writes: `/api/staffing` (a team hiring a GM or
coach) and `PUT /api/trading-block/{team}/off-limits/{slug}` (one player off
limits, leaving the rest of the block alone).

Both stores are patched, so nothing touches the live data directory.

    venv/bin/python -m tests.test_staffing
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import HTTPException  # noqa: E402

import routers.players as pl  # noqa: E402
import routers.roster_picks as rp  # noqa: E402
import routers.staffing as st  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}{(' — ' + str(extra)) if extra else ''}")
    if not cond:
        FAILS.append(name)


def refused(fn, code):
    try:
        fn()
    except HTTPException as e:
        return e.status_code == code
    return False


ADMIN = {"name": "Tester", "roles": ["admin"]}
GSW_FO = {"name": "Dub", "roles": ["gsw"]}
BOS_FO = {"name": "Celt", "roles": ["bos"]}

print("\nstaffing")
st.STAFFING_FILE = Path(tempfile.mkdtemp()) / "staffing.json"
st.log_write = lambda *a, **k: None
check("empty to start", st.get_staffing() == {})
st.put_staffing("gsw", st.StaffingIn(gm=True, note="  DM   me  "), GSW_FO)
row = st.get_staffing().get("GSW") or {}
check("the team's own front office can open a role", row.get("gm") is True and row.get("coach") is False)
check("the note is tidied", row.get("note") == "DM me")
check("it is dated", bool(row.get("updated_at")))
check("another team's front office can't", refused(lambda: st.put_staffing("GSW", st.StaffingIn(coach=True), BOS_FO), 403))
check("an unknown team is a 404", refused(lambda: st.put_staffing("XXX", st.StaffingIn(gm=True), ADMIN), 404))
st.put_staffing("GSW", st.StaffingIn(gm=False, coach=False, note="left over"), ADMIN)
check("nothing open clears the team", "GSW" not in st.get_staffing())
st.put_staffing("GSW", st.StaffingIn(coach=True, note="x" * 500), ADMIN)
check("a long note is cut", len(st.get_staffing()["GSW"]["note"]) == st.NOTE_MAX)

print("\noff limits, one player")
BIOS = {"mccain-jared": {"name": "MCCAIN, JARED"}, "okoro-isaac": {"name": "OKORO, ISAAC"}}
STORE: dict = {}
rp.load_trading_block = lambda: {t: rp._normalize_team_block(v) for t, v in STORE.items()}
rp.save_trading_block = lambda data: STORE.update(data)
rp.log_write = lambda *a, **k: None
rp.read_csv = lambda path: (["SLUG"], [{"SLUG": s} for s in BIOS])
_tmp = Path(tempfile.mkdtemp())
(_tmp / "gsw-roster.csv").write_text("SLUG\n")
rp.DATA_DIR = _tmp
pl.load_player_bios = lambda: BIOS

rp.put_trading_block_player("GSW", "mccain-jared", rp.TradingBlockPlayerIn(stance="shopping"), GSW_FO)
rp.put_trading_block_player("GSW", "okoro-isaac", rp.TradingBlockPlayerIn(), GSW_FO)
rp.put_trading_block_off_limits("GSW", "mccain-jared", rp.OffLimitsPlayerIn(notes="core"), GSW_FO)
b = rp._normalize_team_block(STORE["GSW"])
check("he leaves the listed players", [e["player"] for e in b["players"]] == ["Isaac Okoro"])
check("and is off limits, with his note", [(e["player"], e["notes"]) for e in b["off_limits"]["players"]] == [("Jared McCain", "core")])
check("and dated", bool(b["off_limits"]["players"][0].get("added_at")))
rp.put_trading_block_off_limits("GSW", "mccain-jared", rp.OffLimitsPlayerIn(notes="franchise"), GSW_FO)
b = rp._normalize_team_block(STORE["GSW"])
check("marking him again updates, not duplicates", [e["notes"] for e in b["off_limits"]["players"]] == ["franchise"])
rp.put_trading_block_player("GSW", "mccain-jared", rp.TradingBlockPlayerIn(), GSW_FO)
b = rp._normalize_team_block(STORE["GSW"])
check("listing him lifts it", b["off_limits"]["players"] == [] and len(b["players"]) == 2)
rp.put_trading_block_off_limits("GSW", "okoro-isaac", rp.OffLimitsPlayerIn(), GSW_FO)
rp.delete_trading_block_player("GSW", "okoro-isaac", GSW_FO)
b = rp._normalize_team_block(STORE["GSW"])
check("the player DELETE clears it", b["off_limits"]["players"] == [])
check("another team can't", refused(lambda: rp.put_trading_block_off_limits("GSW", "okoro-isaac", rp.OffLimitsPlayerIn(), BOS_FO), 403))

if FAILS:
    print(f"\n{len(FAILS)} FAILED")
    sys.exit(1)
print("\nall ok")
