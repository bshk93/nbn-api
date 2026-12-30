"""Trade trees: one team's side, each asset followed to where it ended up.
Every file is patched to a temp dir; nothing in the data directory is touched.

    venv/bin/python -m tests.test_trade_tree
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import HTTPException  # noqa: E402

import routers.trade_tree as tt  # noqa: E402

FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def trade(tid, date, desc, *legs):
    return {"id": tid, "type": "trade", "date": date, "description": desc, "created_at": "x",
            "details": {"transfers": [{"from_team": f, "to_team": t, "assets": a} for f, t, a in legs]}}


P = lambda slug: {"type": "player", "slug": slug}
K = lambda y, r, o: {"type": "pick", "year": y, "round": r, "orig": o}


def main():
    tmp = Path(tempfile.mkdtemp())
    tt.TRANSACTIONS_FILE, tt.PICK_HISTORY_FILE, tt.PLAYER_BIOS_FILE = tmp / "t.json", tmp / "ph.json", tmp / "b.json"
    tt.DATA_DIR = tmp
    (tmp / "b.json").write_text(json.dumps({s: {"name": n} for s, n in
                                            [("a", "ONE, AL"), ("b", "TWO, BO"), ("c", "THREE, CY"), ("d", "FOUR, DI")]}))
    (tmp / "bos-roster.csv").write_text("SLUG\nd\n")
    (tmp / "t.json").write_text(json.dumps([
        trade("t1", "2021-01-01", "Trade 01:\nBOS receives: Al One, 2022 NYK 1st", ("NYK", "BOS", [P("a"), K(2022, 1, "NYK")]), ("BOS", "NYK", [P("c")])),
        trade("t2", "2021-06-01", "Trade 9: BOS gets Bo", ("BOS", "MIA", [P("a")]), ("MIA", "BOS", [P("b")])),
        {"id": "r1", "type": "release", "date": "2021-07-01", "details": {"player": "b", "team": "BOS"}},
        trade("t3", "2021-08-01", "", ("BOS", "LAL", [K(2030, 2, "BOS")]), ("LAL", "BOS", [])),  # pick-only, no post
        {"id": "s1", "type": "sign", "date": "2022-07-01", "details": {"player": "c", "team": "UTA"}},
        trade("old", "2020-12-01", "Trade 3:\nBOS receives: MIA 2023 2nd"),
    ]))
    (tmp / "ph.json").write_text(json.dumps({
        "moves": [{"trade_id": "old", "date": "2020-12-01", "from": "MIA", "to": "BOS", "kind": "pick",
                   "pick": {"year": 2023, "round": 2, "orig": "MIA"}, "confidence": "inferred", "note": "why"}],
        "drafts": [{"year": 2022, "round": 1, "slot": 7, "orig": "NYK", "team": "BOS", "player": "d"},
                   {"year": 2023, "round": 2, "slot": 40, "orig": "MIA", "team": "PHX", "player": "c"}]}))

    print("one side, followed")
    r = tt.get_trade_tree("t1", "BOS")
    got = {a["label"]: a for a in r["root"]["got"]}
    check("BOS got Al One and the NYK 1st", set(got) == {"Al One", "2022 NYK 1st"})
    al = got["Al One"]["outcome"]
    check("Al traded in Trade 9", al["type"] == "traded" and al["title"] == "Trade 9")
    bo = al["trade"]["got"][0]
    check("…for Bo, who was released", bo["label"] == "Bo Two" and bo["outcome"]["how"] == "released")
    nyk = got["2022 NYK 1st"]["outcome"]
    check("the NYK 1st drafted Di Four at #7", nyk["type"] == "drafted" and nyk["slot"] == 7 and nyk["label"] == "Di Four")
    check("…who is still on BOS", nyk["then"]["how"] == "still on BOS")
    check("what BOS gave is listed", r["root"]["gave"] == ["Cy Three"])

    print("the other side")
    n = tt.get_trade_tree("t1", "NYK")["root"]["got"][0]
    check("NYK's Cy signed elsewhere", n["label"] == "Cy Three" and n["outcome"]["how"] == "signed with UTA")

    print("text-era picks")
    o = tt.get_trade_tree("old", "BOS")["root"]["got"]
    check("a backfill pick shows, with its confidence", len(o) == 1 and o[0]["confidence"] == "inferred" and o[0]["note"] == "why")
    check("drafted by someone else ends there", o[0]["outcome"]["how"].startswith("conveyed to PHX"))

    print("a trade with no post")
    s = tt.get_trade_tree("t3", "LAL")["root"]
    check("titled by its summary", s["title"] == "" and s["text"].startswith("LAL receives: 2030 BOS 2nd"))
    check("a future pick is still held", s["got"][0]["outcome"]["how"] == "still held by LAL")

    print("no team given")
    check("the first team in the trade", tt.get_trade_tree("t1")["team"] == "BOS")

    print("refusals")
    for name, args in (("unknown trade", ("zz", "BOS")), ("team not in it", ("t1", "LAL")), ("bad team", ("t1", "XXX")), ("not a trade", ("r1", "BOS"))):
        try:
            tt.get_trade_tree(*args)
            check(name, False)
        except HTTPException:
            check(name, True)

    print("FAILED: " + ", ".join(FAILS) if FAILS else "all ok")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
