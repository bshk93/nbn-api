"""NB¥ bets on the sister NFL league's games (nfl.nbn.today's Betting page).

The NFL site prices its games itself (Rodney's `bettingOdds`, run on the
server by nbnfl-api's `book.js`), and its results are its box scores. Before
2026-12-10 its bets were play money kept inside the league data, which any of
its GMs can edit. Now they are NB¥, so the money is kept here:

  * **This file holds every bet** (`nfl-bets.json`): who, which game, the
    stake and the price taken. A payout is worked out here from those, so the
    NFL service can only say how a bet ended (won, lost, push, cancel), never
    how much it pays.
  * **The NFL service is the only caller of the writes** (nbnfl-api on this
    box, with the shared secret NBNFL_SERVICE_TOKEN, as routers/nfl_accounts.py).
    It names the member from their nbn.today sign-in, quotes the price from the
    league, closes a week once any of its box scores is in, and settles.
  * **The cap is NBN's**: NB¥200 a game per member, all their bets on it
    together (`bets.NBY_MAX_WAGER`), so a badly priced long shot can't pay
    thousands.

Money moves through `wallet.post` like every other NB¥: `nfl_wager` when a bet
is placed, `nfl_payout` (stake plus winnings) when it wins, `nfl_refund` (the
stake) on a push or a cancel. A lost bet moves nothing more.
"""
from __future__ import annotations

import math
import re
import secrets
import threading
from datetime import datetime, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from . import wallet
from .auth import load_members
from .bets import NBY_MAX_WAGER
from .constants import DATA_DIR
from .nfl_accounts import _require_service
from .storage import _load_json, _save_json, log_write

router = APIRouter()

NFL_BETS_FILE = DATA_DIR / "nfl-bets.json"
GAME = re.compile(r"^[A-Z]{2,3}@[A-Z]{2,3}$")
# His prices top out near +3200 (a 3% chance); anything past this is a bug.
MAX_ODDS = 5000
_lock = threading.Lock()


def _load() -> list[dict]:
    return _load_json(NFL_BETS_FILE, [])


def profit(stake: int, odds: int) -> int:
    """Winnings on top of the stake: his `bettingProfit`, so both sites agree."""
    return math.floor(stake * odds / 100 if odds > 0 else stake * 100 / -odds)


def open_stakes() -> dict[str, float]:
    """NB¥ each member has riding on NFL bets that haven't settled."""
    out: dict[str, float] = {}
    for b in _load():
        if b["status"] == "open":
            out[b["member"]] = out.get(b["member"], 0.0) + b["stake"]
    return out


class BetIn(BaseModel):
    member: str
    season: int
    week: int
    game: str
    type: Literal["spread", "ml", "total"]
    side: str
    line: Optional[float] = None
    odds: int
    stake: int
    label: str = ""


class SettleIn(BaseModel):
    result: Literal["won", "lost", "push", "cancel"]
    by: str = ""


@router.get("/api/nfl-bets")
def list_bets(season: Optional[int] = None, member: Optional[str] = None):
    """Public, like every NB¥ bet. With `member`, also their wallet balance."""
    bets = [b for b in _load() if season is None or b["season"] == season]
    out: dict = {"bets": bets, "max_stake": int(NBY_MAX_WAGER)}
    if member:
        out["balance"] = wallet.balance(member)
    return out


@router.post("/api/nfl-bets")
def place(body: BetIn, x_nbnfl_service: Optional[str] = Header(None)):
    _require_service(x_nbnfl_service)
    if body.member not in load_members():
        raise HTTPException(status_code=404, detail=f"No nbn.today member named '{body.member}'")
    if not GAME.match(body.game) or body.side not in (*body.game.split("@"), "over", "under"):
        raise HTTPException(status_code=422, detail="Not a game and side on the board")
    if (body.side in ("over", "under")) != (body.type == "total"):
        raise HTTPException(status_code=422, detail="Over and under go with totals only")
    if not (2000 <= body.season <= 2100 and 1 <= body.week <= 22):
        raise HTTPException(status_code=422, detail="Bad season or week")
    if not (100 <= abs(body.odds) <= MAX_ODDS):
        raise HTTPException(status_code=422, detail=f"Odds {body.odds} are off the board")
    if (body.line is None) == (body.type in ("spread", "total")) or (body.line is not None and abs(body.line) > 200):
        raise HTTPException(status_code=422, detail="Spreads and totals need a line; moneylines don't")
    if body.stake < 1:
        raise HTTPException(status_code=422, detail="Bet at least NB¥1")
    with _lock, wallet.lock:
        bets = _load()
        riding = sum(b["stake"] for b in bets if b["member"] == body.member and b["season"] == body.season
                     and b["week"] == body.week and b["game"] == body.game and b["status"] != "cancel")
        if riding + body.stake > NBY_MAX_WAGER:
            left = int(NBY_MAX_WAGER) - riding
            raise HTTPException(status_code=422, detail=f"NB¥{NBY_MAX_WAGER:.0f} a game at most. You have NB¥{riding} on "
                                                        f"{body.game}, so NB¥{max(left, 0)} more" if riding
                                else f"NB¥{NBY_MAX_WAGER:.0f} a game at most")
        bet = {"id": secrets.token_hex(8), **body.model_dump(), "label": body.label.strip()[:120],
               "to_win": profit(body.stake, body.odds), "status": "open",
               "placed_at": datetime.now(timezone.utc).isoformat()}
        if bet["line"] is None:
            del bet["line"]
        wallet.debit(body.member, body.stake, "nfl_wager",
                     f"NFL bet: {bet['label'] or body.game} (wk {body.week})", ref=f"nflbet:{bet['id']}")
        bets.append(bet)
        _save_json(NFL_BETS_FILE, bets)
    log_write({"name": f"nbnfl:{body.member}"}, f"POST nfl-bets — NB¥{body.stake} on {body.game} {body.type} {body.side} {body.odds}")
    return {**bet, "balance": wallet.balance(body.member)}


@router.post("/api/nfl-bets/{bet_id}/settle")
def settle(bet_id: str, body: SettleIn, x_nbnfl_service: Optional[str] = Header(None)):
    """End an open bet. `cancel` is the bettor taking it back before the week closes."""
    _require_service(x_nbnfl_service)
    with _lock, wallet.lock:
        bets = _load()
        bet = next((b for b in bets if b["id"] == bet_id), None)
        if bet is None:
            raise HTTPException(status_code=404, detail="No such bet")
        if bet["status"] != "open":
            return bet  # already settled: settling twice is a no-op, never a second payout
        what = bet["label"] or bet["game"]
        if body.result == "won":
            wallet.credit(bet["member"], bet["stake"] + bet["to_win"], "nfl_payout",
                          f"NFL bet won: {what}", ref=f"nflbet-paid:{bet_id}")
        elif body.result in ("push", "cancel"):
            wallet.credit(bet["member"], bet["stake"], "nfl_refund",
                          f"NFL bet {'pushed' if body.result == 'push' else 'cancelled'}: {what}",
                          ref=f"nflbet-paid:{bet_id}")
        bet["status"] = body.result
        bet["settled_at"] = datetime.now(timezone.utc).isoformat()
        _save_json(NFL_BETS_FILE, bets)
    log_write({"name": f"nbnfl:{body.by or 'settle'}"}, f"POST nfl-bets/{bet_id}/settle — {body.result}")
    return bet
