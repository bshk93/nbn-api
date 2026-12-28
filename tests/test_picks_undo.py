"""A pick write the conveyance store can't be rebuilt from must save nothing.

The site reads the store, not the flat ledger, so a flat write whose rebuild
failed used to answer 200 and change nothing anyone could see. Every loader and
writer is patched; nothing in the data directory is read or written.

    venv/bin/python -m tests.test_picks_undo
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import HTTPException  # noqa: E402

import routers.roster_picks as rp  # noqa: E402
import routers.transactions as T  # noqa: E402

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def row(orig, owner):
    return {**{h: "" for h in rp.PICKS_HEADERS},
            "YEAR": "2030", "ROUND": "1", "ORIG": orig, "OWNER": owner}


START = [row("LAL", "LAL"), row("BOS", "BOS")]
disk = {"picks": [dict(r) for r in START]}
rebuild = {"ok": False}
player_writes = []


def fake_save(picks):
    disk["picks"] = [dict(p) for p in picks]
    return {} if rebuild["ok"] or disk["picks"] == START else None


rp.load_picks = T.load_picks = lambda: [dict(p) for p in disk["picks"]]
rp.save_picks = fake_save
rp.log_write = T.log_write = lambda *a: None

INFO = {"name": "x"}


def refused(fn):
    try:
        fn()
    except HTTPException as e:
        return e.status_code == 500 and disk["picks"] == START
    return False


print("a failed rebuild")
put = lambda orig: rp.upsert_pick(2030, 1, orig, rp.PickUpsert(owner="NYK"), INFO)
check("changing a pick is refused and undone", refused(lambda: put("LAL")))
check("adding one too", refused(lambda: put("MIA")))
check("deleting one too", refused(lambda: rp.delete_pick(2030, 1, "LAL", INFO)))

# _apply_pick checks the roster file exists before the patched read_csv.
_tmp = tempfile.TemporaryDirectory()
T.DATA_DIR = Path(_tmp.name)
(T.DATA_DIR / "nyk-roster.csv").write_text("SLUG\n")
T.load_player_bios = lambda: {"doe-john": {}}
T._build_team_map = lambda: {}
T.read_csv = lambda path: (["SLUG"], [])
T.write_csv = lambda *a: player_writes.append("roster")
T.save_player_bios = lambda bios: player_writes.append("bio")
pick = T.PickDetails(player="doe-john", team="NYK",
                     pick={"year": 2030, "round": 1, "orig": "LAL", "pick_number": 4})
check("drafting a player with it too", refused(lambda: T._apply_pick(pick, "2030-06-25", INFO)))
check("...and the player is left alone", player_writes == [])

print("a good rebuild")
rebuild["ok"] = True
T._apply_pick(pick, "2030-06-25", INFO)
check("the pick, roster and bio are all written",
      disk["picks"][0]["PLAYER"] == "doe-john" and player_writes == ["roster", "bio"])
rp.delete_pick(2030, 1, "BOS", INFO)
check("a delete goes through", [p["ORIG"] for p in disk["picks"]] == ["LAL"])

print()
if FAILS:
    print(f"FAILED: {FAILS}")
    sys.exit(1)
print("ALL PASS")
