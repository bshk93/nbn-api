"""Pick moves from the trades the ledger only holds as text.

Trades before 2026-02-06 name their picks in `description` only ("CLE
receives: SAC '24 1st, #35"), so nothing structured says which trade moved
which pick. `pick-history.json` is that missing half, read off the posts,
Discord and the draft results (the work is in ~/nbn-pick-backfill). It never
rewrites a ledger entry: each move points at its trade by id.

    {"updated_at", "updated_by", "moves": [move, ...]}

A move:

    {"trade_id": "<ledger id>" | null,   # null = held from founding, or a move no trade records
     "date": "YYYY-MM-DD",
     "from": "SAC" | null,               # null = the post didn't say who sent it
     "to": "CLE",
     "kind": "pick" | "slot" | "share" | "swap" | "modify" | "founding" | "unrecorded",
     "pick": {"year", "round", "orig"?, ...},
     "confidence": "stated" | "inferred" | "unclear" | "snapshot" | "ruled",
     "note": "..."}

`pick` carries what the post said, in the trade asset's terms: `band` [lo, hi]
for a protected part, `origs` + `rank` for a best-of share ("the better of
DEN/IND"), `slot` for a draft-night "#14" (with the `orig` that slot was),
`swap_orig` for a swap right, `protect_top` / `fallback` for a conditional one.

`GET /api/pick-history` is public. With `year`, `round` and `orig` it also
merges that pick's structured ledger moves (2026-02-06 on), so one call is
the pick's whole chain. Each move carries `trade_text`, its trade's post. `PUT` replaces the file (admin): the backfill is
regenerated whole, never edited a move at a time.
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .auth import require_admin
from .constants import PICK_HISTORY_FILE, TRANSACTIONS_FILE, VALID_TEAMS
from .storage import _load_json_shared, _save_json, log_write

router = APIRouter()
_lock = threading.Lock()

KINDS = {"pick", "slot", "share", "swap", "modify", "founding", "unrecorded"}
CONFIDENCE = {"stated", "inferred", "unclear", "snapshot", "ruled"}
MAX_MOVES = 5000


class PickHistoryBody(BaseModel):
    moves: list[dict]


def _team_ok(t) -> bool:
    return t is None or t in VALID_TEAMS


def _check_move(i: int, m: dict, trade_ids: set) -> None:
    def bad(why):
        raise HTTPException(422, f"move {i}: {why}")
    if m.get("kind") not in KINDS:
        bad(f"kind must be one of {sorted(KINDS)}")
    if m.get("confidence") not in CONFIDENCE:
        bad(f"confidence must be one of {sorted(CONFIDENCE)}")
    tid = m.get("trade_id")
    if tid is None:
        if m["kind"] not in ("founding", "unrecorded"):
            bad("only a founding or unrecorded move has no trade_id")
    elif tid not in trade_ids:
        bad(f"trade_id {tid} is not a trade on the ledger")
    d = m.get("date")
    if not (isinstance(d, str) and len(d) == 10 and d[4] == "-" and d[7] == "-"):
        bad("date must be YYYY-MM-DD")
    if not _team_ok(m.get("from")) or m.get("to") not in VALID_TEAMS:
        bad("from/to must be team abbreviations (from may be null)")
    p = m.get("pick")
    if not isinstance(p, dict):
        bad("pick must be an object")
    if not (isinstance(p.get("year"), int) and 2020 <= p["year"] <= 2040) or p.get("round") not in (1, 2):
        bad("pick needs an int year (2020-2040) and round 1 or 2")
    if not _team_ok(p.get("orig")) or not all(o in VALID_TEAMS for o in p.get("origs") or []):
        bad("pick orig/origs must be team abbreviations")
    if p.get("orig") is None and not p.get("origs") and p.get("slot") is None:
        bad("pick needs an orig, origs or a slot")


@router.get("/api/pick-history")
def get_pick_history(year: Optional[int] = None, round: Optional[int] = None,
                     orig: Optional[str] = None, trade: Optional[str] = None):
    """The backfilled moves, filtered by any of year / round / orig / trade.
    With year, round and orig together, the pick's structured ledger moves are
    merged in (`source: "ledger"`) and everything comes back in date order."""
    data = _load_json_shared(PICK_HISTORY_FILE, {"moves": []})
    orig = orig.upper() if orig else None

    def match(p: dict) -> bool:
        return ((year is None or p.get("year") == year)
                and (round is None or p.get("round") == round)
                and (orig is None or p.get("orig") == orig or orig in (p.get("origs") or [])))

    out = [dict(m, source="backfill") for m in data.get("moves", [])
           if match(m["pick"]) and (trade is None or m.get("trade_id") == trade)]
    txns = _load_json_shared(TRANSACTIONS_FILE, [])
    if year is not None and round is not None and orig and trade is None:
        for t in txns:
            if t.get("type") != "trade":
                continue
            for tr in (t.get("details") or {}).get("transfers") or []:
                for a in tr.get("assets") or []:
                    if (a.get("type") in ("pick", "swap") and a.get("year") == year
                            and a.get("round") == round and orig in (a.get("orig"), a.get("swap_orig"))):
                        out.append({"trade_id": t["id"], "date": t.get("date"), "from": tr.get("from_team"),
                                    "to": tr.get("to_team"), "kind": a["type"], "pick": a,
                                    "confidence": "stated", "source": "ledger"})
        out.sort(key=lambda m: m.get("date") or "")
    # The trade's own post, so a page can show what was agreed without a
    # second fetch: most of these trades have no page of their own.
    text = {t["id"]: (t.get("description") or "")[:600] for t in txns if t.get("type") == "trade"}
    for m in out:
        m["trade_text"] = text.get(m.get("trade_id"))
    return {"updated_at": data.get("updated_at"), "moves": out}


@router.put("/api/pick-history")
def put_pick_history(body: PickHistoryBody, info: dict = Depends(require_admin)):
    """Replace the whole backfill. Every move is checked before anything is
    written; one bad move saves nothing."""
    if len(body.moves) > MAX_MOVES:
        raise HTTPException(422, f"at most {MAX_MOVES} moves")
    trade_ids = {t["id"] for t in _load_json_shared(TRANSACTIONS_FILE, []) if t.get("type") == "trade"}
    for i, m in enumerate(body.moves):
        _check_move(i, m, trade_ids)
    data = {"updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "updated_by": info.get("name"), "moves": body.moves}
    with _lock:
        _save_json(PICK_HISTORY_FILE, data)
    log_write(info, f"pick history replaced — {len(body.moves)} moves")
    return {"moves": len(body.moves), "updated_at": data["updated_at"]}
