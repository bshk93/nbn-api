"""The text-era pick backfill: a bad move saves nothing, and a pick's history
merges the backfill with the ledger's structured moves in date order. Both
files are patched to a temp dir; nothing in the data directory is touched.

    venv/bin/python -m tests.test_pick_history
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import HTTPException  # noqa: E402

import routers.pick_history as ph  # noqa: E402

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def move(**kw):
    m = {"trade_id": "t-old", "date": "2021-07-24", "from": "MEM", "to": "CHI", "kind": "pick",
         "pick": {"year": 2026, "round": 2, "orig": "SAC"}, "confidence": "stated", "note": ""}
    m.update(kw)
    return m


def refused(body):
    try:
        ph.put_pick_history(ph.PickHistoryBody(moves=body), info={"name": "test"})
    except HTTPException as e:
        return e.status_code == 422
    return False


def main():
    tmp = Path(tempfile.mkdtemp())
    ph.PICK_HISTORY_FILE = tmp / "pick-history.json"
    ph.TRANSACTIONS_FILE = tmp / "transactions.json"
    ph.PLAYER_BIOS_FILE = tmp / "player-bios.json"
    ph.TRANSACTIONS_FILE.write_text(json.dumps([
        {"id": "t-old", "type": "trade", "date": "2021-07-24", "description": "Trade 11: CHI receives: SAC 2nd", "details": {"teams": ["CHI", "MEM"]}},
        {"id": "t-new", "type": "trade", "date": "2026-06-21", "details": {"transfers": [
            {"from_team": "CHI", "to_team": "SAC", "assets": [{"type": "pick", "year": 2026, "round": 2, "orig": "SAC"}]}]}},
        {"id": "s-1", "type": "sign", "date": "2022-01-01", "details": {}},
    ]))

    print("refusals")
    check("unknown trade id", refused([move(trade_id="nope")]))
    check("a non-trade id", refused([move(trade_id="s-1")]))
    check("null trade id on a plain move", refused([move(trade_id=None)]))
    check("bad team", refused([move(to="XXX")]))
    check("bad confidence", refused([move(confidence="sure")]))
    check("bad round", refused([move(pick={"year": 2026, "round": 3, "orig": "SAC"})]))
    check("no orig, origs or slot", refused([move(pick={"year": 2026, "round": 2})]))
    check("one bad move saves nothing", refused([move(), move(kind="gift")]) and not ph.PICK_HISTORY_FILE.exists())

    print("write and read")
    good = [move(), move(trade_id=None, kind="founding", date="2020-11-11", **{"from": None}, to="MEM"),
            move(kind="share", pick={"year": 2022, "round": 1, "origs": ["DEN", "IND"], "rank": 1})]
    r = ph.put_pick_history(ph.PickHistoryBody(moves=good), info={"name": "test"})
    check("saved 3", r["moves"] == 3 and ph.PICK_HISTORY_FILE.exists())

    chain = ph.get_pick_history(year=2026, round=2, orig="SAC", trade=None)["moves"]
    check("pick chain merges the ledger", [m["source"] for m in chain] == ["backfill", "backfill", "ledger"])
    check("in date order", [m["date"] for m in chain] == sorted(m["date"] for m in chain))
    check("ledger move has its trade", chain[-1]["trade_id"] == "t-new" and chain[-1]["to"] == "SAC")
    check("moves carry their trade's post", chain[0]["trade_text"] == "Trade 11: CHI receives: SAC 2nd" or chain[1]["trade_text"] == "Trade 11: CHI receives: SAC 2nd")
    check("a founding move has no post", any(m["trade_id"] is None and m["trade_text"] is None for m in chain))
    check("a trade with no post gets a summary", chain[-1]["trade_text"] == "SAC receives: 2026 SAC 2nd")

    by_trade = ph.get_pick_history(year=None, round=None, orig=None, trade="t-old")["moves"]
    check("filter by trade, no ledger merge", len(by_trade) == 2 and all(m["source"] == "backfill" for m in by_trade))
    share = ph.get_pick_history(year=2022, round=1, orig="ind", trade=None)["moves"]
    check("a share matches each of its origs", len(share) == 1 and share[0]["kind"] == "share")

    print("FAILED: " + ", ".join(FAILS) if FAILS else "all ok")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
